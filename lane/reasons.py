"""Allowlisted safe failure and trust-gate skip reason codes (stdlib only).

All failure and trust-gate skip summaries come strictly from fixed allowlists
so raw stderr, git output, agent output, file contents, and stack traces never
leave the lane log.
"""

import subprocess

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


def classify_error(err: BaseException) -> tuple[str, str]:
    """Map an exception to an allowlisted (reason_code, safe_summary) pair."""
    # urllib wraps a connect timeout in URLError and keeps it as the reason.
    cause = getattr(err, "reason", None)
    timeouts = (subprocess.TimeoutExpired, TimeoutError)
    if isinstance(err, timeouts) or isinstance(cause, TimeoutError):
        return "timeout", FAILURE_REASONS["timeout"]
    code = getattr(err, "code", None)
    if isinstance(code, str) and code in FAILURE_REASONS:
        return code, FAILURE_REASONS[code]
    if type(err).__name__ == "Rejected":
        return "rejected", FAILURE_REASONS["rejected"]
    return "internal_error", FAILURE_REASONS["internal_error"]


def _match_skip_code(text: str) -> str:
    exact = _EXACT_SKIP_REASONS.get(text)
    if exact is not None:
        return exact
    for prefix, required, code in _PREFIX_SKIP_REASONS:
        if text.startswith(prefix) and required in text:
            return code
    return "untrusted_issue"


def classify_skip(reason: str) -> tuple[str, str]:
    """Map a GitHub.untrusted_reason string to a (reason_code, safe_summary) pair."""
    code = _match_skip_code(str(reason or ""))
    return code, SKIP_REASONS[code]
