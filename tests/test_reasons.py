"""Focused unit tests for lane.reasons allowlists and classifiers."""

import re
import subprocess
import unittest

from lane import reasons, status
from lane.errors import Rejected

_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class ReasonAllowlists(unittest.TestCase):
    def test_failure_reasons_invariants(self):
        self.assertIsInstance(reasons.FAILURE_REASONS, dict)
        self.assertTrue(reasons.FAILURE_REASONS)
        for required in ("timeout", "rejected", "internal_error"):
            self.assertIn(required, reasons.FAILURE_REASONS)
        for code, summary in reasons.FAILURE_REASONS.items():
            with self.subTest(code=code):
                self.assertIsInstance(code, str)
                self.assertRegex(code, _SNAKE_CASE_RE)
                self.assertIsInstance(summary, str)
                self.assertTrue(summary.strip())

    def test_skip_reasons_invariants(self):
        self.assertIsInstance(reasons.SKIP_REASONS, dict)
        self.assertTrue(reasons.SKIP_REASONS)
        self.assertIn("untrusted_issue", reasons.SKIP_REASONS)
        for code, summary in reasons.SKIP_REASONS.items():
            with self.subTest(code=code):
                self.assertIsInstance(code, str)
                self.assertRegex(code, _SNAKE_CASE_RE)
                self.assertIsInstance(summary, str)
                self.assertTrue(summary.strip())

    def test_skip_lookup_tables_reference_allowlisted_codes(self):
        for raw, code in reasons._EXACT_SKIP_REASONS.items():
            with self.subTest(raw=raw):
                self.assertIn(code, reasons.SKIP_REASONS)
        for prefix, _required, code in reasons._PREFIX_SKIP_REASONS:
            with self.subTest(prefix=prefix):
                self.assertIn(code, reasons.SKIP_REASONS)


class ClassifyError(unittest.TestCase):
    def test_timeout_expired_takes_precedence(self):
        err = subprocess.TimeoutExpired(["python3"], 5)
        self.assertEqual(
            reasons.classify_error(err),
            ("timeout", reasons.FAILURE_REASONS["timeout"]),
        )
        # Even if a TimeoutExpired instance has a .code attribute, timeout wins.
        err.code = "git_error"
        self.assertEqual(
            reasons.classify_error(err),
            ("timeout", reasons.FAILURE_REASONS["timeout"]),
        )

    def test_allowlisted_code_attribute_maps_directly(self):
        codes = (
            "missing_tests",
            "invalid_pr_plan",
            "github_api_error",
            "git_error",
        )
        for code in codes:
            with self.subTest(code=code):
                err = RuntimeError("raw stderr should never appear")
                err.code = code
                got_code, got_summary = reasons.classify_error(err)
                self.assertEqual(got_code, code)
                self.assertEqual(got_summary, reasons.FAILURE_REASONS[code])
                self.assertNotIn("raw stderr", got_summary)

    def test_rejected_without_allowlisted_code_maps_to_rejected(self):
        err = Rejected("sensitive detail")
        code, summary = reasons.classify_error(err)
        self.assertEqual(code, "rejected")
        self.assertEqual(summary, reasons.FAILURE_REASONS["rejected"])
        self.assertNotIn("sensitive detail", summary)

    def test_rejected_with_unknown_or_non_string_code_falls_back_to_rejected(self):
        for bad_code in ("not_allowlisted", 123, None):
            with self.subTest(bad_code=bad_code):
                err = Rejected("sensitive detail", code=bad_code)
                self.assertEqual(
                    reasons.classify_error(err),
                    ("rejected", reasons.FAILURE_REASONS["rejected"]),
                )

    def test_unexpected_errors_fall_back_to_internal_error(self):
        for err in (
            RuntimeError("secret output"),
            ValueError("bad input"),
            KeyError("missing"),
        ):
            with self.subTest(exc_type=type(err).__name__):
                code, summary = reasons.classify_error(err)
                self.assertEqual(code, "internal_error")
                self.assertEqual(summary, reasons.FAILURE_REASONS["internal_error"])
                self.assertNotIn("secret output", summary)

    def test_unlisted_or_non_string_code_on_generic_error_maps_to_internal_error(self):
        for bad_code in ("unknown_reason", 42, ["git_error"]):
            with self.subTest(bad_code=bad_code):
                err = RuntimeError("secret")
                err.code = bad_code
                self.assertEqual(
                    reasons.classify_error(err),
                    ("internal_error", reasons.FAILURE_REASONS["internal_error"]),
                )


class ClassifySkip(unittest.TestCase):
    def test_exact_skip_matches(self):
        for raw, expected_code in reasons._EXACT_SKIP_REASONS.items():
            with self.subTest(raw=raw):
                self.assertEqual(reasons._match_skip_code(raw), expected_code)
                self.assertEqual(
                    reasons.classify_skip(raw),
                    (expected_code, reasons.SKIP_REASONS[expected_code]),
                )

    def test_prefix_skip_matches(self):
        cases = (
            (
                "labelled by outside_user, who has no write access",
                "untrusted_labeller",
                "outside_user",
            ),
            (
                "body hides text (comments, collapsed blocks or invisible characters)",
                "hidden_markup",
                "collapsed",
            ),
        )
        for raw, expected_code, raw_fragment in cases:
            with self.subTest(raw=raw):
                code, summary = reasons.classify_skip(raw)
                self.assertEqual(code, expected_code)
                self.assertEqual(summary, reasons.SKIP_REASONS[expected_code])
                self.assertNotIn(raw_fragment, summary)

    def test_prefix_match_requires_required_substring(self):
        raw = "labelled by maintainer, who has write access"
        self.assertEqual(
            reasons.classify_skip(raw),
            ("untrusted_issue", reasons.SKIP_REASONS["untrusted_issue"]),
        )

    def test_unrecognized_and_empty_inputs_fall_back_to_untrusted_issue(self):
        inputs = (
            "",
            None,
            "completely unknown reason",
            "  edited after it was labelled",
        )
        for raw in inputs:
            with self.subTest(raw=raw):
                code, summary = reasons.classify_skip(raw)
                self.assertEqual(code, "untrusted_issue")
                self.assertEqual(summary, reasons.SKIP_REASONS["untrusted_issue"])
                self.assertNotIn("completely unknown", summary)


class StatusBackwardsCompatibility(unittest.TestCase):
    def test_status_reexports_reason_symbols_identically(self):
        exported = (
            "FAILURE_REASONS",
            "SKIP_REASONS",
            "_EXACT_SKIP_REASONS",
            "_PREFIX_SKIP_REASONS",
            "classify_error",
            "_match_skip_code",
            "classify_skip",
        )
        for name in exported:
            with self.subTest(symbol=name):
                self.assertIs(getattr(status, name), getattr(reasons, name))


if __name__ == "__main__":
    unittest.main()
