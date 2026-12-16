"""Focused stdlib unit tests for lane/http_pool.py and module boundaries."""

import gzip
import http.client
import io
import ssl
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import zlib

from lane import github, http_pool


class _FakeResponse:
    """Minimal HTTPResponse stub for unit testing pooled HTTPS requests."""

    def __init__(
        self,
        status: int = 200,
        body: bytes = b"ok",
        headers: dict[str, str] | None = None,
        will_close: bool = False,
    ):
        self.status = status
        self._body = body
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.will_close = will_close

    def getheader(self, name: str, default=None):
        return self._headers.get(name.lower(), default)

    def read(self) -> bytes:
        return self._body


class _FakeConnection:
    """Minimal HTTPSConnection stub tracking requests and close state."""

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        context=None,
        handler=None,
        close_error: Exception | None = None,
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self._handler = handler
        self._close_error = close_error
        self.sock = None
        self.closed = False
        self.requests: list[tuple[str, str, bytes | None, dict[str, str]]] = []
        self._next_resp = None

    def request(self, method: str, target: str, body=None, headers=None):
        self.sock = object()
        self.requests.append((method, target, body, dict(headers or {})))
        result = self._handler(self, method, target, body, headers)
        if isinstance(result, BaseException):
            raise result
        self._next_resp = result

    def getresponse(self):
        if isinstance(self._next_resp, BaseException):
            raise self._next_resp
        return self._next_resp

    def close(self):
        self.closed = True
        self.sock = None
        if self._close_error is not None:
            raise self._close_error


