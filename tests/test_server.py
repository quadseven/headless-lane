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
        """Start an isolated loopback HTTP server with a temporary workdir."""
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)

        self.workdir = os.path.join(self._tmpdir.name, "work")
        self.secret_path = os.path.join(self._tmpdir.name, "tick-secret")
        self.tick_header = "unit-test-header-value"
        pathlib.Path(self.secret_path).write_text(
            self.tick_header + "\n", encoding="utf-8"
        )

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
        """Reject POST /tick with missing, empty, or wrong X-Tick-Secret."""
        with unittest.mock.patch.object(server.tick_mod, "tick") as mock_tick:
            bad_headers = (
                {},
                {"X-Tick-Secret": ""},
                {"X-Tick-Secret": "wrong-token"},
            )
            for headers in bad_headers:
                with self.subTest(headers=headers):
                    code, body = self._request("POST", "/tick", headers=headers)
                    self.assertEqual(code, 401)
                    self.assertEqual(body, {"error": "bad secret"})
            mock_tick.assert_not_called()

    def test_post_tick_dispatches_in_background_and_records_result(self):
        """Dispatch POST /tick in a background thread and record its result."""
        done = threading.Event()

        def fake_tick(cfg):
            self.assertIs(cfg, self.cfg)
            done.set()
            return "idle"

        with unittest.mock.patch.object(server.tick_mod, "tick", side_effect=fake_tick):
            code, body = self._request(
                "POST", "/tick", headers={"X-Tick-Secret": self.tick_header}
            )
            self.assertEqual(code, 202)
            self.assertEqual(body, {"started": True})
            self.assertTrue(done.wait(timeout=5), "background tick did not execute")
            self.assertTrue(_wait_for_idle(timeout=5), "server lock was not released")

        self.assertEqual(server._last["result"], "idle")

    def test_concurrent_post_tick_returns_409_and_reports_busy(self):
        """Return 409 on concurrent POST /tick while reporting busy status."""
        started = threading.Event()
        release = threading.Event()

        def blocking_tick(_cfg):
            started.set()
            release.wait(timeout=5)
            return "pr"

        with unittest.mock.patch.object(
            server.tick_mod, "tick", side_effect=blocking_tick
        ):
            code1, body1 = self._request(
                "POST", "/tick", headers={"X-Tick-Secret": self.tick_header}
            )
            self.assertEqual(code1, 202)
            self.assertEqual(body1, {"started": True})
            self.assertTrue(started.wait(timeout=5), "first tick did not start")

            # While busy, /healthz and /status report busy=True and
            # a second POST /tick gets 409.
            h_code, h_body = self._request("GET", "/healthz")
            self.assertEqual(h_code, 200)
            self.assertEqual(h_body, {"ok": True, "busy": True})

            status.finish_tick(self.workdir, outcome="idle")
            s_code, s_body = self._request(
                "GET", "/status", headers={"X-Tick-Secret": self.tick_header}
            )
            self.assertEqual(s_code, 200)
            self.assertTrue(s_body["busy"])

            code2, body2 = self._request(
                "POST", "/tick", headers={"X-Tick-Secret": self.tick_header}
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
        """Isolate a crashing tick so the server accepts subsequent ticks."""
        stderr = io.StringIO()
        with (
            unittest.mock.patch.object(
                server.tick_mod, "tick", side_effect=RuntimeError("simulated boom")
            ),
            unittest.mock.patch.object(server.sys, "stderr", stderr),
        ):
            self.assertTrue(server.start_tick(self.cfg))
            self.assertTrue(
                _wait_for_idle(timeout=5), "server lock was not released after crash"
            )

        self.assertEqual(server._last["result"], "crashed: RuntimeError")
        self.assertIn("tick crashed: RuntimeError('simulated boom')", stderr.getvalue())

        # Server remains responsive and accepts a subsequent tick.
        done = threading.Event()

        def ok_tick(_cfg):
            done.set()
            return "idle"

        with unittest.mock.patch.object(server.tick_mod, "tick", side_effect=ok_tick):
            code, body = self._request(
                "POST", "/tick", headers={"X-Tick-Secret": self.tick_header}
            )
            self.assertEqual(code, 202)
            self.assertEqual(body, {"started": True})
            self.assertTrue(done.wait(timeout=5))
            self.assertTrue(_wait_for_idle(timeout=5))

        self.assertEqual(server._last["result"], "idle")


class TickSecret(unittest.TestCase):
    """Unit tests for lane.server.secret_ok verification."""

    def test_constant_time_match_and_refusals(self):
        """Verify secret_ok accepts matches and rejects bad or missing files."""
        with tempfile.TemporaryDirectory() as d:
            key_path = os.path.join(d, "tick-secret")
            pathlib.Path(key_path).write_text("s3cret\n", encoding="utf-8")
            self.assertTrue(server.secret_ok("s3cret", key_path))
            self.assertFalse(server.secret_ok("wrong", key_path))
            self.assertFalse(server.secret_ok("", key_path))
            self.assertFalse(server.secret_ok("s3cret", key_path + ".missing"))


class StatusEndpoint(unittest.TestCase):
    """Unit tests for /status authentication and restart persistence."""

    def _serve(self, cfg):
        """Start a daemon loopback HTTP server for the given lane config."""
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cfg))
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, t

    def _get(self, port, path, header_value=None):
        """Send an HTTP GET request to the local server and decode JSON."""
        headers = {"X-Tick-Secret": header_value} if header_value is not None else {}
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def test_status_auth_and_persistence_across_server_restarts(self):
        """Verify /status auth, minimal /healthz, and persisted status on restart."""
        with tempfile.TemporaryDirectory() as d:
            key_path = os.path.join(d, "tick-secret")
            tick_header = "top-secret-token"
            pathlib.Path(key_path).write_text(tick_header + "\n", encoding="utf-8")
            workdir = os.path.join(d, "work")
            cfg = config.load(
                {
                    "LANE_REPO": "o/r",
                    "LANE_APP_ID": "1",
                    "LANE_INSTALLATION_ID": "2",
                    "LANE_WORKDIR": workdir,
                    "LANE_TICK_SECRET_PATH": key_path,
                }
            )
            status.finish_tick(
                workdir,
                outcome="stopped",
                issue_number=42,
                reason_code="invalid_pr_plan",
            )

            # First server instance
            srv1, t1 = self._serve(cfg)
            try:
                port1 = srv1.server_address[1]
                code, body = self._get(port1, "/status")
                self.assertEqual(code, 401)
                self.assertNotIn("last", body)

                code, _ = self._get(port1, "/status", header_value="wrong-secret")
                self.assertEqual(code, 401)

                code, body = self._get(port1, "/status", header_value=tick_header)
                self.assertEqual(code, 200)
                self.assertEqual(body["last"]["outcome"], "stopped")
                self.assertEqual(body["last"]["issue_number"], 42)
                self.assertEqual(body["last"]["reason_code"], "invalid_pr_plan")

                # /healthz is unauthenticated and minimal: only ok and busy
                code, health = self._get(port1, "/healthz")
                self.assertEqual(code, 200)
                self.assertEqual(set(health.keys()), {"ok", "busy"})
                self.assertTrue(health["ok"])
                self.assertFalse(health["busy"])
            finally:
                srv1.shutdown()
                srv1.server_close()
                t1.join(timeout=5)

            # Simulated restart: fresh server reads persisted status from disk
            srv2, t2 = self._serve(cfg)
            try:
                port2 = srv2.server_address[1]
                code, body = self._get(port2, "/status", header_value=tick_header)
                self.assertEqual(code, 200)
                self.assertEqual(body["last"]["outcome"], "stopped")
                self.assertEqual(body["last"]["issue_number"], 42)
                self.assertEqual(body["last"]["reason_code"], "invalid_pr_plan")
            finally:
                srv2.shutdown()
                srv2.server_close()
                t2.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
