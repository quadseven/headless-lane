"""Disk-backed lane status persistence and tick lifecycle transitions (stdlib only).

Persists a root-owned JSON status snapshot inside LANE_WORKDIR (mode 0600)
via atomic temp-file replacement so state survives Sprite sleep and restarts.
Allowlisted failure and trust-gate skip reason codes live in ``lane.reasons``
and are re-exported here for backwards compatibility.
"""

import datetime
import json
import os
import tempfile
import threading

from .reasons import (
    _EXACT_SKIP_REASONS as _EXACT_SKIP_REASONS,
    _PREFIX_SKIP_REASONS as _PREFIX_SKIP_REASONS,
    FAILURE_REASONS as FAILURE_REASONS,
    SKIP_REASONS as SKIP_REASONS,
    _match_skip_code as _match_skip_code,
    classify_error as classify_error,
    classify_skip as classify_skip,
)

STATUS_FILENAME = "status.json"

_lock = threading.Lock()


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _normalize_skips(raw_skips) -> dict:
    if not isinstance(raw_skips, dict):
        return {}
    skips = {}
    for k, v in raw_skips.items():
        if (
            isinstance(k, str)
            and isinstance(v, dict)
            and v.get("reason_code") in SKIP_REASONS
        ):
            code = v["reason_code"]
            skips[k] = {
                "reason_code": code,
                "reason_summary": SKIP_REASONS[code],
                "reported_at": v.get("reported_at"),
            }
    return skips


def _normalize(raw) -> dict:
    state = _default_state()
    if not isinstance(raw, dict):
        return state
    state["busy"] = bool(raw.get("busy", False))
    for section in ("active", "last"):
        raw_section = raw.get(section)
        if isinstance(raw_section, dict):
            for key in state[section]:
                if key in raw_section:
                    state[section][key] = raw_section[key]
    state["reported_skips"] = _normalize_skips(raw.get("reported_skips"))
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


def record_skip(
    workdir: str, issue_number: int, reason_code: str, reason_summary: str
) -> bool:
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
