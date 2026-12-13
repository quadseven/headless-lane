"""The pull request body, in the fleet's exact format.

The agent ends its run with one JSON object; this module validates it and
renders the body. A body that would not pass review is not sent.
"""

import json
import re

SIZES = ("XS", "S", "M", "L")


class InvalidPlan(ValueError):
    """The agent's PR plan is missing required fields or contains forbidden keywords."""

    def __init__(self, message: str, code: str = "invalid_pr_plan"):
        super().__init__(message)
        self.code = code


def last_json_object(text: str):
    """The last {...} object in the agent's final message, or None."""
    decoder = json.JSONDecoder()
    best = None
    for start in [i for i, ch in enumerate(text) if ch == "{"]:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(value, dict):
            best = value  # later starts win; nested objects are skipped below
    if best is not None and not ({"why", "summary"} & best.keys()):
        # the last parsed object was nested inside the plan; find the outer one
        for start in [i for i, ch in enumerate(text) if ch == "{"]:
            try:
                value, _ = decoder.raw_decode(text, start)
            except ValueError:
                continue
            if isinstance(value, dict) and {"why", "summary"} & value.keys():
                best = value
    return best


CLOSING = re.compile(
    r"\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\b\s*:?\s*"
    r"(https?://\S+|([\w.-]+/[\w.-]+)?#\d|GH-\d)", re.I)


def neutral(text) -> str:
    """Agent prose may not reference issues: GitHub links or closes on those."""
    text = str(text).strip()
    text = re.sub(r"https?://\S*github\.com/\S+/(issues|pull)/\d+\S*", "(link removed)", text,
                  flags=re.I)
    text = re.sub(r"\bGH-(\d+)", r"issue \1", text, flags=re.I)
    return re.sub(r"([\w.-]+/[\w.-]+)?#(\d+)", r"issue \2", text)


def render(issue_number: int, plan: dict) -> str:
    why = neutral(plan.get("why", ""))
    summary = [neutral(s) for s in plan.get("summary", []) if str(s).strip()]
    criteria = [neutral(s) for s in plan.get("acceptance", []) if str(s).strip()]
    size = str(plan.get("size", "")).strip().upper()
    out_of_scope = neutral(plan.get("out_of_scope", ""))
    problems = []
    if not why:
        problems.append("no why")
    if not summary:
        problems.append("no summary")
    if len(criteria) < 3:
        problems.append("fewer than 3 acceptance criteria")
    if size not in SIZES:
        problems.append("size not one of XS/S/M/L")
    if not out_of_scope:
        problems.append("no out of scope")
    if problems:
        raise InvalidPlan("PR plan rejected: " + ", ".join(problems), code="invalid_pr_plan")
    body = [
        "## Why", "", why, "",
        "## Summary", "", *("- " + s for s in summary), "",
        "## Acceptance criteria", "", *("- [ ] " + c for c in criteria), "",
        f"Size: {size}", "",
        "## Out of scope", "", out_of_scope, "",
        f"Refs #{issue_number}", "",
        "Opened by headless-lane, a coding-agent worker lane running on a Fly.io Sprite."
        " It never merges; a person reviews and merges.",
    ]
    text = "\n".join(body)
    if CLOSING.search(text):
        raise InvalidPlan("PR plan rejected: closing keyword", code="pr_plan_closing_keyword")
    return text
