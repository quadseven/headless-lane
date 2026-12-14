"""Subprocess wrappers for git operations on the lane's own clone.

All commands run with inherited ``GIT_*`` environment variables scrubbed,
git hooks and fsmonitor disabled, interactive prompts suppressed, and any
GitHub access token passed exclusively via ``GIT_CONFIG_*`` environment
variables (never on the command line).
"""

import base64
import os
import subprocess


class GitCommandError(RuntimeError):
    """A git command on the lane's clone exited non-zero."""

    def __init__(self, message: str, code: str = "git_error") -> None:
        super().__init__(message)
        self.code = code


def git(
    args: list[str] | tuple[str, ...],
    cwd: str | os.PathLike[str],
    token: str = "",
    check: bool = True,
    ident: tuple[str, str] | None = None,
) -> str:
    """Run git with hooks and fsmonitor disabled; pass any token via env only.

    Args:
        args: Git subcommand and arguments (excluding the leading ``"git"``).
        cwd: Working directory for the git command.
        token: Optional GitHub installation token, injected via
            ``http.https://github.com/.extraHeader`` in the subprocess env.
        check: When True, raise ``GitCommandError`` if git exits non-zero.
        ident: Optional ``(name, email)`` tuple for ``user.name``/``user.email``.

    Returns:
        Captured standard output from the git command.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    pairs = [("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false")]
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        pairs.append(
            ("http.https://github.com/.extraHeader", f"Authorization: Basic {basic}")
        )
    if ident:
        pairs += [("user.name", ident[0]), ("user.email", ident[1])]
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for i, (k, v) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"] = k
        env[f"GIT_CONFIG_VALUE_{i}"] = v
    env["GIT_TERMINAL_PROMPT"] = "0"
    cmd = ["git", *args]
    out = subprocess.run(  # noqa: S603, RUF100
        cmd, check=False, cwd=cwd, capture_output=True, text=True, env=env
    )
    if check and out.returncode != 0:
        raise GitCommandError(f"git {args[0]} failed: {out.stderr.strip()[:300]}")
    return out.stdout


def changed_files(cwd: str | os.PathLike[str]) -> list[str]:
    """Return paths git sees as changed from NUL-separated porcelain output.

    Includes both destination and source paths for renames (``R``) and copies
    (``C``).
    """
    out = git(["status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd)
    records = out.split("\0")
    files: list[str] = []
    i = 0
    while i < len(records):
        rec = records[i]
        i += 1
        if len(rec) < 4:
            continue
        files.append(rec[3:])
        if rec[0] in "RC" or rec[1] in "RC":  # rename/copy: the source follows
            if i < len(records) and records[i]:
                files.append(records[i])
            i += 1
    return files
