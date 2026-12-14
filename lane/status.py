"""Disk-backed lane status and allowlisted safe reason codes (stdlib only).

Persists a root-owned JSON status snapshot inside LANE_WORKDIR (mode 0600)
via atomic temp-file replacement so state survives Sprite sleep and restarts.
All failure and trust-gate skip summaries come strictly from fixed allowlists
so raw stderr, git output, agent output, file contents, and stack traces never
leave the lane log.
"""

import datetime
import json
import os
import subprocess
import tempfile
import threading

STATUS_FILENAME = "status.json"

FAILURE_REASONS = {
    # 18 Rejected sites in lane/tick.py
    "agent_user_requires_root": "agent user isolation requires the lane to run as root",
    "agent_processes_stuck": "agent processes could not be terminated",
    "agent_created_git_path": "agent created a forbidden .git path",
    "agent_created_symlink": "agent created a forbidden symlink",
    "agent_special_file": "agent left a special or hard-linked file",
    "path_outside_agent_copy": "a changed file resolves outside the agent workspace",
    "path_escapes_tree": "a target path escapes the repository tree",
    "path_is_symlink": "a target path is a symlink",
    "forbidden_path_modified": "agent modified files the lane is not allowed to change",
    "missing_tests": "no test was written",
    "only_tests_changed": "only test files changed; no fix was made",
    "tests_pass_on_base": "new tests pass on the base commit without the fix",
    "red_check_invalid": "red check did not record a valid unittest failure",
    "checks_failed": "checks failed with the proposed fix",
    "green_check_invalid": "green check did not record a valid unittest pass",
    "secret_detected": "a credential-shaped string was detected in the output",
    "agent_nonzero_exit": "coding agent exited with a non-zero status",
    "changeset_drifted": "the change set drifted between verification and commit",
    "missing_pr_plan": "agent did not provide a PR plan",
    "title_closing_keyword": "issue title contains a closing keyword",
    # 2 ValueError sites in lane/prbody.py (PR plan rejections, not internal errors)
    "invalid_pr_plan": "PR plan is missing or has invalid required fields",
    "pr_plan_closing_keyword": "PR plan contains a closing keyword",
    # 2 RuntimeError sites (lane/tick.py git() and lane/github.py GitHub.call())
    "git_error": "a git command failed",
    "github_api_error": "a GitHub API request failed",
    # 3 ValueError sites in lane/github.py
    "invalid_github_path": "an invalid GitHub API path was requested",
    "insecure_github_url": "a non-HTTPS GitHub API URL was rejected",
    "invalid_issue_number": "an invalid GitHub issue number was requested",
    # Operational / fallback codes
    "timeout": "the wall-clock cap was reached",
    "rejected": "the lane refused the change",
    "internal_error": "an internal error occurred",
}

SKIP_REASONS = {
    "issue_not_readable": "issue is not readable",
    "no_label_event": "issue has no qualifying label event",
    "unknown_labeller": "label was applied by an unknown actor",
    "untrusted_labeller": "label was applied by an actor without write access",
    "hidden_markup": "issue body contains hidden markup or invisible characters",
    "edited_after_label": "issue body was edited after it was labelled",
    "retitled_after_label": "issue title was changed after it was labelled",
    "untrusted_issue": "issue did not pass the trust gate",
}

_lock = threading.Lock()


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_error(err: BaseException) -> tuple[str, str]:
    """Map an exception to an allowlisted (reason_code, safe_summary) pair."""
    if isinstance(err, subprocess.TimeoutExpired):
        return "timeout", FAILURE_REASONS["timeout"]
    code = getattr(err, "code", None)
    if isinstance(code, str) and code in FAILURE_REASONS:
        return code, FAILURE_REASONS[code]
    if type(err).__name__ == "Rejected":
        return "rejected", FAILURE_REASONS["rejected"]
    return "internal_error", FAILURE_REASONS["internal_error"]


_EXACT_SKIP_REASONS = {
    "issue not readable": "issue_not_readable",
    "no label event": "no_label_event",
    "label applied by an unknown actor": "unknown_labeller",
    "edited after it was labelled": "edited_after_label",
    "retitled after it was labelled": "retitled_after_label",
}

_PREFIX_SKIP_REASONS = (
    ("labelled by ", "no write access", "untrusted_labeller"),
    ("body hides text", "", "hidden_markup"),
)


def _match_skip_code(text: str) -> str:
    exact = _EXACT_SKIP_REASONS.get(text)
    if exact is not None:
        return exact
    for prefix, required, code in _PREFIX_SKIP_REASONS:
        if text.startswith(prefix) and required in text:
            return code
    return "untrusted_issue"


def classify_skip(reason: str) -> tuple[str, str]:
    """Map a GitHub.untrusted_reason string to an allowlisted (reason_code, safe_summary)."""
    code = _match_skip_code(str(reason or ""))
    return code, SKIP_REASONS[code]


def status_path(workdir: str) -> str:
    return os.path.join(workdir, STATUS_FILENAME)


def _default_state() -> dict:
    return {
        "busy": False,
        "active": {
            "issue_number": None,
            "stage": None,
            "started_at": None,
            "last_heartbeat_at": None,
        },
        "last": {
            "outcome": None,
            "issue_number": None,
            "reason_code": None,
            "reason_summary": None,
            "finished_at": None,
        },
        "reported_skips": {},
    }