class HttpPoolReuseAndEvictionTests(unittest.TestCase):
    """Tests for connection reuse, idle TTL, retry rules, close headers, and gzip."""

    def setUp(self):
        http_pool._close_thread_pool()

    def tearDown(self):
        http_pool._close_thread_pool()

    def test_reuses_connection_and_isolates_threads(self):
        """Sequential requests reuse one connection per (host, port) per thread."""
        created: list[tuple[int, _FakeConnection]] = []
        lock = threading.Lock()

        def factory(host, port, timeout=None, context=None):
            conn = _FakeConnection(
                host,
                port,
                timeout=timeout,
                context=context,
                handler=lambda c, m, t, b, h: _FakeResponse(200, t.encode()),
            )
            with lock:
                created.append((threading.get_ident(), conn))
            return conn

        parsed_a = urllib.parse.urlsplit("https://API.EXAMPLE/one")
        parsed_b = urllib.parse.urlsplit("https://api.example/two?x=1")
        with unittest.mock.patch(
            "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
        ):
            status1, body1 = http_pool._pooled_https_request(
                "GET", parsed_a, {"X-Test": "1"}, None
            )
            status2, body2 = http_pool._pooled_https_request(
                "GET", parsed_b, {"X-Test": "2"}, None
            )

            self.assertEqual((status1, body1), (200, b"/one"))
            self.assertEqual((status2, body2), (200, b"/two?x=1"))
            self.assertEqual(len(created), 1)
            conn = created[0][1]
            self.assertEqual(conn.port, 443)
            self.assertEqual(conn.timeout, http_pool._TIMEOUT)
            self.assertIs(conn.context, http_pool._SSL_CONTEXT)
            self.assertEqual(conn.requests[0][3]["Connection"], "keep-alive")
            self.assertEqual(conn.requests[0][3]["Accept-Encoding"], "gzip")

            worker_out: list[tuple[int, bytes]] = []

            def worker():
                try:
                    worker_out.append(
                        http_pool._pooled_https_request("GET", parsed_a, {}, None)
                    )
                    worker_out.append(
                        http_pool._pooled_https_request("GET", parsed_b, {}, None)
                    )
                finally:
                    http_pool._close_thread_pool()

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=5)
            self.assertEqual(worker_out, [(200, b"/one"), (200, b"/two?x=1")])
            self.assertEqual(len(created), 2)
            self.assertNotEqual(created[0][0], created[1][0])
            self.assertIsNot(created[0][1], created[1][1])

    def test_idle_ttl_expiry_and_dropped_socket_evict_stale_connection(self):
        """Expired idle TTL or missing sock closes the pooled entry and reconnects."""
        created: list[_FakeConnection] = []
        now = [1000.0]

        def factory(host, port, timeout=None, context=None):
            idx = len(created)
            conn = _FakeConnection(
                host,
                port,
                timeout=timeout,
                context=context,
                handler=lambda c, m, t, b, h: _FakeResponse(200, f"c{idx}".encode()),
            )
            created.append(conn)
            return conn

        parsed = urllib.parse.urlsplit("https://api.example:8443/items")
        with (
            unittest.mock.patch(
                "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
            ),
            unittest.mock.patch(
                "lane.http_pool.time.monotonic", side_effect=lambda: now[0]
            ),
        ):
            self.assertEqual(
                http_pool._pooled_https_request("GET", parsed, {}, None), (200, b"c0")
            )
            now[0] += http_pool._IDLE_TTL
            self.assertEqual(
                http_pool._pooled_https_request("GET", parsed, {}, None), (200, b"c0")
            )
            # Exceeding TTL evicts conn 0.
            now[0] += http_pool._IDLE_TTL + 0.1
            self.assertEqual(
                http_pool._pooled_https_request("GET", parsed, {}, None), (200, b"c1")
            )
            self.assertTrue(created[0].closed)
            # Clearing sock on pooled conn 1 forces a fresh conn 2.
            created[1].sock = None
            self.assertEqual(
                http_pool._pooled_https_request("GET", parsed, {}, None), (200, b"c2")
            )
            self.assertTrue(created[1].closed)
            self.assertEqual(len(created), 3)

    def test_stale_retry_on_get_and_head_only_never_post(self):
        """Reused GET/HEAD retry once on transport error; POST never retries."""
        created: list[_FakeConnection] = []

        def factory(host, port, timeout=None, context=None):
            idx = len(created)

            def handler(conn, method, target, body, headers):
                if idx == 0 and len(conn.requests) == 2:
                    return http.client.RemoteDisconnected("idle peer close")
                if idx == 1 and len(conn.requests) == 2:
                    return ConnectionResetError("reset on head")
                if idx == 2 and len(conn.requests) == 2:
                    return ConnectionResetError("reset on post")
                return _FakeResponse(200, f"{method}:{idx}".encode())

            conn = _FakeConnection(
                host, port, timeout=timeout, context=context, handler=handler
            )
            created.append(conn)
            return conn

        parsed = urllib.parse.urlsplit("https://api.example/resource")
        with unittest.mock.patch(
            "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
        ):
            # Populate conn 0, then GET fails on stale conn 0 and retries on conn 1.
            self.assertEqual(
                http_pool._pooled_https_request("GET", parsed, {}, None),
                (200, b"GET:0"),
            )
            self.assertEqual(
                http_pool._pooled_https_request("GET", parsed, {}, None),
                (200, b"GET:1"),
            )
            self.assertTrue(created[0].closed)

            # HEAD fails on stale conn 1 and retries on conn 2.
            self.assertEqual(
                http_pool._pooled_https_request("HEAD", parsed, {}, None),
                (200, b"HEAD:2"),
            )
            self.assertTrue(created[1].closed)

            # POST fails on stale conn 2 and must NOT retry.
            with self.assertRaises(ConnectionResetError):
                http_pool._pooled_https_request("POST", parsed, {}, b"{}")
            self.assertTrue(created[2].closed)
            self.assertEqual(len(created), 3)

    def test_evicts_on_connection_close_header_and_will_close(self):
        """Responses with Connection: close or will_close=True are evicted."""
        created: list[_FakeConnection] = []

        def factory(host, port, timeout=None, context=None):
            idx = len(created)

            def handler(conn, method, target, body, headers):
                if target == "/hdr-close":
                    return _FakeResponse(
                        200, b"h", headers={"Connection": "keep-alive, Close"}
                    )
                if target == "/will-close":
                    return _FakeResponse(200, b"w", will_close=True)
                return _FakeResponse(200, f"c{idx}".encode())

            conn = _FakeConnection(
                host, port, timeout=timeout, context=context, handler=handler
            )
            created.append(conn)
            return conn

        with unittest.mock.patch(
            "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
        ):
            self.assertEqual(
                http_pool._pooled_https_request(
                    "GET",
                    urllib.parse.urlsplit("https://api.example/hdr-close"),
                    {},
                    None,
                ),
                (200, b"h"),
            )
            self.assertTrue(created[0].closed)

            self.assertEqual(
                http_pool._pooled_https_request(
                    "GET",
                    urllib.parse.urlsplit("https://api.example/will-close"),
                    {},
                    None,
                ),
                (200, b"w"),
            )
            self.assertTrue(created[1].closed)

            self.assertEqual(
                http_pool._pooled_https_request(
                    "GET", urllib.parse.urlsplit("https://api.example/ok"), {}, None
                ),
                (200, b"c2"),
            )
            self.assertFalse(created[2].closed)

    def test_gzip_decompression_and_corrupt_gzip_eviction(self):
        """Valid gzip bodies decompress cleanly; corrupt gzip evicts the connection."""
        created: list[_FakeConnection] = []

        def factory(host, port, timeout=None, context=None):
            idx = len(created)

            def handler(conn, method, target, body, headers):
                if target == "/good-gz":
                    return _FakeResponse(
                        200,
                        gzip.compress(b"hello-gz"),
                        headers={"Content-Encoding": "GZip"},
                    )
                if target == "/bad-gz":
                    return _FakeResponse(
                        200, b"not-gzip", headers={"Content-Encoding": "gzip"}
                    )
                return _FakeResponse(200, f"c{idx}".encode())

            conn = _FakeConnection(
                host, port, timeout=timeout, context=context, handler=handler
            )
            created.append(conn)
            return conn

        with unittest.mock.patch(
            "lane.http_pool.http.client.HTTPSConnection", side_effect=factory
        ):
            self.assertEqual(
                http_pool._pooled_https_request(
                    "GET",
                    urllib.parse.urlsplit("https://api.example/good-gz"),
                    {},
                    None,
                ),
                (200, b"hello-gz"),
            )
            self.assertFalse(created[0].closed)

            with self.assertRaises(gzip.BadGzipFile):
                http_pool._pooled_https_request(
                    "GET", urllib.parse.urlsplit("https://api.example/bad-gz"), {}, None
                )
            self.assertTrue(created[0].closed)

            self.assertEqual(
                http_pool._pooled_https_request(
                    "GET", urllib.parse.urlsplit("https://api.example/after"), {}, None
                ),
                (200, b"c1"),
            )
            self.assertEqual(len(created), 2)

    def test_close_thread_pool_closes_all_and_suppresses_close_errors(self):
        """_close_thread_pool closes every pooled connection even if close raises."""
        c1 = _FakeConnection("a.example", 443, close_error=OSError("already closed"))
        c2 = _FakeConnection("b.example", 443)
        pool_map = http_pool._pool_map()
        pool_map[("a.example", 443)] = (c1, 1.0)
        pool_map[("b.example", 443)] = (c2, 2.0)

        http_pool._close_thread_pool()

        self.assertTrue(c1.closed)
        self.assertTrue(c2.closed)
        self.assertEqual(http_pool._pool_map(), {})


