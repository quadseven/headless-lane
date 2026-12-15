"""Unit tests for lane.report formatting, escaping, delivery, and leak checks."""

import base64
import io
import json
import os
import pathlib
import tempfile
import unittest
import unittest.mock
import urllib.error

from lane import config, report, tick


class _FakeResponse:
    """Minimal context-manager HTTP response stub."""

    def __init__(self, status: int):
        """Record the HTTP status code."""
        self.status = status

    def __enter__(self):
        """Return self on context entry."""
        return self

    def __exit__(self, exc_type, exc, tb):
        """Do not suppress exceptions on context exit."""
        return False


class ReportFormattingTests(unittest.TestCase):
    """Tests for lane.report.line formatting."""

    def test_line_with_and_without_repository(self):
        """Format report lines with and without a repository prefix."""
        self.assertEqual(
            report.line("claim", "claimed #4", "owner/repo"),
            "🦃 **headless-lane** `owner/repo`: claimed #4",
        )
        self.assertEqual(
            report.line("pr", "opened PR #9"),
            "📬 **headless-lane**: opened PR #9",
        )

    def test_line_uses_fallback_icon_for_unknown_kind(self):
        """Use the fallback bullet icon for unrecognized report kinds."""
        self.assertEqual(
            report.line("unknown-kind", "hello", "owner/repo"),
            "• **headless-lane** `owner/repo`: hello",
        )


class ReportSendTests(unittest.TestCase):
    """Tests for lane.report.send webhook delivery."""

    def test_skips_non_https_urls_without_calling_opener(self):
        """Reject empty or non-HTTPS URLs without invoking the opener."""
        opener = unittest.mock.Mock()
        stderr = io.StringIO()
        non_https_urls = (
            "",
            "http://example.com/hook",
            "ftp://example.com/hook",
            "file:///etc/hosts",
        )
        with unittest.mock.patch.object(report.sys, "stderr", stderr):
            for url in non_https_urls:
                with self.subTest(url=url):
                    sent = report.send(
                        url, "claim", "claimed #1", "owner/repo", opener=opener
                    )
                    self.assertFalse(sent)
        opener.assert_not_called()

    def test_posts_slack_compatible_payload_and_returns_true_on_2xx(self):
        """Post escaped JSON payload and return True for 2xx responses."""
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
        expected_text = (
            "🟢 *headless-lane* `owner/repo`: "
            "all checks pass &lt;@\u200bhere&gt; &amp; ok"
        )
        self.assertEqual(payload["text"], expected_text)
        self.assertNotIn("**", payload["text"])

    def test_truncates_payload_at_1900_characters_before_bold_conversion(self):
        """Truncate long messages to 1900 characters before bold conversion."""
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
        """Return False when the webhook responds with a non-2xx status."""
        stderr = io.StringIO()
        with unittest.mock.patch.object(report.sys, "stderr", stderr):
            for status_code in (199, 300, 302, 400, 404, 500):
                with self.subTest(status_code=status_code):
                    opener = unittest.mock.Mock(
                        return_value=_FakeResponse(status_code)
                    )
                    ok = report.send(
                        "https://example.com/v1/gateway/hook",
                        "error",
                        "stopped",
                        "owner/repo",
                        opener=opener,
                    )
                    self.assertFalse(ok)

    def test_isolates_opener_exceptions_and_logs_to_stderr(self):
        """Catch opener errors, log to stderr, and return False."""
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


class NoSecretsPublished(unittest.TestCase):
    """Tests ensuring tokens are blocked and report text is safely escaped."""

    def test_refuses_the_login_token_and_token_shapes(self):
        """Reject login tokens in raw, base64, hex, and known key shapes."""
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, ".claude"))
            pathlib.Path(d, ".claude/.credentials.json").write_text(
                '{"claudeAiOauth": {"accessToken": "opaque-token-value-123456789"}}'
            )
            cfg = config.load(
                {
                    "LANE_REPO": "o/r",
                    "LANE_APP_ID": "1",
                    "LANE_INSTALLATION_ID": "2",
                    "LANE_LOGIN_TEMPLATE": d,
                    "LANE_TICK_SECRET_PATH": os.path.join(d, "none"),
                }
            )
            tick.assert_no_secrets(cfg, [("a.py", b"x = 1")])
            enc = base64.b64encode(b"x = opaque-token-value-123456789")
            bad_payloads = (
                b"t = 'opaque-token-value-123456789'",
                b"k = 'sk-ant-abcdefghijkl'",
                enc,
                b"opaque-token-value-123456789".hex().encode(),
            )
            for bad in bad_payloads:
                with self.assertRaises(tick.Rejected):
                    tick.assert_no_secrets(cfg, [("a.py", bad)])

    def test_escape_leaves_plain_text_unchanged(self):
        """Leave plain report text untouched when escaping."""
        self.assertEqual(
            report.escape("claimed issue 2: thaw_days rounds down"),
            "claimed issue 2: thaw_days rounds down",
        )
        self.assertEqual(report.escape("a | b"), "a | b")
        self.assertEqual(report.escape("x_y*z 13 lb"), "x_y*z 13 lb")

    def test_chat_text_is_escaped(self):
        """Escape angle brackets, ampersands, and mention triggers in chat text."""
        self.assertEqual(
            report.escape("<@here> & <!channel>"),
            "&lt;@\u200bhere&gt; &amp; &lt;!channel&gt;",
        )


if __name__ == "__main__":
    unittest.main()
