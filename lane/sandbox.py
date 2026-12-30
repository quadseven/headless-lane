"""Sandboxed agent process execution, reaping, and red/green proof orchestration.

All coding-agent runs and test checks execute through ``as_agent`` in a
scrubbed environment (and under ``cfg.agent_user`` with private mount/net
namespaces when configured), with processes reaped via ``reap_agent`` and
edits verified red-then-green in randomized throwaway directories via
``prove_red_green``. Filesystem tree copy, diff, snapshot, and sync helpers
live in ``lane.tree``.
"""

import os
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time

from . import deadline as deadline_mod
from . import tree
from .checks import (
    _validate_green_result,
    _validate_red_result,
    parse_unittest_result,
)
from .errors import Rejected
from .sprite import SOCK

# -- running things as the agent user -----------------------------------------

_REAP_MAX_ATTEMPTS = 50
_REAP_POLL_INTERVAL = 0.1
_REAP_CMD_TIMEOUT = 10
_CHOWN_TIMEOUT = 30


def _build_agent_user_cmd(
    agent_user: str, inner: str, *, offline: bool = False
) -> list[str]:
    """Build the root-wrapped sudo/unshare argv for running as an agent user."""
    home = os.path.expanduser("~" + agent_user)
    cmd = [
        "sudo",
        "-n",
        "-u",
        agent_user,
        "-H",
        "env",
        "-i",
        f"HOME={home}",
        f"USER={agent_user}",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "TERM=dumb",
        "bash",
        "-c",
        inner,
    ]
    if os.geteuid() != 0:
        raise Rejected(
            "an agent user needs the lane to run as root (to hide the socket)",
            code="agent_user_requires_root",
        )
    if offline:
        # checks run agent-written code: no network
        cmd = ["unshare", "--net", *cmd]
    if os.path.exists(SOCK):
        # The Sprite management socket is world-writable on a read-only
        # mount; give the agent a private mount table where it is gone.
        cmd = [
            "unshare",
            "--mount",
            "--propagation",
            "private",
            "sh",
            "-c",
            'mount -t tmpfs -o size=1m,mode=755 tmpfs /.sprite && exec "$@"',
            "agent",
            *cmd,
        ]
    return cmd


def _build_agent_cmd(cfg, shell_cmd, cwd, *, offline=False) -> list[str]:
    """Build the argv list for running a shell command in the agent sandbox."""
    inner = f"cd {shlex.quote(cwd)} && {shell_cmd}"
    if cfg.agent_user:
        return _build_agent_user_cmd(cfg.agent_user, inner, offline=offline)
    # tests and single-user installs
    fallback_home = os.environ.get("HOME") or tempfile.gettempdir()
    fallback_path = os.environ.get("PATH", "/usr/bin:/bin")
    return [
        "env",
        "-i",
        f"HOME={fallback_home}",
        f"PATH={fallback_path}",
        "bash",
        "-c",
        inner,
    ]