class RequestHelperTests(unittest.TestCase):
    """Direct unit tests for _request_target, _keepalive_headers, and _decode_response_body."""

    def test_request_target(self):
        """Builds request target from path and optional query string."""
        cases = [
            ("https://example.com", "/"),
            ("https://example.com/v1/items", "/v1/items"),
            (
                "https://example.com/v1/items?page=2&per_page=10",
                "/v1/items?page=2&per_page=10",
            ),
            ("https://example.com?page=1", "/?page=1"),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                parsed = urllib.parse.urlsplit(url)
                self.assertEqual(http_pool._request_target(parsed), expected)

    def test_keepalive_headers(self):
        """Copies headers without mutating caller dict and sets keep-alive/gzip."""
        caller_headers = {
            "Accept": "application/json",
            "X-Trace": "abc",
            "Connection": "close",
            "Accept-Encoding": "identity",
        }
        snapshot = dict(caller_headers)

        result = http_pool._keepalive_headers(caller_headers)

        self.assertEqual(caller_headers, snapshot)
        self.assertIsNot(result, caller_headers)
        self.assertEqual(
            result,
            {
                "Accept": "application/json",
                "X-Trace": "abc",
                "Connection": "keep-alive",
                "Accept-Encoding": "gzip",
            },
        )

    def test_decode_response_body(self):
        """Decompresses non-empty gzip bodies and passes through plain or empty bodies."""
        plain_resp = _FakeResponse(200, b"plain-text")
        self.assertEqual(
            http_pool._decode_response_body(plain_resp, b"plain-text"),
            b"plain-text",
        )

        identity_resp = _FakeResponse(
            200, b"plain-text", headers={"Content-Encoding": "identity"}
        )
        self.assertEqual(
            http_pool._decode_response_body(identity_resp, b"plain-text"),
            b"plain-text",
        )

        empty_gz_resp = _FakeResponse(204, b"", headers={"Content-Encoding": "gzip"})
        self.assertEqual(http_pool._decode_response_body(empty_gz_resp, b""), b"")

        payload = gzip.compress(b"hello-world")
        gz_resp = _FakeResponse(200, payload, headers={"Content-Encoding": "GZip"})
        self.assertEqual(
            http_pool._decode_response_body(gz_resp, payload),
            b"hello-world",
        )

        bad_gz_resp = _FakeResponse(
            200, b"not-gzip", headers={"Content-Encoding": "gzip"}
        )
        with self.assertRaises((OSError, EOFError, zlib.error)):
            http_pool._decode_response_body(bad_gz_resp, b"not-gzip")

        truncated = payload[:-4]
        with self.assertRaises((OSError, EOFError, zlib.error)):
            http_pool._decode_response_body(gz_resp, truncated)


class CompletePooledResponseTests(unittest.TestCase):
    """Direct unit tests for _complete_pooled_response."""

    def test_plain_keepalive_response_pools_connection_without_evicting(self):
        """Plain keep-alive response returns (status, raw) and stores (conn, ts)."""
        pool = threading.local()
        key = ("api.example", 443)
        conn = _FakeConnection("api.example", 443)
        resp = _FakeResponse(201, b"created")
        evicted: list[tuple[tuple[str, int], object]] = []

        with unittest.mock.patch("lane.http_pool.time.monotonic", return_value=123.5):
            result = http_pool._complete_pooled_response(
                resp,
                b"created",
                key,
                conn,
                lambda k, c: evicted.append((k, c)),
                pool=pool,
            )

        self.assertEqual(result, (201, b"created"))
        self.assertEqual(evicted, [])
        self.assertEqual(http_pool._pool_map(pool), {key: (conn, 123.5)})

    def test_gzip_keepalive_response_decompresses_and_pools_connection(self):
        """Gzip-encoded keep-alive response decompresses body and returns conn to pool."""
        pool = threading.local()
        key = ("api.example", 443)
        conn = _FakeConnection("api.example", 443)
        compressed = gzip.compress(b"compressed-payload")
        resp = _FakeResponse(200, compressed, headers={"Content-Encoding": "gzip"})
        evicted: list[tuple[tuple[str, int], object]] = []

        with unittest.mock.patch("lane.http_pool.time.monotonic", return_value=456.0):
            result = http_pool._complete_pooled_response(
                resp,
                compressed,
                key,
                conn,
                lambda k, c: evicted.append((k, c)),
                pool=pool,
            )

        self.assertEqual(result, (200, b"compressed-payload"))
        self.assertEqual(evicted, [])
        self.assertEqual(http_pool._pool_map(pool), {key: (conn, 456.0)})

    def test_corrupt_gzip_evicts_connection_and_reraises(self):
        """OSError, EOFError, and zlib.error during decode evict conn and re-raise."""
        key = ("api.example", 443)
        compressed = gzip.compress(b"hello-world")

        # Bad gzip header raises gzip.BadGzipFile (OSError subclass).
        pool_os = threading.local()
        conn_os = _FakeConnection("api.example", 443)
        evicted_os: list[tuple[tuple[str, int], object]] = []
        bad_resp = _FakeResponse(200, b"not-gzip", headers={"Content-Encoding": "gzip"})
        with self.assertRaises(OSError):
            http_pool._complete_pooled_response(
                bad_resp,
                b"not-gzip",
                key,
                conn_os,
                lambda k, c: evicted_os.append((k, c)),
                pool=pool_os,
            )
        self.assertEqual(evicted_os, [(key, conn_os)])
        self.assertEqual(http_pool._pool_map(pool_os), {})

        # Truncated gzip payload raises EOFError.
        pool_eof = threading.local()
        conn_eof = _FakeConnection("api.example", 443)
        evicted_eof: list[tuple[tuple[str, int], object]] = []
        trunc_resp = _FakeResponse(
            200, compressed[:-4], headers={"Content-Encoding": "gzip"}
        )
        with self.assertRaises(EOFError):
            http_pool._complete_pooled_response(
                trunc_resp,
                compressed[:-4],
                key,
                conn_eof,
                lambda k, c: evicted_eof.append((k, c)),
                pool=pool_eof,
            )
        self.assertEqual(evicted_eof, [(key, conn_eof)])
        self.assertEqual(http_pool._pool_map(pool_eof), {})

        # Explicit zlib.error also evicts and re-raises.
        pool_zlib = threading.local()
        conn_zlib = _FakeConnection("api.example", 443)
        evicted_zlib: list[tuple[tuple[str, int], object]] = []
        with (
            unittest.mock.patch.object(
                http_pool,
                "_decode_response_body",
                side_effect=zlib.error("corrupt deflate"),
            ),
            self.assertRaises(zlib.error),
        ):
            http_pool._complete_pooled_response(
                bad_resp,
                b"bad",
                key,
                conn_zlib,
                lambda k, c: evicted_zlib.append((k, c)),
                pool=pool_zlib,
            )
        self.assertEqual(evicted_zlib, [(key, conn_zlib)])
        self.assertEqual(http_pool._pool_map(pool_zlib), {})

    def test_closing_response_evicts_instead_of_pooling(self):
        """Responses with Connection: close or will_close=True evict the connection."""
        key = ("api.example", 443)
        cases = [
            (
                "connection-header",
                _FakeResponse(200, b"hdr", headers={"Connection": "keep-alive, Close"}),
                b"hdr",
                b"hdr",
            ),
            (
                "will-close",
                _FakeResponse(200, b"wc", will_close=True),
                b"wc",
                b"wc",
            ),
            (
                "gzip-with-close",
                _FakeResponse(
                    200,
                    gzip.compress(b"gz-close"),
                    headers={"Content-Encoding": "gzip", "Connection": "close"},
                ),
                gzip.compress(b"gz-close"),
                b"gz-close",
            ),
        ]
        for label, resp, raw, expected_body in cases:
            with self.subTest(case=label):
                pool = threading.local()
                conn = _FakeConnection("api.example", 443)
                evicted: list[tuple[tuple[str, int], object]] = []

                result = http_pool._complete_pooled_response(
                    resp,
                    raw,
                    key,
                    conn,
                    lambda k, c, ev=evicted: ev.append((k, c)),
                    pool=pool,
                )

                self.assertEqual(result, (200, expected_body))
                self.assertEqual(evicted, [(key, conn)])
                self.assertEqual(http_pool._pool_map(pool), {})


class ProxyAndOpenerTests(unittest.TestCase):
    """Tests for _uses_https_proxy and _opener_request helpers."""

    def test_uses_https_proxy_respects_proxies_and_proxy_bypass(self):
        """Proxy detection honors https/all proxies and host / host:port bypasses."""
        parsed_default = urllib.parse.urlsplit("https://api.example/x")
        parsed_port = urllib.parse.urlsplit("https://api.example:8443/x")

        with unittest.mock.patch(
            "lane.http_pool.urllib.request.getproxies", return_value={}
        ):
            self.assertFalse(http_pool._uses_https_proxy(parsed_default))

        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies",
                return_value={"https": "http://proxy.example:8080"},
            ),
            unittest.mock.patch(
                "lane.http_pool.urllib.request.proxy_bypass", return_value=False
            ),
        ):
            self.assertTrue(http_pool._uses_https_proxy(parsed_default))

        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies",
                return_value={"all": "http://proxy.example:8080"},
            ),
            unittest.mock.patch(
                "lane.http_pool.urllib.request.proxy_bypass",
                side_effect=lambda h: h == "api.example:8443",
            ),
        ):
            self.assertFalse(http_pool._uses_https_proxy(parsed_port))
            self.assertTrue(http_pool._uses_https_proxy(parsed_default))

        with (
            unittest.mock.patch(
                "lane.http_pool.urllib.request.getproxies",
                return_value={"https": "http://proxy.example:8080"},
            ),
            unittest.mock.patch(
                "lane.http_pool.urllib.request.proxy_bypass", return_value=True
            ),
        ):
            self.assertFalse(http_pool._uses_https_proxy(parsed_default))

    def test_opener_request_handles_200_and_http_error(self):
        """_opener_request returns (200, body) on OK and (code, body) on HTTPError."""
        captured = {}

        def ok_opener(req, timeout=None):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["data"] = req.data
            captured["header"] = req.get_header("X-custom")
            captured["timeout"] = timeout
            return io.BytesIO(b'{"ok": true}')

        status, body = http_pool._opener_request(
            ok_opener,
            "https://api.example/v1",
            "POST",
            {"X-Custom": "abc"},
            b"{}",
            timeout=12,
        )
        self.assertEqual((status, body), (200, b'{"ok": true}'))
        self.assertEqual(
            captured,
            {
                "url": "https://api.example/v1",
                "method": "POST",
                "data": b"{}",
                "header": "abc",
                "timeout": 12,
            },
        )

        err = urllib.error.HTTPError(
            "https://api.example/v1",
            422,
            "Unprocessable",
            {},
            io.BytesIO(b"bad payload"),
        )
        err_opener = unittest.mock.Mock(side_effect=err)
        self.assertEqual(
            http_pool._opener_request(
                err_opener, "https://api.example/v1", "GET", {}, None
            ),
            (422, b"bad payload"),
        )


