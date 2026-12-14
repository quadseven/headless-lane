"""Sandboxed agent execution, tree diff/sync, and red/green proof helpers.

All coding-agent runs and test checks execute through ``as_agent`` in a
scrubbed environment (and under ``cfg.agent_user`` with private mount/net
namespaces when configured). Agent edits are diffed with single-pass
``os.lstat`` and chunked byte comparisons, copied into a root-owned staging
snapshot via ``O_NOFOLLOW``, and verified red-then-green in randomized
throwaway directories before syncing back to the lane's git clone.
"""

import os
import pathlib
import secrets
import shlex
import shutil
import stat
import subprocess
import tempfile
import time

from .checks import (
    _validate_green_result,
    _validate_red_result,
    parse_unittest_result,
)
from .errors import Rejected
from .gitops import git
from .sprite import SOCK

# -- running things as the agent user -----------------------------------------

_REAP_MAX_ATTEMPTS = 50
_REAP_POLL_INTERVAL = 0.1
_REAP_CMD_TIMEOUT = 10
_SNAP_DIR_MODE = 0o700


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


# -- the agent's sandbox copy -------------------------------------------------


def tree_copy(src, dst):
    """A plain copy of the working tree, without .git."""
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns(".git"))


_DIFF_CHUNK_SIZE = 64 * 1024


def _files_equal(work_path, agent_path, chunk_size=_DIFF_CHUNK_SIZE):
    """Compare two regular files in fixed-size chunks, stopping at first mismatch."""
    with open(work_path, "rb") as fa:
        fd = os.open(agent_path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as fb:
            while True:
                ba = fa.read(chunk_size)
                bb = fb.read(chunk_size)
                if ba != bb:
                    return False
                if not ba and not bb:
                    return True


def _check_agent_dirs(root, rel_root, dirs):
    """Reject any .git directory or symlinked directory created by the agent."""
    for name in dirs:
        full = os.path.join(root, name)
        rel = name if rel_root == "." else os.path.join(rel_root, name)
        if name == ".git":
            raise Rejected(
                "the agent created a .git path: " + rel,
                code="agent_created_git_path",
            )
        if stat.S_ISLNK(os.lstat(full).st_mode):
            raise Rejected(
                "the agent created a symlink: " + rel,
                code="agent_created_symlink",
            )


def _check_agent_file(root, rel_root, name, work, eq_fn):
    """Validate one agent file and return (rel, is_changed), or None if skipped."""
    full = os.path.join(root, name)
    rel = name if rel_root == "." else os.path.join(rel_root, name)
    if name == ".git":
        raise Rejected(
            "the agent created a .git path: " + rel,
            code="agent_created_git_path",
        )
    st = os.lstat(full)
    if stat.S_ISLNK(st.st_mode):
        raise Rejected(
            "the agent created a symlink: " + rel,
            code="agent_created_symlink",
        )
    # No st_dev test: an overlay root (a Sprite) gives copied files
    # a different device from their directory.
    if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
        raise Rejected(
            "the agent left a special, linked or foreign file: " + rel,
            code="agent_special_file",
        )
    if name.endswith((".pyc", ".pyo")):
        return None
    mine_path = os.path.join(work, rel)
    try:
        mine_st = os.stat(mine_path)
    except OSError:
        return rel, True
    if not stat.S_ISREG(mine_st.st_mode) or mine_st.st_size != st.st_size:
        return rel, True
    if st.st_size > 0 and not eq_fn(mine_path, full):
        return rel, True
    return rel, False


def diff_trees(agent_dir, work, *, files_equal=None, git_fn=None):
    """(changed or new files, deleted files) of the agent's copy against the clone.

    Refuses symlinks, special files and anything named .git, so nothing the
    agent leaves behind can steer the lane's own git.
    """
    eq_fn = _files_equal if files_equal is None else files_equal
    git_run = git if git_fn is None else git_fn
    changed, seen = [], set()
    for root, dirs, files in os.walk(agent_dir):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel_root = os.path.relpath(root, agent_dir)
        _check_agent_dirs(root, rel_root, dirs)
        for name in files:
            result = _check_agent_file(root, rel_root, name, work, eq_fn)
            if result is None:
                continue
            rel, is_changed = result
            seen.add(rel)
            if is_changed:
                changed.append(rel)
    tracked = [f for f in git_run(["ls-files", "-z"], work).split("\0") if f]
    deleted = [f for f in tracked if f not in seen]
    return sorted(changed), sorted(deleted)


def _read_nofollow(path):
    """Read a regular file's bytes without following symlinks."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as fh:
        return fh.read()


def snapshot(agent_dir, work, snap, *, diff_fn=None):
    """Copy the agent's changes into root-owned staging once its processes are gone.

    Everything after this reads the snapshot, never the agent's live copy.
    """
    # Take the copy away from the agent user before reading a byte of it.
    if os.geteuid() == 0:
        chown_cmd = ["chown", "-R", "-h", "0:0", agent_dir]
        subprocess.run(chown_cmd, check=True)  # noqa: S603, RUF100
    os.chmod(agent_dir, _SNAP_DIR_MODE)
    diff = diff_trees if diff_fn is None else diff_fn
    changed, deleted = diff(agent_dir, work)
    shutil.rmtree(snap, ignore_errors=True)
    os.makedirs(snap, mode=_SNAP_DIR_MODE)
    real_agent = os.path.realpath(agent_dir)
    for rel in changed:
        real = os.path.realpath(os.path.join(agent_dir, rel))
        if not real.startswith(real_agent + os.sep):
            raise Rejected(
                "a changed file resolves outside the agent copy: " + rel,
                code="path_outside_agent_copy",
            )
        dst = pathlib.Path(snap, rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(_read_nofollow(os.path.join(agent_dir, rel)))
    return changed, deleted


def _inside(root, rel):
    """The real path for rel under root, refusing anything that escapes or is a link."""
    out = pathlib.Path(root, rel)
    real_root = os.path.realpath(root)
    parent = os.path.realpath(out.parent)
    if parent != real_root and not parent.startswith(real_root + os.sep):
        raise Rejected("path escapes the tree: " + rel, code="path_escapes_tree")
    if out.is_symlink():
        raise Rejected("path is a symlink: " + rel, code="path_is_symlink")
    return out


def apply_changes(src, dst, changed, deleted):
    """Apply changed and deleted relative paths from src staging into dst."""
    for rel in changed:
        pathlib.Path(dst, rel).parent.mkdir(parents=True, exist_ok=True)
        out = _inside(dst, rel)
        out.write_bytes(_read_nofollow(os.path.join(src, rel)))
    for rel in deleted:
        _inside(dst, rel).unlink(missing_ok=True)


def sync_back(snap, work, changed, deleted):
    """Sync verified snapshot changes back into the lane's git working tree."""
    apply_changes(snap, work, changed, deleted)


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
