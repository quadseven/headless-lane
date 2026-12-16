"""Pure change-set and unittest red/green result validation helpers."""

import re
import sys
from collections.abc import Iterable, Sequence
from typing import Any, NoReturn

from .errors import Rejected

FORBIDDEN_PREFIXES: tuple[str, ...] = (".github/", "lane/", "deploy/")


def split_changes(
    files: Sequence[str], deleted: Iterable[str] = ()
) -> tuple[list[str], list[str]]:
    """Validate the change set; return (test files, other files)."""
    bad = [f for f in files if f.startswith(FORBIDDEN_PREFIXES)]
    if bad:
        raise Rejected(
            "touched files the lane may not change: " + ", ".join(bad),
            code="forbidden_path_modified",
        )
    tests = [f for f in files if f.startswith("tests/")]
    other = [f for f in files if not f.startswith("tests/")]
    deleted_set = set(deleted)
    if not any(f not in deleted_set for f in tests):
        raise Rejected("no test was written", code="missing_tests")
    if not other:
        raise Rejected(
            "only tests changed; nothing was fixed", code="only_tests_changed"
        )
    return tests, other


_UNITTEST_SUMMARY: re.Pattern[str] = re.compile(
    r"^-{70}\r?\n"
    r"Ran (?P<ran>\d+) tests? in [0-9.]+s\r?\n"
    r"\r?\n"
    r"(?P<status>OK|FAILED|NO TESTS RAN)"
    r"(?: \((?P<details>[^)\r\n]+)\))?\s*\Z",
    re.M,
)


def _parse_unittest_details(details: str | None) -> dict[str, int] | None:
    """Parse comma-separated unittest detail counts, or return None if invalid."""
    counts = {
        "failures": 0,
        "errors": 0,
        "skipped": 0,
        "expected failures": 0,
        "unexpected successes": 0,
    }
    if not details:
        return counts
    for part in details.split(","):
        key, sep, val = part.strip().partition("=")
        if not (sep and key in counts and val.isdigit()):
            return None
        counts[key] = int(val)
    return counts


def parse_unittest_result(stderr: str | None) -> dict[str, Any] | None:
    """Parse unittest's final summary footer from stderr, or return None."""
    match = _UNITTEST_SUMMARY.search(stderr or "")
    if not match:
        return None
    counts = _parse_unittest_details(match.group("details"))
    if counts is None:
        return None
    return {
        "ran": int(match.group("ran")),
        "status": match.group("status"),
        "failures": counts["failures"],
        "errors": counts["errors"],
        "skipped": counts["skipped"],
        "expected_failures": counts["expected failures"],
        "unexpected_successes": counts["unexpected successes"],
    }


def _validate_red_result(red: Any, red_res: dict[str, Any] | None) -> None:
    """Verify that the red check failed cleanly with real unittest failures."""
    if red.returncode == 0:
        raise Rejected(
            "the new tests pass without the fix, so they prove nothing",
            code="tests_pass_on_base",
        )
    if red_res is None:
        raise Rejected(
            "red check did not emit a parseable unittest summary",
            code="red_check_invalid",
        )
    if red_res["ran"] == 0:
        raise Rejected("red check ran 0 unittest cases", code="red_check_invalid")
    if red_res["status"] != "FAILED" or (
        red_res["failures"] + red_res["errors"] + red_res["unexpected_successes"] == 0
    ):
        raise Rejected(
            "red check did not record a unittest failure", code="red_check_invalid"
        )
    if red_res["skipped"] > 0:
        raise Rejected("red check skipped tests", code="red_check_invalid")


def _reject_green_with_log(green: Any, message: str, *, code: str) -> NoReturn:
    """Log the green check output tail to stderr and raise Rejected."""
    print((green.stdout + green.stderr)[-1500:], file=sys.stderr)
    raise Rejected(message, code=code)


def _validate_green_result(
    green: Any, green_res: dict[str, Any] | None, red_res: dict[str, Any]
) -> None:
    """Verify that the green check passed cleanly without losing or skipping tests."""
    if green.returncode != 0:
        _reject_green_with_log(
            green,
            "checks fail with the fix (log kept on the lane)",
            code="checks_failed",
        )
    if green_res is None:
        _reject_green_with_log(
            green,
            "green check did not emit a parseable unittest summary",
            code="green_check_invalid",
        )
    if green_res["ran"] == 0:
        _reject_green_with_log(
            green,
            "green check ran 0 unittest cases",
            code="green_check_invalid",
        )
    if green_res["status"] != "OK":
        _reject_green_with_log(
            green,
            "green check did not record a clean unittest pass",
            code="green_check_invalid",
        )
    if green_res["skipped"] > 0 or green_res["expected_failures"] > 0:
        raise Rejected(
            "green check had skipped or expected-failure tests",
            code="green_check_invalid",
        )
    if green_res["ran"] < red_res["ran"]:
        raise Rejected(
            "green check ran fewer tests than red check", code="green_check_invalid"
        )