class GitHubBoundaryTests(unittest.TestCase):
    """Verify legacy http_pool wrappers are retired from lane.github."""

    def setUp(self):
        http_pool._close_thread_pool()

    def tearDown(self):
        http_pool._close_thread_pool()

    def test_github_does_not_expose_retired_http_pool_symbols(self):
        """Retired lane.http_pool re-exports and wrappers are absent on lane.github."""
        for name in (
            "_IDLE_TTL",
            "_POOL",
            "_SAFE_RETRY_METHODS",
            "_SSL_CONTEXT",
            "_TIMEOUT",
            "_close_conn",
            "_is_gzip_encoded",
            "_opener_request",
            "_response_closes",
            "_uses_https_proxy",
            "_pool_map",
            "_evict_conn",
            "_close_thread_pool",
            "_make_https_connection",
            "_acquire_conn",
            "_pooled_https_request",
        ):
            with self.subTest(symbol=name):
                self.assertFalse(hasattr(github, name))

    def test_patching_http_pool_ssl_context_idle_ttl_and_make_conn_intercepts_call(
        self,
    ):
        """Patching _SSL_CONTEXT, _IDLE_TTL, and _make_https_connection on http_pool."""
        custom_ctx = ssl.create_default_context()
        seen_contexts = []
        created: list[_FakeConnection] = []

        def fake_https_conn(host, port, timeout=None, context=None):
            seen_contexts.append(context)
            conn = _FakeConnection(
                host,
                port,
                timeout=timeout,
                context=context,
                handler=lambda c, m, t, b, h: _FakeResponse(200, b'{"ok": true}'),
            )
            created.append(conn)
            return conn

        gh = github.GitHub("https://api.example", "owner/repo", "inst-val")
        with (
            unittest.mock.patch.object(
                http_pool, "_uses_https_proxy", return_value=False
            ),
            unittest.mock.patch.object(http_pool, "_SSL_CONTEXT", custom_ctx),
            unittest.mock.patch.object(http_pool, "_IDLE_TTL", -1.0),
            unittest.mock.patch(
                "lane.http_pool.http.client.HTTPSConnection",
                side_effect=fake_https_conn,
            ),
        ):
            self.assertEqual(gh.call("GET", "/one"), {"ok": True})
            self.assertEqual(gh.call("GET", "/two"), {"ok": True})

        self.assertEqual(seen_contexts, [custom_ctx, custom_ctx])
        self.assertEqual(len(created), 2)
        self.assertTrue(created[0].closed)

        # Patching http_pool._make_https_connection directly intercepts GitHub.call.
        custom_conn = _FakeConnection(
            "api.example",
            443,
            handler=lambda c, m, t, b, h: _FakeResponse(200, b'{"via": "seam"}'),
        )
        with (
            unittest.mock.patch.object(
                http_pool, "_uses_https_proxy", return_value=False
            ),
            unittest.mock.patch.object(
                http_pool, "_make_https_connection", return_value=custom_conn
            ) as mock_make,
        ):
            http_pool._close_thread_pool()
            self.assertEqual(gh.call("GET", "/seam"), {"via": "seam"})
            mock_make.assert_called_once_with("api.example", 443, http_pool._TIMEOUT)

    def test_patching_http_pool_pool_evict_and_request_helpers_intercepts_call(self):
        """Patching _POOL, _evict_conn, and request helpers on lane.http_pool works."""
        isolated_pool = threading.local()
        gh = github.GitHub("https://api.example", "owner/repo", "inst-val")
        real_evict = http_pool._evict_conn
        evicted_keys = []

        def spy_evict(key, conn=None, *, pool=None):
            evicted_keys.append(key)
            real_evict(key, conn, pool=isolated_pool if pool is None else pool)

        conn = _FakeConnection(
            "api.example",
            443,
            handler=lambda c, m, t, b, h: _FakeResponse(
                200, b'{"closed": true}', headers={"Connection": "close"}
            ),
        )
        with (
            unittest.mock.patch.object(http_pool, "_POOL", isolated_pool),
            unittest.mock.patch.object(
                http_pool, "_uses_https_proxy", return_value=False
            ),
            unittest.mock.patch.object(
                http_pool, "_make_https_connection", return_value=conn
            ),
            unittest.mock.patch.object(
                http_pool, "_evict_conn", side_effect=spy_evict
            ),
        ):
            self.assertEqual(gh.call("GET", "/close"), {"closed": True})
        self.assertEqual(evicted_keys, [("api.example", 443)])

        with (
            unittest.mock.patch.object(
                http_pool, "_uses_https_proxy", return_value=False
            ),
            unittest.mock.patch.object(
                http_pool,
                "_pooled_https_request",
                return_value=(200, b'{"pooled": 1}'),
            ) as mock_pooled,
        ):
            self.assertEqual(gh.call("GET", "/p"), {"pooled": 1})
            mock_pooled.assert_called_once()

        with (
            unittest.mock.patch.object(
                http_pool, "_uses_https_proxy", return_value=True
            ),
            unittest.mock.patch.object(
                http_pool, "_opener_request", return_value=(200, b'{"opened": 1}')
            ) as mock_opener,
        ):
            self.assertEqual(gh.call("GET", "/o"), {"opened": 1})
            mock_opener.assert_called_once()


if __name__ == "__main__":
    unittest.main()
