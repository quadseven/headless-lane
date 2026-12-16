"""Unit tests for lane.github queue filtering, HTTP client, pooling, and App JWT."""

import asyncio
import base64
import gzip
import http.client
import io
import json
import os
import pathlib
import shutil
import ssl
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from lane import http_pool, reasons
from lane.github import (
    GitHub,
    GitHubAPIError,
    GitHubRequestError,
    app_jwt,
    pick_unclaimed,
)


def _run_openssl(
    *args: str, check: bool = True, stdin_data: bytes | None = None
) -> tuple[int, bytes, bytes]:
    """Run the resolved openssl binary without a shell and return (rc, stdout, err)."""
    exe = shutil.which("openssl")
    if exe is None:
        raise RuntimeError("openssl binary not found on PATH")

    async def _exec() -> tuple[int, bytes, bytes]:
        proc = await asyncio.create_subprocess_exec(
            exe,
            *args,
            stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate(stdin_data)
        return proc.returncode or 0, out, err

    rc, out, err = asyncio.run(_exec())
    if check and rc != 0:
        msg = (out + err).decode("utf-8", "replace")
        raise RuntimeError(f"openssl failed ({rc}): {msg}")
    return rc, out, err


class Queue(unittest.TestCase):
    """Tests for unclaimed issue filtering in lane.github."""

    def test_skips_claimed_issues_and_pull_requests(self):
        """Filter out claimed issues and pull requests from the queue."""
        issues = [
            {
                "number": 1,
                "labels": [{"name": "lane:sprite"}, {"name": "lane:claimed"}],
            },
            {"number": 2, "labels": [{"name": "lane:sprite"}], "pull_request": {}},
            {"number": 3, "labels": [{"name": "lane:sprite"}]},
        ]
        unclaimed = [i["number"] for i in pick_unclaimed(issues, "lane:claimed")]
        self.assertEqual(unclaimed, [3])


class GitHubCalls(unittest.TestCase):
    """Tests for GitHub.call URL validation and request routing."""

    def test_rejects_off_origin_urls_before_opening_a_request(self):
        """Reject off-origin or protocol-relative URLs before calling the opener."""
        opener = unittest.mock.Mock(side_effect=lambda *args, **kwargs: io.BytesIO())
        gh = GitHub("https://api.example", "o/r", "test-token", opener=opener)
        for url in ("https://other.example/repos/o/r", "//other.example/repos/o/r"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                gh.call("GET", url)
        opener.assert_not_called()

    def test_sends_api_paths_to_the_configured_base(self):
        """Join relative API paths against the configured base URL with auth header."""
        for base in ("https://api.example", "https://enterprise.example/api/v3"):
            with self.subTest(base=base):
                opener = unittest.mock.Mock(return_value=io.BytesIO(b'{"ok": true}'))
                gh = GitHub(base + "/", "o/r", "test-token", opener=opener)
                self.assertEqual(gh.call("GET", "/repos/o/r?per_page=10"), {"ok": True})
                opener.assert_called_once()
                request = opener.call_args.args[0]
                self.assertEqual(request.full_url, base + "/repos/o/r?per_page=10")
                self.assertEqual(
                    request.get_header("Authorization"), "Bearer test-token"
                )

    def test_rejects_embedded_url_userinfo(self):
        """Reject configured API base URLs containing embedded userinfo credentials."""
        opener = unittest.mock.Mock(side_effect=lambda *args, **kwargs: io.BytesIO())
        for api in (
            "https://user@api.example",
            "https://user:pass@api.example",
            "https://@api.example",
        ):
            with self.subTest(api=api):
                gh = GitHub(api, "o/r", "test-token", opener=opener)
                with self.assertRaises(GitHubRequestError) as ctx:
                    gh.call("GET", "/repos/o/r")
                self.assertEqual(ctx.exception.code, "insecure_github_url")
        opener.assert_not_called()


class _FakeResponse:
    """Minimal HTTPResponse test double for pooled HTTPS client tests."""

    def __init__(
        self, status_code=200, body=b'{"ok": true}', headers=None, will_close=False
    ):
        """Initialize the fake response status, payload, headers, and close flag."""
        self.status = status_code
        self._body = body
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.will_close = will_close
        self.read_called = False

    def getheader(self, name, default=None):
        """Return a case-insensitive header value or default."""
        return self._headers.get(name.lower(), default)

    def read(self):
        """Mark the body as read and return the configured payload bytes."""
        self.read_called = True
        return self._body


class _FakeHTTPSConnection:
    """Minimal HTTPSConnection test double recording requests and lifecycle."""

    def __init__(self, host, port, timeout=None, context=None, handler=None):
        """Initialize connection attributes and request handler callback."""
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self._handler = handler
        self.sock = None
        self.closed = False
        self.requests = []
        self._next_resp = None

    def request(self, method, target, body=None, headers=None):
        """Record an outgoing request and invoke the configured handler."""
        self.sock = object()
        self.requests.append((method, target, body, dict(headers or {})))
        result = self._handler(self, method, target, body, headers)
        if isinstance(result, BaseException):
            raise result
        self._next_resp = result

    def getresponse(self):
        """Return the queued fake response or raise a queued exception."""
        if isinstance(self._next_resp, BaseException):
            raise self._next_resp
        return self._next_resp

    def close(self):
        """Mark the connection closed and clear its socket handle."""
        self.closed = True
        self.sock = None


class GitHubPooling(unittest.TestCase):
    """Tests for thread-local HTTPS pooling, proxy fallback, and TLS reuse."""

    def setUp(self):
        """Clear the current thread's HTTPS connection pool before each test."""
        http_pool._close_thread_pool()

    def tearDown(self):
        """Clear the current thread's HTTPS connection pool after each test."""
        http_pool._close_thread_pool()

    def test_reuses_connection_across_sequential_calls_and_isolates_threads(self):
        """Reuse one pooled HTTPS connection per thread and isolate worker threads."""
        created = []
        lock = threading.Lock()

        def factory(host, port, timeout=None, context=None):
            conn = _FakeHTTPSConnection(
                host,
                port,
                timeout=timeout,
                context=context,
                handler=lambda c, m, t, b, h: _FakeResponse(
                    200, json.dumps({"path": t}).encode()
                ),
            )
            with lock:
                created.append((threading.get_ident(), conn))
            return conn

        gh = GitHub("https://api.example", "o/r", "test-token")
        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies", return_value={}
            ),
            unittest.mock.patch(
                "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
            ),
        ):
            self.assertEqual(gh.call("GET", "/one"), {"path": "/one"})
            self.assertEqual(gh.call("GET", "/two?a=1"), {"path": "/two?a=1"})

            self.assertEqual(len(created), 1)
            main_conn = created[0][1]
            self.assertEqual(main_conn.timeout, 30)
            self.assertIs(main_conn.context, http_pool._SSL_CONTEXT)
            self.assertEqual(len(main_conn.requests), 2)
            req_headers = main_conn.requests[0][3]
            self.assertEqual(req_headers["Connection"], "keep-alive")
            self.assertEqual(req_headers["Accept-Encoding"], "gzip")
            self.assertEqual(req_headers["Authorization"], "Bearer test-token")

            # A second thread gets its own isolated connection and reuses it.
            worker_results = []

            def worker():
                try:
                    worker_results.append(gh.call("GET", "/worker-1"))
                    worker_results.append(gh.call("GET", "/worker-2"))
                finally:
                    http_pool._close_thread_pool()

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=5)
            self.assertEqual(
                worker_results, [{"path": "/worker-1"}, {"path": "/worker-2"}]
            )
            self.assertEqual(len(created), 2)
            self.assertNotEqual(created[0][0], created[1][0])
            self.assertIsNot(created[0][1], created[1][1])
            self.assertEqual(len(created[1][1].requests), 2)

    def test_preserves_custom_opener_injection(self):
        """Bypass the pooled HTTPS transport when a custom opener is injected."""
        opener = unittest.mock.Mock(return_value=io.BytesIO(b'{"custom": true}'))
        gh = GitHub("https://api.example", "o/r", "test-token", opener=opener)
        with unittest.mock.patch(
            "lane.http_pool.http.client.HTTPSConnection"
        ) as conn_cls:
            self.assertEqual(gh.call("GET", "/repos/o/r"), {"custom": True})
        opener.assert_called_once()
        conn_cls.assert_not_called()

    def test_stale_reused_socket_reconnects_once_on_get_but_never_retries_post(self):
        """Reconnect once on a stale pooled GET socket, but never retry POST."""
        created = []

        def factory(host, port, timeout=None, context=None):
            idx = len(created)

            def handler(conn, method, target, body, headers):
                if idx == 0 and len(conn.requests) == 2:
                    return http.client.RemoteDisconnected("peer closed idle socket")
                if idx == 1 and len(conn.requests) == 2:
                    return ConnectionResetError("connection reset on write")
                payload = json.dumps({"conn": idx, "req": len(conn.requests)}).encode()
                return _FakeResponse(200, payload)

            conn = _FakeHTTPSConnection(
                host, port, timeout=timeout, context=context, handler=handler
            )
            created.append(conn)
            return conn

        gh = GitHub("https://api.example", "o/r", "test-token")
        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies", return_value={}
            ),
            unittest.mock.patch(
                "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
            ),
        ):
            # 1st call populates pool with conn 0.
            self.assertEqual(gh.call("GET", "/first"), {"conn": 0, "req": 1})
            # 2nd GET hits stale socket on conn 0 -> evicts and reconnects on conn 1.
            self.assertEqual(gh.call("GET", "/second"), {"conn": 1, "req": 1})
            self.assertTrue(created[0].closed)
            self.assertEqual(len(created), 2)
            # 3rd call is POST on reused conn 1 -> fails and MUST NOT retry.
            with self.assertRaises(ConnectionResetError):
                gh.call("POST", "/issues", body={"title": "x"})
            self.assertTrue(created[1].closed)
            self.assertEqual(len(created), 2)

    def test_evicts_on_idle_ttl_and_connection_close(self):
        """Evict pooled connections after the idle TTL or a Connection: close header."""
        created = []
        now = [100.0]

        def factory(host, port, timeout=None, context=None):
            idx = len(created)

            def handler(conn, method, target, body, headers):
                if target == "/close-me":
                    return _FakeResponse(
                        200, b'{"closed": true}', headers={"Connection": "close"}
                    )
                return _FakeResponse(200, json.dumps({"conn": idx}).encode())

            conn = _FakeHTTPSConnection(
                host, port, timeout=timeout, context=context, handler=handler
            )
            created.append(conn)
            return conn

        gh = GitHub("https://api.example", "o/r", "test-token")
        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies", return_value={}
            ),
            unittest.mock.patch(
                "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
            ),
            unittest.mock.patch(
                "lane.http_pool.time.monotonic", side_effect=lambda: now[0]
            ),
        ):
            self.assertEqual(gh.call("GET", "/a"), {"conn": 0})
            now[0] += 44.0
            self.assertEqual(gh.call("GET", "/b"), {"conn": 0})
            # Exceed 45s idle TTL -> evict conn 0 and open conn 1.
            now[0] += 46.0
            self.assertEqual(gh.call("GET", "/c"), {"conn": 1})
            self.assertTrue(created[0].closed)
            # Connection: close response header -> evict conn 1, next call opens conn 2.
            self.assertEqual(gh.call("GET", "/close-me"), {"closed": True})
            self.assertTrue(created[1].closed)
            self.assertEqual(gh.call("GET", "/d"), {"conn": 2})

    def test_does_not_follow_302_redirects_and_unpacks_gzip(self):
        """Drain 302 redirects without following them and decompress gzip bodies."""
        created = []
        redirect_responses = []

        def factory(host, port, timeout=None, context=None):
            def handler(conn, method, target, body, headers):
                if target == "/redirect":
                    resp = _FakeResponse(
                        302,
                        b"redirect body",
                        headers={"Location": "https://other.example/leak"},
                    )
                    redirect_responses.append(resp)
                    return resp
                payload = gzip.compress(b'{"compressed": true}')
                return _FakeResponse(
                    200, payload, headers={"Content-Encoding": "gzip"}
                )

            conn = _FakeHTTPSConnection(
                host, port, timeout=timeout, context=context, handler=handler
            )
            created.append(conn)
            return conn

        gh = GitHub("https://api.example", "o/r", "test-token")
        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies", return_value={}
            ),
            unittest.mock.patch(
                "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
            ),
        ):
            self.assertIsNone(gh.call("GET", "/redirect"))
            self.assertEqual(gh.call("GET", "/gzipped"), {"compressed": True})
        self.assertEqual(len(redirect_responses), 1)
        self.assertTrue(redirect_responses[0].read_called)
        self.assertEqual(len(created), 1)
        self.assertEqual(
            [r[1] for r in created[0].requests], ["/redirect", "/gzipped"]
        )

    def test_evicts_connection_on_corrupt_gzip_body(self):
        """Evict the pooled connection when gzip decompression raises BadGzipFile."""
        created = []

        def factory(host, port, timeout=None, context=None):
            idx = len(created)

            def handler(conn, method, target, body, headers):
                if target == "/bad-gzip":
                    return _FakeResponse(
                        200, b"not-valid-gzip", headers={"Content-Encoding": "gzip"}
                    )
                return _FakeResponse(200, json.dumps({"conn": idx}).encode())

            conn = _FakeHTTPSConnection(
                host, port, timeout=timeout, context=context, handler=handler
            )
            created.append(conn)
            return conn

        gh = GitHub("https://api.example", "o/r", "test-token")
        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies", return_value={}
            ),
            unittest.mock.patch(
                "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
            ),
        ):
            self.assertEqual(gh.call("GET", "/ok"), {"conn": 0})
            with self.assertRaises(gzip.BadGzipFile):
                gh.call("GET", "/bad-gzip")
            self.assertTrue(created[0].closed)
            self.assertEqual(gh.call("GET", "/after"), {"conn": 1})
        self.assertEqual(len(created), 2)

    def test_proxy_fallback_and_bypass(self):
        """Fall back to urllib for HTTPS proxies unless proxy_bypass returns True."""
        gh = GitHub("https://api.example", "o/r", "test-token")
        proxy_map = {"https": "http://proxy.example:8080"}
        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies", return_value=proxy_map
            ),
            unittest.mock.patch(
                "lane.http_pool.urllib.request.proxy_bypass", return_value=False
            ),
            unittest.mock.patch(
                "lane.github.urllib.request.urlopen",
                return_value=io.BytesIO(b'{"via": "proxy"}'),
            ) as mock_urlopen,
            unittest.mock.patch(
                "lane.http_pool.http.client.HTTPSConnection"
            ) as conn_cls,
        ):
            self.assertEqual(gh.call("GET", "/repos/o/r"), {"via": "proxy"})
            mock_urlopen.assert_called_once()
            self.assertEqual(mock_urlopen.call_args.kwargs.get("timeout"), 30)
            conn_cls.assert_not_called()

        # When proxy_bypass returns True, use the direct pooled connection.
        created = []

        def factory(host, port, timeout=None, context=None):
            conn = _FakeHTTPSConnection(
                host,
                port,
                timeout=timeout,
                context=context,
                handler=lambda c, m, t, b, h: _FakeResponse(200, b'{"via": "pool"}'),
            )
            created.append(conn)
            return conn

        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies", return_value=proxy_map
            ),
            unittest.mock.patch(
                "lane.http_pool.urllib.request.proxy_bypass", return_value=True
            ),
            unittest.mock.patch("lane.github.urllib.request.urlopen") as mock_urlopen,
            unittest.mock.patch(
                "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
            ),
        ):
            self.assertEqual(gh.call("GET", "/repos/o/r"), {"via": "pool"})
            mock_urlopen.assert_not_called()
            self.assertEqual(len(created), 1)

    def test_pooled_http_error_matches_opener_error_format_and_reason_code(self):
        """Format pooled HTTP errors identically to opener HTTPError classifications."""
        err_body = b"x" * 400

        def factory(host, port, timeout=None, context=None):
            return _FakeHTTPSConnection(
                host,
                port,
                timeout=timeout,
                context=context,
                handler=lambda c, m, t, b, h: _FakeResponse(422, err_body),
            )

        gh_pooled = GitHub("https://api.example", "o/r", "t")
        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies", return_value={}
            ),
            unittest.mock.patch(
                "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
            ),
            self.assertRaises(GitHubAPIError) as pooled_ctx,
        ):
            gh_pooled.call("POST", "/repos/o/r/pulls", body={})

        http_err = urllib.error.HTTPError(
            "https://api.example/repos/o/r/pulls",
            422,
            "Unprocessable",
            {},
            io.BytesIO(err_body),
        )
        opener = unittest.mock.Mock(side_effect=http_err)
        gh_opener = GitHub("https://api.example", "o/r", "t", opener=opener)
        with self.assertRaises(GitHubAPIError) as opener_ctx:
            gh_opener.call("POST", "/repos/o/r/pulls", body={})

        self.assertEqual(str(pooled_ctx.exception), str(opener_ctx.exception))
        self.assertEqual(
            reasons.classify_error(pooled_ctx.exception)[0], "github_api_error"
        )
        self.assertIsInstance(pooled_ctx.exception, RuntimeError)

    def test_loopback_https_reuses_single_tls_socket(self):
        """Reuse a single TLS socket across 20 gzip GETs and a 302 redirect."""
        with tempfile.TemporaryDirectory() as d:
            cert = os.path.join(d, "cert.pem")
            key = os.path.join(d, "key.pem")
            _run_openssl(
                "req",
                "-x509",
                "-newkey",
                "rsa:3072",
                "-nodes",
                "-keyout",
                key,
                "-out",
                cert,
                "-days",
                "1",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
            )
            accepted_sockets = 0
            sock_lock = threading.Lock()

            class _Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                disable_nagle_algorithm = True

                def log_message(self, format, *args):
                    return

                def do_GET(self):
                    if self.path == "/redir":
                        body = b"redirect body"
                        self.send_response(302)
                        self.send_header("Location", "https://127.0.0.1:1/never")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    payload = gzip.compress(json.dumps({"path": self.path}).encode())
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            class _CountingTLSServer(ThreadingHTTPServer):
                def get_request(self):
                    nonlocal accepted_sockets
                    conn, addr = super().get_request()
                    with sock_lock:
                        accepted_sockets += 1
                    return conn, addr

            server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            server_ctx.load_cert_chain(certfile=cert, keyfile=key)
            client_ctx = ssl.create_default_context(cafile=cert)

            srv = _CountingTLSServer(("127.0.0.1", 0), _Handler)
            srv.socket = server_ctx.wrap_socket(srv.socket, server_side=True)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                port = srv.server_address[1]
                gh = GitHub(f"https://127.0.0.1:{port}", "o/r", "t")
                with (
                    unittest.mock.patch(
                        "lane.http_pool.urllib.request.getproxies", return_value={}
                    ),
                    unittest.mock.patch.object(http_pool, "_SSL_CONTEXT", client_ctx),
                ):
                    for idx in range(20):
                        self.assertEqual(
                            gh.call("GET", f"/ping/{idx}"), {"path": f"/ping/{idx}"}
                        )
                    self.assertIsNone(gh.call("GET", "/redir"))
                    self.assertEqual(
                        gh.call("GET", "/ping/after-redir"),
                        {"path": "/ping/after-redir"},
                    )
                self.assertEqual(accepted_sockets, 1)
            finally:
                http_pool._close_thread_pool()
                srv.shutdown()
                srv.server_close()
                t.join(timeout=5)


