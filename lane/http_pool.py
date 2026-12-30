"""Thread-local HTTPS keep-alive connection pool and low-level HTTP transport helpers.

Stdlib-only transport layer used by ``lane.github`` to reuse TLS connections per
thread while keeping proxy fallback and custom opener injection intact.
"""

import atexit
import contextlib
import gzip
import http.client
import ssl
import threading
import time
import urllib.error
import urllib.request
import zlib

_TIMEOUT = 30
_IDLE_TTL = 45.0
_SAFE_RETRY_METHODS = frozenset({"GET", "HEAD"})
_SSL_CONTEXT = ssl.create_default_context()
# http.client.HTTPSConnection is not thread-safe; each thread owns a private
# connection map via threading.local() and checks out a connection for each call.
_POOL = threading.local()


def _pool_map(pool=None) -> dict:
    local = _POOL if pool is None else pool
    conns = getattr(local, "conns", None)
    if conns is None:
        conns = {}
        local.conns = conns
    return conns


def _close_conn(conn) -> None:
    with contextlib.suppress(OSError, http.client.HTTPException):
        conn.close()


def _evict_conn(key: tuple[str, int], conn=None, *, pool=None) -> None:
    pooled = _pool_map(pool).pop(key, None)
    if pooled is not None:
        _close_conn(pooled[0])
    if conn is not None and (pooled is None or pooled[0] is not conn):
        _close_conn(conn)


def _close_thread_pool(*, pool=None) -> None:
    local = _POOL if pool is None else pool
    conns = getattr(local, "conns", None)
    if not conns:
        return
    for conn, _ in list(conns.values()):
        _close_conn(conn)
    conns.clear()


atexit.register(_close_thread_pool)


def _uses_https_proxy(parsed) -> bool:
    proxies = urllib.request.getproxies()
    if not (proxies.get("https") or proxies.get("all")):
        return False
    host = parsed.hostname or ""
    if parsed.port is not None and urllib.request.proxy_bypass(f"{host}:{parsed.port}"):
        return False
    return not urllib.request.proxy_bypass(host)


def _make_https_connection(
    host: str,
    port: int,
    timeout: float,
    *,
    context: ssl.SSLContext | None = None,
) -> http.client.HTTPSConnection:
    ssl_ctx = _SSL_CONTEXT if context is None else context
    return http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl_ctx)


def _acquire_conn(
    host: str,
    port: int,
    timeout: float,
    *,
    idle_ttl: float | None = None,
    make_conn=None,
    pool=None,
):
    key = (host.lower(), port)
    ttl = _IDLE_TTL if idle_ttl is None else idle_ttl
    conn_factory = _make_https_connection if make_conn is None else make_conn
    entry = _pool_map(pool).pop(key, None)
    if entry is not None:
        conn, last_used = entry
        if conn.sock is not None and (time.monotonic() - last_used) <= ttl:
            conn.timeout = timeout
            if hasattr(conn.sock, "settimeout"):
                conn.sock.settimeout(timeout)
            return conn, True
        _close_conn(conn)
    return conn_factory(host, port, timeout), False


def _response_closes(resp) -> bool:
    if getattr(resp, "will_close", False):
        return True
    conn_hdr = resp.getheader("Connection") or ""
    return "close" in {tok.strip().lower() for tok in conn_hdr.split(",")}


def _is_gzip_encoded(content_encoding) -> bool:
    if not content_encoding:
        return False
    return "gzip" in {tok.strip().lower() for tok in content_encoding.split(",")}


def _request_target(parsed) -> str:
    return (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")


def _keepalive_headers(headers: dict[str, str]) -> dict[str, str]:
    req_headers = dict(headers)
    req_headers["Connection"] = "keep-alive"
    req_headers["Accept-Encoding"] = "gzip"
    return req_headers


def _decode_response_body(resp, raw: bytes) -> bytes:
    if raw and _is_gzip_encoded(resp.getheader("Content-Encoding")):
        return gzip.decompress(raw)
    return raw


def _complete_pooled_response(
    resp,
    raw: bytes,
    key: tuple[str, int],
    conn,
    evict,
    pool=None,
) -> tuple[int, bytes]:
    try:
        raw = _decode_response_body(resp, raw)
    except (OSError, EOFError, zlib.error):
        evict(key, conn)
        raise
    if _response_closes(resp):
        evict(key, conn)
    else:
        _pool_map(pool)[key] = (conn, time.monotonic())
    return resp.status, raw


def _pooled_https_request(
    method: str,
    parsed,
    headers: dict[str, str],
    data: bytes | None,
    timeout: float = _TIMEOUT,
    *,
    pool=None,
    idle_ttl: float | None = None,
    safe_retry_methods=None,
    acquire_conn=None,
    evict_conn=None,
) -> tuple[int, bytes]:
    host = parsed.hostname
    port = parsed.port or 443
    key = (host.lower(), port)
    target = _request_target(parsed)
    req_headers = _keepalive_headers(headers)
    retry_methods = (
        _SAFE_RETRY_METHODS if safe_retry_methods is None else safe_retry_methods
    )
    can_retry_stale = method.upper() in retry_methods
    acquire = acquire_conn or (
        lambda h, p, t: _acquire_conn(h, p, t, idle_ttl=idle_ttl, pool=pool)
    )
    evict = evict_conn or (lambda k, c=None: _evict_conn(k, c, pool=pool))

    for _attempt in range(2):
        conn, reused = acquire(host, port, timeout)
        try:
            conn.request(method, target, body=data, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
        except (OSError, http.client.HTTPException) as err:
            evict(key, conn)
            # A timeout has used up its time; only a stale connection is retried.
            timed_out = isinstance(err, TimeoutError)
            if reused and can_retry_stale and not timed_out:
                continue
            raise
        return _complete_pooled_response(resp, raw, key, conn, evict, pool=pool)
    # Unreachable: loop either returns or raises on attempt 1 (reused=False).
    return 0, b""


def _opener_request(
    open_fn,
    url: str,
    method: str,
    headers: dict[str, str],
    data: bytes | None,
    timeout: float = _TIMEOUT,
) -> tuple[int, bytes]:
    req = urllib.request.Request(  # noqa: S310
        url, data=data, method=method
    )
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        with open_fn(req, timeout=timeout) as resp:
            return 200, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()
