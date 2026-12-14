"""Unit tests for lane.server HTTP handlers and background tick dispatch."""

import http.client
import io
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
import unittest.mock
from http.server import ThreadingHTTPServer

from lane import config, server, status


def _wait_for_idle(timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while server._running.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    return not server._running.locked()


class ServerHandlers(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)

        self.workdir = os.path.join(self._tmpdir.name, "work")
        self.secret_path = os.path.join(self._tmpdir.name, "tick-secret")
        self.valid_secret = "unit-test-shared-token"  # noqa: S105
        pathlib.Path(self.secret_path).write_text(self.valid_secret + "\n", encoding="utf-8")

        self.cfg = config.load(
            {
                "LANE_REPO": "owner/repo",
                "LANE_APP_ID": "1",
                "LANE_INSTALLATION_ID": "2",
                "LANE_WORKDIR": self.workdir,
                "LANE_TICK_SECRET_PATH": self.secret_path,
            }
        )

        # Ensure clean module globals before starting the loopback server.
        self._reset_globals()
        self.addCleanup(self._reset_globals)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.cfg))
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)

    def _reset_globals(self):
        _wait_for_idle(timeout=2.0)
        if server._running.locked():
            server._running.release()
        server._last["result"] = None

    def _request(self, method: str, path: str, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    def test_get_healthz_reports_ok_and_idle(self):
        code, body = self._request("GET", "/healthz")
        self.assertEqual(code, 200)
        self.assertEqual(body, {"ok": True, "busy": False})

    def test_unknown_get_and_post_paths_return_404(self):
        for method, path in (
            ("GET", "/"),
            ("GET", "/unknown"),
            ("POST", "/"),
            ("POST", "/healthz"),
            ("POST", "/unknown"),
        ):
            with self.subTest(method=method, path=path):
                code, body = self._request(method, path)
                self.assertEqual(code, 404)
                self.assertEqual(body, {"error": "not found"})

    def test_post_tick_rejects_missing_or_invalid_secret(self):
        with unittest.mock.patch.object(server.tick_mod, "tick") as mock_tick:
            for headers in ({}, {"X-Tick-Secret": ""}, {"X-Tick-Secret": "wrong-token"}):
                with self.subTest(headers=headers):
                    code, body = self._request("POST", "/tick", headers=headers)
                    self.assertEqual(code, 401)
                    self.assertEqual(body, {"error": "bad secret"})
            mock_tick.assert_not_called()

    def test_post_tick_dispatches_in_background_and_records_result(self):
        done = threading.Event()

        def fake_tick(cfg):
            self.assertIs(cfg, self.cfg)
            done.set()
            return "idle"

        with unittest.mock.patch.object(server.tick_mod, "tick", side_effect=fake_tick):
            code, body = self._request("POST", "/tick", headers={"X-Tick-Secret": self.valid_secret})
            self.assertEqual(code, 202)
            self.assertEqual(body, {"started": True})
            self.assertTrue(done.wait(timeout=5), "background tick did not execute")
            self.assertTrue(_wait_for_idle(timeout=5), "server lock was not released")

        self.assertEqual(server._last["result"], "idle")

    def test_concurrent_post_tick_returns_409_and_reports_busy(self):
        started = threading.Event()
        release = threading.Event()

        def blocking_tick(_cfg):
            started.set()
            release.wait(timeout=5)
            return "pr"

        with unittest.mock.patch.object(server.tick_mod, "tick", side_effect=blocking_tick):
            code1, body1 = self._request(
                "POST", "/tick", headers={"X-Tick-Secret": self.valid_secret}
            )
            self.assertEqual(code1, 202)
            self.assertEqual(body1, {"started": True})
            self.assertTrue(started.wait(timeout=5), "first tick did not start")

            # While busy, /healthz and /status reflect busy=True and a second POST /tick gets 409.
            h_code, h_body = self._request("GET", "/healthz")
            self.assertEqual(h_code, 200)
            self.assertEqual(h_body, {"ok": True, "busy": True})

            status.finish_tick(self.workdir, outcome="idle")
            s_code, s_body = self._request(
                "GET", "/status", headers={"X-Tick-Secret": self.valid_secret}
            )
            self.assertEqual(s_code, 200)
            self.assertTrue(s_body["busy"])

            code2, body2 = self._request(
                "POST", "/tick", headers={"X-Tick-Secret": self.valid_secret}
            )
            self.assertEqual(code2, 409)
            self.assertEqual(body2, {"started": False})

            release.set()
            self.assertTrue(_wait_for_idle(timeout=5), "server lock was not released")

        self.assertEqual(server._last["result"], "pr")
        h_code, h_body = self._request("GET", "/healthz")
        self.assertEqual(h_code, 200)
        self.assertEqual(h_body, {"ok": True, "busy": False})

    def test_start_tick_isolates_crashes_and_allows_next_tick(self):
        stderr = io.StringIO()
        with (
            unittest.mock.patch.object(
                server.tick_mod, "tick", side_effect=RuntimeError("simulated boom")
            ),
            unittest.mock.patch.object(server.sys, "stderr", stderr),
        ):
            self.assertTrue(server.start_tick(self.cfg))
            self.assertTrue(_wait_for_idle(timeout=5), "server lock was not released after crash")

        self.assertEqual(server._last["result"], "crashed: RuntimeError")
        self.assertIn("tick crashed: RuntimeError('simulated boom')", stderr.getvalue())

        # Server remains responsive and accepts a subsequent tick.
        done = threading.Event()

        def ok_tick(_cfg):
            done.set()
            return "idle"

        with unittest.mock.patch.object(server.tick_mod, "tick", side_effect=ok_tick):
            code, body = self._request("POST", "/tick", headers={"X-Tick-Secret": self.valid_secret})
            self.assertEqual(code, 202)
            self.assertEqual(body, {"started": True})
            self.assertTrue(done.wait(timeout=5))
            self.assertTrue(_wait_for_idle(timeout=5))

        self.assertEqual(server._last["result"], "idle")


if __name__ == "__main__":
    unittest.main()
