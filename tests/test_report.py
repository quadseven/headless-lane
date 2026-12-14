"""Unit tests for lane.report formatting and webhook delivery."""

import io
import json
import unittest
import unittest.mock
import urllib.error

from lane import report


class _FakeResponse:
    def __init__(self, status: int):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class ReportFormattingTests(unittest.TestCase):
    def test_line_with_and_without_repository(self):
        self.assertEqual(
            report.line("claim", "claimed #4", "owner/repo"),
            "🦃 **headless-lane** `owner/repo`: claimed #4",
        )
        self.assertEqual(
            report.line("pr", "opened PR #9"),
            "📬 **headless-lane**: opened PR #9",
        )

    def test_line_uses_fallback_icon_for_unknown_kind(self):
        self.assertEqual(
            report.line("unknown-kind", "hello", "owner/repo"),
            "• **headless-lane** `owner/repo`: hello",
        )


class ReportSendTests(unittest.TestCase):
    def test_skips_non_https_urls_without_calling_opener(self):
        opener = unittest.mock.Mock()
        stderr = io.StringIO()
        with unittest.mock.patch.object(report.sys, "stderr", stderr):
            for url in ("", "http://example.com/hook", "ftp://example.com/hook", "file:///etc/hosts"):
                with self.subTest(url=url):
                    self.assertFalse(report.send(url, "claim", "claimed #1", "owner/repo", opener=opener))
        opener.assert_not_called()

    def test_posts_slack_compatible_payload_and_returns_true_on_2xx(self):
        captured = []

        def fake_opener(req, timeout=None):
            captured.append((req, timeout))
            return _FakeResponse(204)

        stderr = io.StringIO()
        with unittest.mock.patch.object(report.sys, "stderr", stderr):
            ok = report.send(
                "https://example.com/v1/gateway/hook",
                "green",
                "all checks pass <@here> & ok",
                "owner/repo",
                opener=fake_opener,
            )

        self.assertTrue(ok)
        self.assertEqual(len(captured), 1)
        req, timeout = captured[0]
        self.assertEqual(timeout, 15)
        self.assertEqual(req.full_url, "https://example.com/v1/gateway/hook")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(req.get_header("User-agent"), "headless-lane")

        payload = json.loads(req.data.decode("utf-8"))
        self.assertEqual(payload["username"], "headless-lane")
        self.assertEqual(
            payload["text"],
            "🟢 *headless-lane* `owner/repo`: all checks pass &lt;@\u200bhere&gt; &amp; ok",
        )
        self.assertNotIn("**", payload["text"])

    def test_truncates_payload_at_1900_characters_before_bold_conversion(self):
        captured = []

        def fake_opener(req, timeout=None):
            captured.append(req)
            return _FakeResponse(200)

        long_text = "x" * 2500
        stderr = io.StringIO()
        with unittest.mock.patch.object(report.sys, "stderr", stderr):
            ok = report.send(
                "https://example.com/v1/gateway/hook",
                "heartbeat",
                long_text,
                "owner/repo",
                opener=fake_opener,
            )

        self.assertTrue(ok)
        payload = json.loads(captured[0].data.decode("utf-8"))
        expected_msg = report.line("heartbeat", long_text, "owner/repo")
        self.assertEqual(payload["text"], expected_msg[:1900].replace("**", "*"))
        self.assertLessEqual(len(payload["text"]), 1900)

    def test_returns_false_on_non_2xx_responses(self):
        stderr = io.StringIO()
        with unittest.mock.patch.object(report.sys, "stderr", stderr):
            for status_code in (199, 300, 302, 400, 404, 500):
                with self.subTest(status_code=status_code):
                    opener = unittest.mock.Mock(return_value=_FakeResponse(status_code))
                    ok = report.send(
                        "https://example.com/v1/gateway/hook",
                        "error",
                        "stopped",
                        "owner/repo",
                        opener=opener,
                    )
                    self.assertFalse(ok)

    def test_isolates_opener_exceptions_and_logs_to_stderr(self):
        for err in (
            urllib.error.URLError("connection refused"),
            TimeoutError("timed out"),
            RuntimeError("unexpected transport error"),
        ):
            with self.subTest(err=type(err).__name__):
                opener = unittest.mock.Mock(side_effect=err)
                stderr = io.StringIO()
                with unittest.mock.patch.object(report.sys, "stderr", stderr):
                    ok = report.send(
                        "https://example.com/v1/gateway/hook",
                        "error",
                        "stopped",
                        "owner/repo",
                        opener=opener,
                    )
                self.assertFalse(ok)
                self.assertIn("report failed:", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
