"""Filesystem tree copy, diff, root-owned snapshot staging, and safe file-sync helpers.

Agent edits are copied without ``.git``, diffed with single-pass ``os.lstat``
and chunked byte comparisons (rejecting symlinks, hardlinks, special files, and
``.git`` paths), copied into a root-owned staging snapshot via ``O_NOFOLLOW``,
and safely synced into target trees with path-escape and symlink guards.
"""

import os
import pathlib
import shutil
import stat
import subprocess

from . import deadline as deadline_mod
from .errors import Rejected
from .gitops import git

_SNAP_DIR_MODE = 0o700
_DIFF_CHUNK_SIZE = 64 * 1024
_CHOWN_TIMEOUT = 30


def tree_copy(src, dst):
    """A plain copy of the working tree, without .git."""
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns(".git"))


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


def _validate_agent_file(full: str, rel: str, name: str) -> os.stat_result:
    """Validate that an agent file is a safe regular file and return its lstat."""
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
    return st


def _is_agent_file_changed(
    full: str, st: os.stat_result, work: str, rel: str, eq_fn
) -> bool:
    """Return True if a validated agent file differs from the clone at work/rel."""
    mine_path = os.path.join(work, rel)
    try:
        mine_st = os.stat(mine_path)
    except OSError:
        return True
    if not stat.S_ISREG(mine_st.st_mode) or mine_st.st_size != st.st_size:
        return True
    return st.st_size > 0 and not eq_fn(mine_path, full)


def _check_agent_file(root, rel_root, name, work, eq_fn):
    """Validate one agent file and return (rel, is_changed), or None if skipped."""
    full = os.path.join(root, name)
    rel = name if rel_root == "." else os.path.join(rel_root, name)
    st = _validate_agent_file(full, rel, name)
    if name.endswith((".pyc", ".pyo")):
        return None
    return rel, _is_agent_file_changed(full, st, work, rel, eq_fn)


def diff_trees(
    agent_dir, work, *, files_equal=None, git_fn=None, deadline: float | None = None
):
    """(changed or new files, deleted files) of the agent's copy against the clone.

    Refuses symlinks, special files and anything named .git, so nothing the
    agent leaves behind can steer the lane's own git.
    """
    eq_fn = _files_equal if files_equal is None else files_equal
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
    if git_fn is None:
        raw_tracked = (
            git(["ls-files", "-z"], work)
            if deadline is None
            else git(["ls-files", "-z"], work, deadline=deadline)
        )
    else:
        raw_tracked = git_fn(["ls-files", "-z"], work)
    tracked = [f for f in raw_tracked.split("\0") if f]
    deleted = [f for f in tracked if f not in seen]
    return sorted(changed), sorted(deleted)


def _read_nofollow(path):
    """Read a regular file's bytes without following symlinks."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as fh:
        return fh.read()


def _stage_changed_file(agent_dir, real_agent, snap, rel):
    """Validate rel stays inside real_agent and copy it into snap without symlinks."""
    real = os.path.realpath(os.path.join(agent_dir, rel))
    if not real.startswith(real_agent + os.sep):
        raise Rejected(
            "a changed file resolves outside the agent copy: " + rel,
            code="path_outside_agent_copy",
        )
    dst = pathlib.Path(snap, rel)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(_read_nofollow(os.path.join(agent_dir, rel)))


def snapshot(agent_dir, work, snap, *, diff_fn=None, deadline: float | None = None):
    """Copy the agent's changes into root-owned staging once its processes are gone.

    Everything after this reads the snapshot, never the agent's live copy.
    """
    # Take the copy away from the agent user before reading a byte of it.
    if os.geteuid() == 0:
        chown_timeout = deadline_mod.require_budget(deadline, _CHOWN_TIMEOUT, "chown")
        chown_cmd = ["chown", "-R", "-h", "0:0", agent_dir]
        subprocess.run(chown_cmd, check=True, timeout=chown_timeout)
    os.chmod(agent_dir, _SNAP_DIR_MODE)
    if diff_fn is None:
        changed, deleted = diff_trees(agent_dir, work, deadline=deadline)
    else:
        changed, deleted = diff_fn(agent_dir, work)
    shutil.rmtree(snap, ignore_errors=True)
    os.makedirs(snap, mode=_SNAP_DIR_MODE)
    real_agent = os.path.realpath(agent_dir)
    for rel in changed:
        _stage_changed_file(agent_dir, real_agent, snap, rel)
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