class AppToken(unittest.TestCase):
    """Tests for RS256 GitHub App JWT generation."""

    def test_jwt_is_signed_with_the_app_key(self):
        """Sign an RS256 App JWT with the configured RSA private key."""
        with tempfile.TemporaryDirectory() as d:
            key = os.path.join(d, "k.pem")
            # 3072, not 2048: RSA below 3072 bits is weak by the post-quantum
            # bar, throwaway fixtures included.
            _run_openssl("genrsa", "-out", key, "3072")
            token = app_jwt("123", key, now=1_000_000)
            head, claims, sig = token.split(".")

            def pad(segment: str) -> str:
                return segment + "=" * (-len(segment) % 4)

            self.assertEqual(
                json.loads(base64.urlsafe_b64decode(pad(head)))["alg"], "RS256"
            )
            body = json.loads(base64.urlsafe_b64decode(pad(claims)))
            self.assertEqual(
                (body["iss"], body["iat"], body["exp"]), ("123", 999_940, 1_000_540)
            )
            pub = os.path.join(d, "p.pem")
            _run_openssl("rsa", "-in", key, "-pubout", "-out", pub)
            sig_file = os.path.join(d, "s")
            pathlib.Path(sig_file).write_bytes(base64.urlsafe_b64decode(pad(sig)))
            rc, out, err = _run_openssl(
                "dgst",
                "-sha256",
                "-verify",
                pub,
                "-signature",
                sig_file,
                check=False,
                stdin_data=f"{head}.{claims}".encode(),
            )
            self.assertEqual(rc, 0, out + err)


