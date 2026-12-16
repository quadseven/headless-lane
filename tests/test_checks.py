"""Unit tests for lane.checks validation helpers and lane.errors exceptions."""

import io
import types
import unittest
import unittest.mock

from lane import checks, config, errors, tick


def _proc(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> types.SimpleNamespace:
    """Return a minimal subprocess result double."""
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _summary(
    ran: int,
    status: str,
    details: str = "",
    *,
    newline: str = "\n",
    prefix: str = "",
) -> str:
    """Build a unittest stderr summary footer."""
    tail = f"{status} ({details})" if details else status
    unit = "test" if ran == 1 else "tests"
    return (
        f"{prefix}"
        f"{'-' * 70}{newline}"
        f"Ran {ran} {unit} in 0.012s{newline}"
        f"{newline}"
        f"{tail}{newline}"
    )


class RejectedErrorTests(unittest.TestCase):
    """Verify Rejected stores its message and reason code."""

    def test_default_and_explicit_codes(self):
        default_err = errors.Rejected("not good enough")
        self.assertEqual(str(default_err), "not good enough")
        self.assertEqual(default_err.code, "rejected")

        coded_err = errors.Rejected("no tests", code="missing_tests")
        self.assertEqual(str(coded_err), "no tests")
        self.assertEqual(coded_err.code, "missing_tests")


class SplitChangesTests(unittest.TestCase):
    """Verify change-set partitioning and guardrail rejections."""

    def test_valid_split(self):
        tests, other = checks.split_changes(
            ["tests/test_a.py", "kitchen/a.py", "tests/test_b.py", "README.md"],
            deleted=["tests/test_b.py"],
        )
        self.assertEqual(tests, ["tests/test_a.py", "tests/test_b.py"])
        self.assertEqual(other, ["kitchen/a.py", "README.md"])

    def test_rejects_forbidden_prefixes(self):
        for path in (
            ".github/workflows/test.yml",
            "lane/tick.py",
            "deploy/setup.sh",
        ):
            with self.subTest(path=path):
                with self.assertRaises(errors.Rejected) as ctx:
                    checks.split_changes(["tests/test_a.py", path])
                self.assertEqual(ctx.exception.code, "forbidden_path_modified")
                self.assertIn(path, str(ctx.exception))

    def test_rejects_missing_tests(self):
        with self.assertRaises(errors.Rejected) as ctx:
            checks.split_changes(["kitchen/a.py"])
        self.assertEqual(ctx.exception.code, "missing_tests")

    def test_rejects_only_deleted_tests(self):
        with self.assertRaises(errors.Rejected) as ctx:
            checks.split_changes(
                ["tests/test_old.py", "kitchen/a.py"],
                deleted=["tests/test_old.py"],
            )
        self.assertEqual(ctx.exception.code, "missing_tests")

    def test_rejects_only_tests_changed(self):
        with self.assertRaises(errors.Rejected) as ctx:
            checks.split_changes(["tests/test_a.py"])
        self.assertEqual(ctx.exception.code, "only_tests_changed")


class ChangeSet(unittest.TestCase):
    """Verify change-set rules via lane.tick re-exports and default check command."""

    def test_needs_a_test_and_a_fix(self):
        """Require at least one test file and one non-test file."""
        self.assertEqual(
            tick.split_changes(["tests/t.py", "kitchen/k.py"]),
            (["tests/t.py"], ["kitchen/k.py"]),
        )
        with self.assertRaises(tick.Rejected):
            tick.split_changes(["kitchen/k.py"])
        with self.assertRaises(tick.Rejected):
            tick.split_changes(["tests/t.py"])

    def test_refuses_the_lane_and_workflow_files(self):
        """Reject edits to forbidden workflow, lane, or deploy paths."""
        for path in (".github/workflows/x.yml", "lane/tick.py", "deploy/setup.sh"):
            with self.assertRaises(tick.Rejected):
                tick.split_changes(["tests/t.py", path])

    def test_refuses_changes_that_only_delete_tests(self):
        """Reject change sets whose only test edits are deletions."""
        with self.assertRaises(tick.Rejected):
            tick.split_changes(
                ["tests/t.py", "kitchen/k.py"], deleted=["tests/t.py"]
            )

    def test_default_check_cmd_uses_safe_path(self):
        """Ensure the default check command enables Python safe path mode (-P)."""
        cfg = config.load(
            {"LANE_REPO": "o/r", "LANE_APP_ID": "1", "LANE_INSTALLATION_ID": "2"}
        )
        self.assertIn(" -P ", f" {cfg.check_cmd} ")


class ParseUnittestDetailsTests(unittest.TestCase):
    """Verify parsing of parenthetical unittest summary detail strings."""

    def test_none_and_empty_return_zeroed_counts(self):
        """Return all five unittest detail keys initialized to zero when empty."""
        expected = {
            "failures": 0,
            "errors": 0,
            "skipped": 0,
            "expected failures": 0,
            "unexpected successes": 0,
        }
        for details in (None, ""):
            with self.subTest(details=details):
                self.assertEqual(checks._parse_unittest_details(details), expected)

    def test_parses_single_and_multi_key_details_with_spaces(self):
        """Parse single and multi-key details including spaced keys and whitespace."""
        cases = (
            (
                "failures=3",
                {
                    "failures": 3,
                    "errors": 0,
                    "skipped": 0,
                    "expected failures": 0,
                    "unexpected successes": 0,
                },
            ),
            (
                "  expected failures=1, unexpected successes=2  ",
                {
                    "failures": 0,
                    "errors": 0,
                    "skipped": 0,
                    "expected failures": 1,
                    "unexpected successes": 2,
                },
            ),
            (
                " failures=1 , errors=2 , skipped=3 , "
                "expected failures=4 , unexpected successes=5 ",
                {
                    "failures": 1,
                    "errors": 2,
                    "skipped": 3,
                    "expected failures": 4,
                    "unexpected successes": 5,
                },
            ),
        )
        for details, expected in cases:
            with self.subTest(details=details):
                self.assertEqual(checks._parse_unittest_details(details), expected)

    def test_returns_none_for_invalid_details(self):
        """Return None when any detail entry is malformed or has an invalid value."""
        for details in (
            "failures",
            "unknown=1",
            "failures=abc",
            "failures=-1",
            "failures=1,",
            "failures=1, ",
        ):
            with self.subTest(details=details):
                self.assertIsNone(checks._parse_unittest_details(details))


class ParseUnittestResultTests(unittest.TestCase):
    """Verify parsing of unittest summary footers."""

    def test_parses_ok_footer(self):
        res = checks.parse_unittest_result(_summary(5, "OK", prefix=".....\n"))
        self.assertEqual(
            res,
            {
                "ran": 5,
                "status": "OK",
                "failures": 0,
                "errors": 0,
                "skipped": 0,
                "expected_failures": 0,
                "unexpected_successes": 0,
            },
        )

    def test_parses_failed_with_all_detail_counters(self):
        details = (
            "failures=1, errors=2, skipped=3, "
            "expected failures=4, unexpected successes=5"
        )
        res = checks.parse_unittest_result(_summary(15, "FAILED", details))
        self.assertEqual(
            res,
            {
                "ran": 15,
                "status": "FAILED",
                "failures": 1,
                "errors": 2,
                "skipped": 3,
                "expected_failures": 4,
                "unexpected_successes": 5,
            },
        )

    def test_parses_no_tests_ran(self):
        res = checks.parse_unittest_result(_summary(0, "NO TESTS RAN"))
        self.assertEqual(
            res,
            {
                "ran": 0,
                "status": "NO TESTS RAN",
                "failures": 0,
                "errors": 0,
                "skipped": 0,
                "expected_failures": 0,
                "unexpected_successes": 0,
            },
        )

    def test_parses_crlf_line_endings(self):
        stderr = _summary(1, "FAILED", "failures=1", newline="\r\n", prefix="F\r\n")
        res = checks.parse_unittest_result(stderr)
        self.assertIsNotNone(res)
        if res is not None:
            self.assertEqual(res["ran"], 1)
            self.assertEqual(res["status"], "FAILED")
            self.assertEqual(res["failures"], 1)

    def test_returns_none_for_malformed_details(self):
        for bad_details in (
            "failures",
            "unknown=1",
            "failures=abc",
            "failures=1, bogus=2",
        ):
            with self.subTest(details=bad_details):
                self.assertIsNone(
                    checks.parse_unittest_result(_summary(1, "FAILED", bad_details))
                )

    def test_returns_none_for_unparseable_stderr(self):
        for stderr in (
            None,
            "",
            "SyntaxError: invalid syntax\n",
            f"{'-' * 69}\nRan 1 test in 0.001s\n\nOK\n",
            _summary(1, "OK") + "trailing output\n",
        ):
            with self.subTest(stderr=stderr):
                self.assertIsNone(checks.parse_unittest_result(stderr))

    def test_parse_unittest_result_handles_spacing_and_malformed_footers(self):
        bar = "-" * 70
        spaced = f"{bar}\nRan 5 tests in 0.012s\n\nFAILED (failures=1, errors=2, skipped=1)\n"
        self.assertEqual(
            checks.parse_unittest_result(spaced),
            {
                "ran": 5,
                "status": "FAILED",
                "failures": 1,
                "errors": 2,
                "skipped": 1,
                "expected_failures": 0,
                "unexpected_successes": 0,
            },
        )
        compact = (
            f"{bar}\nRan 4 tests in 0.005s\n\n"
            "OK (skipped=1,expected failures=2,unexpected successes=1)\n"
        )
        self.assertEqual(
            checks.parse_unittest_result(compact),
            {
                "ran": 4,
                "status": "OK",
                "failures": 0,
                "errors": 0,
                "skipped": 1,
                "expected_failures": 2,
                "unexpected_successes": 1,
            },
        )
        for bad in (
            "",
            "no summary footer here\n",
            f"{bar}\nRan 2 tests in 0.001s\n\nFAILED (unknown=1)\n",
            f"{bar}\nRan 2 tests in 0.001s\n\nFAILED (failures=two)\n",
            f"{bar}\nRan 2 tests in 0.001s\n\nFAILED (failures=1, )\n",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(checks.parse_unittest_result(bad))


class ValidateRedResultTests(unittest.TestCase):
    """Verify red-phase validation rules."""

    def test_accepts_valid_red_failure_variants(self):
        for counters in (
            {"failures": 1, "errors": 0, "unexpected_successes": 0},
            {"failures": 0, "errors": 1, "unexpected_successes": 0},
            {"failures": 0, "errors": 0, "unexpected_successes": 1},
        ):
            res = {
                "ran": 2,
                "status": "FAILED",
                "skipped": 0,
                "expected_failures": 0,
                **counters,
            }
            with self.subTest(counters=counters):
                checks._validate_red_result(_proc(returncode=1), res)

    def test_rejects_passing_on_base(self):
        res = checks.parse_unittest_result(_summary(1, "OK"))
        with self.assertRaises(errors.Rejected) as ctx:
            checks._validate_red_result(_proc(returncode=0), res)
        self.assertEqual(ctx.exception.code, "tests_pass_on_base")

    def test_rejects_unparseable_summary(self):
        with self.assertRaises(errors.Rejected) as ctx:
            checks._validate_red_result(_proc(returncode=1), None)
        self.assertEqual(ctx.exception.code, "red_check_invalid")

    def test_rejects_zero_tests_ran(self):
        res = checks.parse_unittest_result(_summary(0, "NO TESTS RAN"))
        with self.assertRaises(errors.Rejected) as ctx:
            checks._validate_red_result(_proc(returncode=1), res)
        self.assertEqual(ctx.exception.code, "red_check_invalid")

    def test_rejects_non_failed_status(self):
        res = checks.parse_unittest_result(_summary(1, "OK"))
        with self.assertRaises(errors.Rejected) as ctx:
            checks._validate_red_result(_proc(returncode=1), res)
        self.assertEqual(ctx.exception.code, "red_check_invalid")

    def test_rejects_failed_with_zero_failure_counts(self):
        res = {
            "ran": 1,
            "status": "FAILED",
            "failures": 0,
            "errors": 0,
            "skipped": 0,
            "expected_failures": 0,
            "unexpected_successes": 0,
        }
        with self.assertRaises(errors.Rejected) as ctx:
            checks._validate_red_result(_proc(returncode=1), res)
        self.assertEqual(ctx.exception.code, "red_check_invalid")

    def test_rejects_skipped_tests(self):
        res = checks.parse_unittest_result(
            _summary(2, "FAILED", "failures=1, skipped=1")
        )
        with self.assertRaises(errors.Rejected) as ctx:
            checks._validate_red_result(_proc(returncode=1), res)
        self.assertEqual(ctx.exception.code, "red_check_invalid")


class ValidateGreenResultTests(unittest.TestCase):
    """Verify green-phase validation rules and stderr logging."""

    def setUp(self):
        parsed = checks.parse_unittest_result(_summary(3, "FAILED", "failures=1"))
        self.assertIsNotNone(parsed)
        self.red_res = parsed or {}

    def test_accepts_valid_green_pass(self):
        green_res = checks.parse_unittest_result(_summary(3, "OK"))
        checks._validate_green_result(_proc(returncode=0), green_res, self.red_res)

        more_res = checks.parse_unittest_result(_summary(5, "OK"))
        checks._validate_green_result(_proc(returncode=0), more_res, self.red_res)

    def test_rejects_nonzero_returncode_and_logs_tail_to_stderr(self):
        buf = io.StringIO()
        long_output = "A" * 1600 + "TAIL_MARKER"
        with (
            unittest.mock.patch.object(checks.sys, "stderr", buf),
            self.assertRaises(errors.Rejected) as ctx,
        ):
            checks._validate_green_result(
                _proc(returncode=1, stdout=long_output, stderr=""),
                None,
                self.red_res,
            )
        self.assertEqual(ctx.exception.code, "checks_failed")
        logged = buf.getvalue()
        self.assertIn("TAIL_MARKER", logged)
        self.assertLessEqual(len(logged.rstrip("\n")), 1500)

    def test_rejects_unparseable_summary_and_logs_stderr(self):
        buf = io.StringIO()
        with (
            unittest.mock.patch.object(checks.sys, "stderr", buf),
            self.assertRaises(errors.Rejected) as ctx,
        ):
            checks._validate_green_result(
                _proc(returncode=0, stderr="unparseable output"),
                None,
                self.red_res,
            )
        self.assertEqual(ctx.exception.code, "green_check_invalid")
        self.assertIn("unparseable output", buf.getvalue())

    def test_rejects_zero_tests_ran_and_logs_stderr(self):
        buf = io.StringIO()
        green_res = checks.parse_unittest_result(_summary(0, "NO TESTS RAN"))
        with (
            unittest.mock.patch.object(checks.sys, "stderr", buf),
            self.assertRaises(errors.Rejected) as ctx,
        ):
            checks._validate_green_result(
                _proc(returncode=0, stderr="NO TESTS RAN"),
                green_res,
                self.red_res,
            )
        self.assertEqual(ctx.exception.code, "green_check_invalid")
        self.assertIn("NO TESTS RAN", buf.getvalue())

    def test_rejects_non_ok_status_and_logs_stderr(self):
        buf = io.StringIO()
        green_res = checks.parse_unittest_result(_summary(3, "FAILED", "failures=1"))
        with (
            unittest.mock.patch.object(checks.sys, "stderr", buf),
            self.assertRaises(errors.Rejected) as ctx,
        ):
            checks._validate_green_result(
                _proc(returncode=0, stderr="FAILED"),
                green_res,
                self.red_res,
            )
        self.assertEqual(ctx.exception.code, "green_check_invalid")
        self.assertIn("FAILED", buf.getvalue())

    def test_rejects_skipped_and_expected_failures(self):
        for details in ("skipped=1", "expected failures=1"):
            green_res = checks.parse_unittest_result(_summary(3, "OK", details))
            with self.subTest(details=details):
                with self.assertRaises(errors.Rejected) as ctx:
                    checks._validate_green_result(
                        _proc(returncode=0), green_res, self.red_res
                    )
                self.assertEqual(ctx.exception.code, "green_check_invalid")

    def test_rejects_fewer_tests_than_red(self):
        green_res = checks.parse_unittest_result(_summary(2, "OK"))
        with self.assertRaises(errors.Rejected) as ctx:
            checks._validate_green_result(_proc(returncode=0), green_res, self.red_res)
        self.assertEqual(ctx.exception.code, "green_check_invalid")


class RejectGreenWithLogTests(unittest.TestCase):
    """Verify _reject_green_with_log logs the output tail and raises Rejected."""

    def test_short_combined_output_printed_in_full(self):
        """Print short combined stdout and stderr in full before raising Rejected."""
        buf = io.StringIO()
        green = _proc(returncode=1, stdout="out-line\n", stderr="err-line")
        with (
            unittest.mock.patch.object(checks.sys, "stderr", buf),
            self.assertRaises(errors.Rejected) as ctx,
        ):
            checks._reject_green_with_log(
                green, "green check failed", code="checks_failed"
            )
        self.assertEqual(str(ctx.exception), "green check failed")
        self.assertEqual(ctx.exception.code, "checks_failed")
        self.assertEqual(buf.getvalue(), "out-line\nerr-line\n")

    def test_long_combined_output_truncated_to_last_1500_chars(self):
        """Print only the final 1500 characters of combined output plus newline."""
        buf = io.StringIO()
        stdout = "X" * 1000
        stderr = "Y" * 900 + "END_TAIL"
        combined = stdout + stderr
        green = _proc(returncode=1, stdout=stdout, stderr=stderr)
        with (
            unittest.mock.patch.object(checks.sys, "stderr", buf),
            self.assertRaises(errors.Rejected) as ctx,
        ):
            checks._reject_green_with_log(
                green, "summary missing", code="green_check_invalid"
            )
        self.assertEqual(str(ctx.exception), "summary missing")
        self.assertEqual(ctx.exception.code, "green_check_invalid")
        self.assertEqual(buf.getvalue(), combined[-1500:] + "\n")

    def test_empty_output_prints_empty_line(self):
        """Print an empty line when stdout and stderr are both empty."""
        buf = io.StringIO()
        green = _proc(returncode=1, stdout="", stderr="")
        with (
            unittest.mock.patch.object(checks.sys, "stderr", buf),
            self.assertRaises(errors.Rejected) as ctx,
        ):
            checks._reject_green_with_log(
                green, "empty output failure", code="green_check_invalid"
            )
        self.assertEqual(str(ctx.exception), "empty output failure")
        self.assertEqual(ctx.exception.code, "green_check_invalid")
        self.assertEqual(buf.getvalue(), "\n")


class TickBoundaryTests(unittest.TestCase):
    """Verify lane.tick exposes only the checks/errors symbols it uses."""

    def test_tick_boundary_for_errors_and_checks_symbols(self):
        self.assertIs(tick.Rejected, errors.Rejected)
        self.assertIs(tick.split_changes, checks.split_changes)
        for name in (
            "FORBIDDEN_PREFIXES",
            "_UNITTEST_SUMMARY",
            "parse_unittest_result",
            "_validate_red_result",
            "_validate_green_result",
        ):
            with self.subTest(symbol=name):
                self.assertFalse(hasattr(tick, name))


if __name__ == "__main__":
    unittest.main()