def as_agent(cfg, shell_cmd, cwd, timeout, stdin=None, offline=False, *, reaper=None):
    """Run a shell command as the unprivileged agent user, scrubbed environment.

    Used for the coding agent AND for the checks, since the checks execute
    code the agent wrote. The agent user cannot read the lane's state dir.
    """
    reap = reap_agent if reaper is None else reaper
    cmd = _build_agent_cmd(cfg, shell_cmd, cwd, offline=offline)
    try:
        return subprocess.run(  # noqa: S603, RUF100
            cmd,
            check=False,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    finally:
        reap(cfg)


def _format_reap_detail(pkill_res, probe_res, timed_out):
    """Format stderr/timeout diagnostics from the last reap attempt."""
    parts = []
    for label, res in (("pkill", pkill_res), ("pgrep", probe_res)):
        if res is None:
            continue
        err = getattr(res, "stderr", None)
        if isinstance(err, bytes):
            err = err.decode("utf-8", errors="replace")
        if isinstance(err, str) and err.strip():
            parts.append(f"{label}: {err.strip()}")
    if timed_out and not parts:
        parts.append("reap command timed out")
    return "; ".join(parts)


def _reap_attempt(
    pkill_cmd: list[str],
    pgrep_cmd: list[str],
    last_kill=None,
    last_probe=None,
):
    """Run one kill-and-probe pass and report whether all processes exited."""
    try:
        last_kill = subprocess.run(  # noqa: S603, RUF100
            pkill_cmd,
            check=False,
            capture_output=True,
            timeout=_REAP_CMD_TIMEOUT,
        )
        last_probe = subprocess.run(  # noqa: S603, RUF100
            pgrep_cmd,
            check=False,
            capture_output=True,
            timeout=_REAP_CMD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, last_kill, last_probe, True
    return last_probe.returncode != 0, last_kill, last_probe, False


def reap_agent(cfg):
    """Nothing the agent started may outlive its turn: kill until none remain."""
    if not cfg.agent_user:
        return
    pkill_cmd = ["pkill", "-KILL", "-u", cfg.agent_user]
    pgrep_cmd = ["pgrep", "-u", cfg.agent_user]
    last_kill = None
    last_probe = None
    last_timed_out = False
    for _ in range(_REAP_MAX_ATTEMPTS):
        reaped, last_kill, last_probe, last_timed_out = _reap_attempt(
            pkill_cmd, pgrep_cmd, last_kill, last_probe
        )
        if reaped:
            return
        time.sleep(_REAP_POLL_INTERVAL)
    detail = _format_reap_detail(last_kill, last_probe, last_timed_out)
    msg = (
        f"agent processes would not die ({detail})"
        if detail
        else "agent processes would not die"
    )
    raise Rejected(msg, code="agent_processes_stuck")


# -- red/green proof orchestration --------------------------------------------


def _run_check_phase(
    cfg, work, snap, files, gone, timeout, run_as, *, deadline: float | None = None
):
    """Run one check phase in a fresh opaque throwaway copy of the repo.

    With a ``deadline``, the chown and the check each read the time left.
    """
    check_dir = os.path.join(cfg.sandbox, f"check-{secrets.token_hex(12)}")
    tree.tree_copy(work, check_dir)
    try:
        tree.apply_changes(snap, check_dir, files, gone)
        if cfg.agent_user:
            chown_cmd = ["chown", "-R", cfg.agent_user, check_dir]
            chown_timeout = deadline_mod.require_budget(
                deadline, min(_CHOWN_TIMEOUT, timeout), "chown"
            )
            subprocess.run(chown_cmd, check=True, timeout=chown_timeout)
        check = (
            "export HOME=$(mktemp -d) PYTHONNOUSERSITE=1 "
            "PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1; "
            + cfg.check_cmd
        )
        check_timeout = deadline_mod.require_budget(deadline, timeout, "check")
        return run_as(cfg, check, check_dir, check_timeout, offline=True)
    finally:
        shutil.rmtree(check_dir, ignore_errors=True)


def prove_red_green(
    cfg,
    work,
    snap,
    changed,
    deleted,
    tests,
    timeout,
    *,
    runner=None,
    deadline: float | None = None,
):
    """The new tests must fail on the base tree and the whole check must pass after.

    Both runs execute agent-written code, so both run as the agent user in
    randomized opaque throwaway directories (``check-<24-hex>`` via
    ``secrets.token_hex(12)``) built from the lane's clone plus the root-owned
    snapshot.
    """
    deleted_set = set(deleted)
    red_changed = [f for f in tests if f not in deleted_set]
    red_deleted = [f for f in tests if f in deleted_set]
    if not red_changed:
        raise Rejected("no test was added or modified", code="missing_tests")

    run_as = as_agent if runner is None else runner

    red_timeout = deadline_mod.require_budget(deadline, timeout, "red check")
    red = _run_check_phase(
        cfg,
        work,
        snap,
        red_changed,
        red_deleted,
        red_timeout,
        run_as,
        deadline=deadline,
    )
    red_res = parse_unittest_result(red.stderr)
    _validate_red_result(red, red_res)

    green_timeout = deadline_mod.require_budget(deadline, timeout, "green check")
    green = _run_check_phase(
        cfg,
        work,
        snap,
        changed,
        deleted,
        green_timeout,
        run_as,
        deadline=deadline,
    )
    green_res = parse_unittest_result(green.stderr)
    _validate_green_result(green, green_res, red_res)
