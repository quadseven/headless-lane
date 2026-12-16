"""Unit tests for lane.heartbeat periodic reporting and lane.tick re-export."""

import tempfile
import time
import unittest
import unittest.mock

from lane import config, heartbeat, report, status, tick


class PeriodicHeartbeat(unittest.TestCase):
    """Verify periodic heartbeat reporting, status refresh, and clean shutdown."""

    def test_emits_periodic_heartbeats_refreshes_timestamp_and_stops_cleanly(self):
        """Emit periodic heartbeats, refresh status timestamp, and stop cleanly."""
        with tempfile.TemporaryDirectory() as d:
            cfg = config.load(
                {
                    "LANE_REPO": "o/r",
                    "LANE_APP_ID": "1",
                    "LANE_INSTALLATION_ID": "2",
                    "LANE_WORKDIR": d,
                    "LANE_HEARTBEAT_SECONDS": "0.02",
                }
            )
            status.start_tick(d, stage="agent")
            status.update_active(d, issue_number=5, stage="agent")
            sent = []
            touches = []
            orig_touch = status.touch_heartbeat

            def spy_touch(workdir):
                """Record monotonic touch time before calling touch_heartbeat."""
                touches.append(time.monotonic())
                return orig_touch(workdir)

            with (
                unittest.mock.patch.object(
                    report,
                    "send",
                    side_effect=lambda *a, **kw: sent.append(a) or True,
                ),
                unittest.mock.patch.object(
                    status, "touch_heartbeat", side_effect=spy_touch
                ),
            ):
                with tick.heartbeat(cfg, 5) as thread:
                    self.assertIsNotNone(thread)
                    self.assertTrue(thread.daemon)
                    time.sleep(0.08)
                self.assertFalse(thread.is_alive())

            self.assertGreaterEqual(len(sent), 2)
            self.assertTrue(all(call[1] == "heartbeat" for call in sent))
            self.assertGreaterEqual(len(touches), 2)

            # Also stops cleanly if the body raises an exception
            with unittest.mock.patch.object(report, "send", return_value=True):
                captured = {}
                with (
                    self.assertRaises(RuntimeError),
                    tick.heartbeat(cfg, 5, interval=0.02) as thread,
                ):
                    captured["t"] = thread
                    time.sleep(0.03)
                    raise RuntimeError("boom")
                self.assertFalse(captured["t"].is_alive())

    def test_disabled_when_period_non_positive(self):
        """Yield None without spawning a thread when heartbeat interval is <= 0."""
        with tempfile.TemporaryDirectory() as d:
            cfg = config.load(
                {
                    "LANE_REPO": "o/r",
                    "LANE_APP_ID": "1",
                    "LANE_INSTALLATION_ID": "2",
                    "LANE_WORKDIR": d,
                    "LANE_HEARTBEAT_SECONDS": "0",
                }
            )
            with (
                unittest.mock.patch.object(report, "send") as send,
                heartbeat.heartbeat(cfg, 5) as thread,
            ):
                self.assertIsNone(thread)
            send.assert_not_called()

    def test_suppresses_status_touch_oserror_and_reexports_from_tick(self):
        """Suppress OSError from touch_heartbeat while still sending heartbeat."""
        self.assertIs(tick.heartbeat, heartbeat.heartbeat)
        with tempfile.TemporaryDirectory() as d:
            cfg = config.load(
                {
                    "LANE_REPO": "o/r",
                    "LANE_APP_ID": "1",
                    "LANE_INSTALLATION_ID": "2",
                    "LANE_WORKDIR": d,
                    "LANE_HEARTBEAT_SECONDS": "0.02",
                }
            )
            sent = []
            with (
                unittest.mock.patch.object(
                    status, "touch_heartbeat", side_effect=OSError("disk full")
                ),
                unittest.mock.patch.object(
                    report,
                    "send",
                    side_effect=lambda *a, **kw: sent.append(a) or True,
                ),
            ):
                with heartbeat.heartbeat(cfg, 7) as thread:
                    self.assertIsNotNone(thread)
                    time.sleep(0.06)
                self.assertFalse(thread.is_alive())
            self.assertGreaterEqual(len(sent), 1)
            self.assertTrue(all(call[1] == "heartbeat" for call in sent))


class EmitHeartbeatTests(unittest.TestCase):
    """Verify single-tick _emit_heartbeat status refresh and reporting behavior."""

    def _make_cfg(self):
        """Build a minimal Config for direct _emit_heartbeat unit tests."""
        return config.load(
            {
                "LANE_REPO": "o/r",
                "LANE_APP_ID": "1",
                "LANE_INSTALLATION_ID": "2",
                "LANE_WORKDIR": "/srv/work",
                "LANE_REPORT_URL": "https://example.com/report",
            }
        )

    def test_emit_heartbeat_refreshes_status_and_sends_report(self):
        """Touch status heartbeat and send heartbeat report with exact arguments."""
        cfg = self._make_cfg()
        with (
            unittest.mock.patch.object(status, "touch_heartbeat") as touch,
            unittest.mock.patch.object(report, "send") as send,
        ):
            heartbeat._emit_heartbeat(cfg, 42, 120)
        touch.assert_called_once_with(cfg.workdir)
        send.assert_called_once_with(
            cfg.report_url,
            "heartbeat",
            "#42: agent still working (120s elapsed)",
            cfg.repo,
        )

    def test_emit_heartbeat_suppresses_oserror_and_still_sends_report(self):
        """Suppress OSError from touch_heartbeat and still send heartbeat report."""
        cfg = self._make_cfg()
        with (
            unittest.mock.patch.object(
                status, "touch_heartbeat", side_effect=OSError("disk full")
            ) as touch,
            unittest.mock.patch.object(report, "send") as send,
        ):
            heartbeat._emit_heartbeat(cfg, 7, 15)
        touch.assert_called_once_with(cfg.workdir)
        send.assert_called_once_with(
            cfg.report_url,
            "heartbeat",
            "#7: agent still working (15s elapsed)",
            cfg.repo,
        )

    def test_emit_heartbeat_propagates_non_oserror_without_sending_report(self):
        """Propagate non-OSError from touch_heartbeat without calling report.send."""
        cfg = self._make_cfg()
        with (
            unittest.mock.patch.object(
                status, "touch_heartbeat", side_effect=RuntimeError("boom")
            ) as touch,
            unittest.mock.patch.object(report, "send") as send,
            self.assertRaisesRegex(RuntimeError, "boom"),
        ):
            heartbeat._emit_heartbeat(cfg, 9, 30)
        touch.assert_called_once_with(cfg.workdir)
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
