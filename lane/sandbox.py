"""Sandboxed agent process execution, reaping, and red/green proof orchestration.

All coding-agent runs and test checks execute through ``as_agent`` in a
scrubbed environment (and under ``cfg.agent_user`` with private mount/net
namespaces when configured), with processes reaped via ``reap_agent`` and
edits verified red-then-green in randomized throwaway directories via
``prove_red_green``. Filesystem tree copy, diff, snapshot, and sync helpers
live in ``lane.tree`` and are re-exported here for backwards compatibility.
"""

import os
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time

from .checks import (
    _validate_green_result,
    _validate_red_result,
    parse_unittest_result,
)
from .errors import Rejected
from .sprite import SOCK
from .tree import (
    _DIFF_CHUNK_SIZE as _DIFF_CHUNK_SIZE,
    _SNAP_DIR_MODE as _SNAP_DIR_MODE,
    _check_agent_dirs as _check_agent_dirs,
    _check_agent_file as _check_agent_file,
    _files_equal as _files_equal,
    _inside as _inside,
    _read_nofollow as _read_nofollow,
    apply_changes as apply_changes,
    diff_trees as diff_trees,
    snapshot as snapshot,
    sync_back as sync_back,
    tree_copy as tree_copy,
)

# -- running things as the agent user -----------------------------------------

_REAP_MAX_ATTEMPTS = 50
_REAP_POLL_INTERVAL = 0.1
_REAP_CMD_TIMEOUT = 10


def as_agent(cfg, shell_cmd, cwd, timeout, stdin=None, offline=False, *, reaper=None):
    """Run a shell command as the unprivileged agent user, scrubbed environment.

    Used for the coding agent AND for the checks, since the checks execute
    code the agent wrote. The agent user cannot read the lane's state dir.
    """
    reap = reap_agent if reaper is None else reaper
    inner = f"cd {shlex.quote(cwd)} && {shell_cmd}"
    if cfg.agent_user:
        home = os.path.expanduser("~" + cfg.agent_user)
        cmd = [
            "sudo",
            "-n",
            "-u",
            cfg.agent_user,
            "-H",
            "env",
            "-i",
            f"HOME={home}",
            f"USER={cfg.agent_user}",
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
    else:  # tests and single-user installs
        fallback_home = os.environ.get("HOME") or tempfile.gettempdir()
        fallback_path = os.environ.get("PATH", "/usr/bin:/bin")
        cmd = [
            "env",
            "-i",
            f"HOME={fallback_home}",
            f"PATH={fallback_path}",
            "bash",
            "-c",
            inner,
        ]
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
            last_timed_out = False
        except subprocess.TimeoutExpired:
            last_timed_out = True
            time.sleep(_REAP_POLL_INTERVAL)
            continue
        if last_probe.returncode != 0:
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


def prove_red_green(cfg, work, snap, changed, deleted, tests, timeout, *, runner=None):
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

    def run_in(files, gone):
        tree = os.path.join(cfg.sandbox, f"check-{secrets.token_hex(12)}")
        tree_copy(work, tree)
        try:
            apply_changes(snap, tree, files, gone)
            if cfg.agent_user:
                chown_cmd = ["chown", "-R", cfg.agent_user, tree]
                subprocess.run(chown_cmd, check=True)  # noqa: S603, RUF100
            check = (
                "export HOME=$(mktemp -d) PYTHONNOUSERSITE=1 "
                "PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1; "
                + cfg.check_cmd
            )
            return run_as(cfg, check, tree, timeout, offline=True)
        finally:
            shutil.rmtree(tree, ignore_errors=True)

    red = run_in(red_changed, red_deleted)
    red_res = parse_unittest_result(red.stderr)
    _validate_red_result(red, red_res)

    green = run_in(changed, deleted)
    green_res = parse_unittest_result(green.stderr)
    _validate_green_result(green, green_res, red_res)