class GitHubTrustCheck(unittest.TestCase):
    """Tests for GitHub.visible initialization, check_trust, and compatibility."""

    def _issue_view(
        self,
        *,
        title="Rendered title",
        body="Plain body",
        body_text="Rendered body",
        edited_at=None,
        actor="maintainer",
    ):
        """Build a GraphQL issue trust view payload."""
        return {
            "lastEditedAt": edited_at,
            "title": title,
            "body": body,
            "bodyText": body_text,
            "timelineItems": {
                "nodes": [
                    {
                        "createdAt": "2026-11-29T10:00:00Z",
                        "label": {"name": "lane:sprite"},
                        "actor": {"login": actor},
                    }
                ]
            },
        }

    def _client(self, issue_view, permission="write"):
        """Build a GitHub client stubbing GraphQL and collaborator permission."""
        gh = GitHub("https://api.example", "o/r")

        def call(method, path, body=None, auth=""):
            if path == "/graphql":
                return {"data": {"repository": {"issue": issue_view}}}
            return {"permission": permission}

        gh.call = call
        return gh

    def test_init_sets_visible_to_none(self):
        """GitHub.__init__ initializes self.visible to None."""
        gh = GitHub("https://api.example", "o/r")
        self.assertIsNone(gh.visible)

    def test_check_trust_returns_visible_dict_without_mutating_attribute(self):
        """check_trust returns (None, visible) without mutating gh.visible."""
        gh = self._client(self._issue_view())
        reason, rendered = gh.check_trust(7, "lane:sprite")
        self.assertIsNone(reason)
        self.assertEqual(
            rendered, {"title": "Rendered title", "body": "Rendered body"}
        )
        self.assertIsNone(gh.visible)

    def test_check_trust_returns_reason_and_none_on_rejected_issue(self):
        """check_trust returns (reason, None) when an issue fails verification."""
        edited = self._issue_view(edited_at="2026-11-29T11:00:00Z")
        gh = self._client(edited)
        reason, rendered = gh.check_trust(8, "lane:sprite")
        self.assertEqual(reason, "edited after it was labelled")
        self.assertIsNone(rendered)
        self.assertIsNone(gh.visible)

    def test_untrusted_reason_remains_backward_compatible(self):
        """untrusted_reason sets gh.visible on success and keeps it None on failure."""
        gh_ok = self._client(
            self._issue_view(title="Compat title", body_text="Compat body")
        )
        self.assertIsNone(gh_ok.untrusted_reason(9, "lane:sprite"))
        self.assertEqual(
            gh_ok.visible, {"title": "Compat title", "body": "Compat body"}
        )

        gh_bad = self._client(self._issue_view(), permission="read")
        reason = gh_bad.untrusted_reason(10, "lane:sprite")
        self.assertEqual(reason, "labelled by maintainer, who has no write access")
        self.assertIsNone(gh_bad.visible)


if __name__ == "__main__":
    unittest.main()