def _normalize(raw) -> dict:
    state = _default_state()
    if not isinstance(raw, dict):
        return state
    state["busy"] = bool(raw.get("busy", False))
    if isinstance(raw.get("active"), dict):
        for key in state["active"]:
            if key in raw["active"]:
                state["active"][key] = raw["active"][key]
    if isinstance(raw.get("last"), dict):
        for key in state["last"]:
            if key in raw["last"]:
                state["last"][key] = raw["last"][key]
    if isinstance(raw.get("reported_skips"), dict):
        skips = {}
        for k, v in raw["reported_skips"].items():
            if isinstance(k, str) and isinstance(v, dict) and v.get("reason_code") in SKIP_REASONS:
                code = v["reason_code"]
                skips[k] = {
                    "reason_code": code,
                    "reason_summary": SKIP_REASONS[code],
                    "reported_at": v.get("reported_at"),
                }
        state["reported_skips"] = skips
    return state


def _load_unlocked(workdir: str) -> dict:
    try:
        with open(status_path(workdir), encoding="utf-8") as fh:
            return _normalize(json.load(fh))
    except (OSError, ValueError, TypeError):
        return _default_state()


def _save_unlocked(workdir: str, state: dict) -> dict:
    os.makedirs(workdir, exist_ok=True)
    target = status_path(workdir)
    data = (json.dumps(state, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(dir=workdir, prefix=".status.", suffix=".tmp")
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return state


def load(workdir: str) -> dict:
    with _lock:
        return _load_unlocked(workdir)


def start_tick(workdir: str, stage: str = "queue") -> dict:
    now = utc_now()
    with _lock:
        state = _load_unlocked(workdir)
        state["busy"] = True
        state["active"] = {
            "issue_number": None,
            "stage": stage,
            "started_at": now,
            "last_heartbeat_at": now,
        }
        return _save_unlocked(workdir, state)


def update_active(workdir: str, *, issue_number=..., stage=...) -> dict:
    now = utc_now()
    with _lock:
        state = _load_unlocked(workdir)
        state["busy"] = True
        if state["active"].get("started_at") is None:
            state["active"]["started_at"] = now
        if issue_number is not ...:
            state["active"]["issue_number"] = issue_number
        if stage is not ...:
            state["active"]["stage"] = stage
        state["active"]["last_heartbeat_at"] = now
        return _save_unlocked(workdir, state)


def touch_heartbeat(workdir: str) -> dict:
    now = utc_now()
    with _lock:
        state = _load_unlocked(workdir)
        state["active"]["last_heartbeat_at"] = now
        return _save_unlocked(workdir, state)


def finish_tick(
    workdir: str,
    *,
    outcome: str,
    issue_number=None,
    reason_code=None,
    reason_summary=None,
) -> dict:
    now = utc_now()
    safe_code = None
    safe_summary = None
    if reason_code in FAILURE_REASONS:
        safe_code = reason_code
        safe_summary = FAILURE_REASONS[reason_code]
    elif reason_code in SKIP_REASONS:
        safe_code = reason_code
        safe_summary = SKIP_REASONS[reason_code]
    elif reason_code is not None:
        safe_code = "internal_error"
        safe_summary = FAILURE_REASONS["internal_error"]
    elif reason_summary is not None:
        safe_summary = None
    with _lock:
        state = _load_unlocked(workdir)
        state["busy"] = False
        state["active"] = {
            "issue_number": None,
            "stage": None,
            "started_at": None,
            "last_heartbeat_at": None,
        }
        state["last"] = {
            "outcome": outcome,
            "issue_number": issue_number,
            "reason_code": safe_code,
            "reason_summary": safe_summary,
            "finished_at": now,
        }
        return _save_unlocked(workdir, state)


def record_skip(workdir: str, issue_number: int, reason_code: str, reason_summary: str) -> bool:
    """Record a trust-gate skip; return True if this (issue, reason) is new."""
    code = reason_code if reason_code in SKIP_REASONS else "untrusted_issue"
    summary = SKIP_REASONS[code]
    key = str(issue_number)
    now = utc_now()
    with _lock:
        state = _load_unlocked(workdir)
        prev = state["reported_skips"].get(key)
        if prev and prev.get("reason_code") == code:
            return False
        state["reported_skips"][key] = {
            "reason_code": code,
            "reason_summary": summary,
            "reported_at": now,
        }
        _save_unlocked(workdir, state)
        return True


def clear_skip(workdir: str, issue_number: int) -> None:
    key = str(issue_number)
    with _lock:
        state = _load_unlocked(workdir)
        if key in state["reported_skips"]:
            del state["reported_skips"][key]
            _save_unlocked(workdir, state)


def prune_skips(workdir: str, keep_issue_numbers) -> None:
    keep = {str(n) for n in keep_issue_numbers}
    with _lock:
        state = _load_unlocked(workdir)
        existing = state["reported_skips"]
        pruned = {k: v for k, v in existing.items() if k in keep}
        if len(pruned) != len(existing):
            state["reported_skips"] = pruned
            _save_unlocked(workdir, state)
