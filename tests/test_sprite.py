"""Unit tests for lane.sprite keep-alive Tasks API helper and tick re-exports."""

import io
import json
import subprocess
import threading
import unittest
from unittest import mock

from lane import sprite, tick


class SpriteHoldTests(unittest.TestCase):
    """Verify sprite.hold lifecycle, heartbeat, error handling, and re-exports."""

    def test_noop_when_socket_missing(self):
        """hold yields immediately without calling subprocess.run if SOCK is absent."""
        with (
            mock.patch.object(
                sprite.os.path, "exists", return_value=False
            ) as exists_mock,
            mock.patch.object(sprite.subprocess, "run") as run_mock,
        ):
            ran_body = False
            with sprite.hold("no-sock"):
                ran_body = True
        self.assertTrue(ran_body)
        exists_mock.assert_called_once_with(sprite.SOCK)
        run_mock.assert_not_called()

    def test_post_on_entry_and_delete_on_normal_exit(self):
        """hold sends POST /v1/tasks on entry and DELETE /v1/tasks/<name> on exit."""
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))

        with (
            mock.patch.object(sprite.os.path, "exists", return_value=True),
            mock.patch.object(sprite.subprocess, "run", side_effect=fake_run),
            sprite.hold("worker-1"),
        ):
            self.assertEqual(len(calls), 1)

        self.assertEqual(len(calls), 2)
        post_cmd, post_kwargs = calls[0]
        delete_cmd, delete_kwargs = calls[1]
        expected_kwargs = {"check": False, "capture_output": True, "timeout": 30}

        self.assertEqual(
            post_cmd[:7],
            [
                "curl",
                "-s",
                "--unix-socket",
                sprite.SOCK,
                "-X",
                "POST",
                "http://sprite/v1/tasks",
            ],
        )
        self.assertEqual(post_cmd[7:10], ["-H", "Content-Type: application/json", "-d"])
        self.assertEqual(json.loads(post_cmd[10]), {"name": "worker-1", "expire": "5m"})
        self.assertEqual(post_kwargs, expected_kwargs)

        self.assertEqual(
            delete_cmd,
            [
                "curl",
                "-s",
                "--unix-socket",
                sprite.SOCK,
                "-X",
                "DELETE",
                "http://sprite/v1/tasks/worker-1",
            ],
        )
        self.assertEqual(delete_kwargs, expected_kwargs)

    def test_delete_runs_when_body_raises(self):
        """hold still sends DELETE /v1/tasks/<name> when the with-block raises."""
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)

        with (
            mock.patch.object(sprite.os.path, "exists", return_value=True),
            mock.patch.object(sprite.subprocess, "run", side_effect=fake_run),
            self.assertRaisesRegex(RuntimeError, "boom"),
            sprite.hold(),
        ):
            raise RuntimeError("boom")

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][5:7], ["POST", "http://sprite/v1/tasks"])
        self.assertEqual(
            json.loads(calls[0][10]),
            {"name": "headless-lane", "expire": "5m"},
        )
        self.assertEqual(
            calls[1][5:7],
            ["DELETE", "http://sprite/v1/tasks/headless-lane"],
        )

    def test_heartbeat_sends_periodic_put_when_wait_fires(self):
        """hold spawns a daemon thread that PUTs /v1/tasks/<name> every 60s."""
        calls = []
        real_event = threading.Event
        put_seen = real_event()
        wait_timeouts = []

        class _SingleBeatEvent(real_event):
            def __init__(self):
                super().__init__()
                self._beats = 0

            def wait(self, timeout=None):
                if timeout is not None:
                    wait_timeouts.append(timeout)
                    self._beats += 1
                    if self._beats == 1:
                        return False
                return super().wait(timeout)

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if len(cmd) > 5 and cmd[5] == "PUT":
                put_seen.set()

        with (
            mock.patch.object(sprite.os.path, "exists", return_value=True),
            mock.patch.object(sprite.subprocess, "run", side_effect=fake_run),
            mock.patch.object(sprite.threading, "Event", _SingleBeatEvent),
            sprite.hold("beat-task"),
        ):
            self.assertTrue(put_seen.wait(timeout=2), "expected periodic PUT heartbeat")

        methods_and_urls = [(cmd[5], cmd[6]) for cmd in calls]
        self.assertEqual(
            methods_and_urls,
            [
                ("POST", "http://sprite/v1/tasks"),
                ("PUT", "http://sprite/v1/tasks/beat-task"),
                ("DELETE", "http://sprite/v1/tasks/beat-task"),
            ],
        )
        self.assertEqual(json.loads(calls[1][10]), {"expire": "5m"})
        self.assertEqual(wait_timeouts[0], 60)

    def test_logs_and_swallows_oserror_and_timeout(self):
        """hold logs OSError and TimeoutExpired to stderr without failing the caller."""
        errors = [
            OSError("curl not found"),
            subprocess.TimeoutExpired(["curl"], 30),
        ]
        stderr = io.StringIO()
        with (
            mock.patch.object(sprite.os.path, "exists", return_value=True),
            mock.patch.object(sprite.subprocess, "run", side_effect=errors),
            mock.patch.object(sprite.sys, "stderr", stderr),
        ):
            completed = False
            with sprite.hold("flaky"):
                completed = True

        self.assertTrue(completed)
        output = stderr.getvalue()
        self.assertIn("sprite task POST /v1/tasks: OSError('curl not found')", output)
        self.assertIn(
            "sprite task DELETE /v1/tasks/flaky: TimeoutExpired(['curl'], 30)",
            output,
        )


class BackwardsCompatReexportsTests(unittest.TestCase):
    """Verify lane.tick keeps backwards-compatible SOCK and hold re-exports."""

    def test_tick_reexports_sock_and_hold(self):
        self.assertIs(tick.SOCK, sprite.SOCK)
        self.assertIs(tick.hold, sprite.hold)
        self.assertEqual(tick.SOCK, "/.sprite/api.sock")

    def test_tick_patching_os_and_subprocess_still_works(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)

        with (
            mock.patch.object(tick.os.path, "exists", return_value=True),
            mock.patch.object(tick.subprocess, "run", side_effect=fake_run),
            tick.hold("compat"),
        ):
            pass
        self.assertEqual(
            [(cmd[5], cmd[6]) for cmd in calls],
            [
                ("POST", "http://sprite/v1/tasks"),
                ("DELETE", "http://sprite/v1/tasks/compat"),
            ],
        )


class SpriteHold(unittest.TestCase):
    """Verify slow Sprite API responses never fail a tick."""

    def test_a_slow_sprite_api_never_fails_the_tick(self):
        """TimeoutExpired from the Sprite API is logged and never fails the tick."""
        # The release call timed out after a finished ticket and the tick
        # reported a crash; the hold is a courtesy, so it is only logged.
        slow = subprocess.TimeoutExpired(["curl"], 30)
        with (
            mock.patch.object(tick.os.path, "exists", return_value=True),
            mock.patch.object(tick.subprocess, "run", side_effect=slow),
            tick.hold("test-hold"),
        ):
            done = True
        self.assertTrue(done)


if __name__ == "__main__":
    unittest.main()
