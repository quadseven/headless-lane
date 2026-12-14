"""The lane's own GitHub identity: a GitHub App installed on one repository.

The App key never leaves the lane's persistent volume. Each tick mints a
one-hour installation token, scoped by GitHub to the installed repository.
"""

import atexit
import base64
import contextlib
import gzip
import http.client
import json
import re
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

_TIMEOUT = 30
_IDLE_TTL = 45.0
_SAFE_RETRY_METHODS = frozenset({"GET", "HEAD"})
_SSL_CONTEXT = ssl.create_default_context()
# http.client.HTTPSConnection is not thread-safe; each thread owns a private
# connection map via threading.local() and checks out a connection for each call.
_POOL = threading.local()


def _pool_map() -> dict:
    conns = getattr(_POOL, "conns", None)
    if conns is None:
        conns = {}
        _POOL.conns = conns
    return conns


def _close_conn(conn) -> None:
    with contextlib.suppress(OSError, http.client.HTTPException):
        conn.close()


def _evict_conn(key: tuple[str, int], conn=None) -> None:
    pooled = _pool_map().pop(key, None)
    if pooled is not None:
        _close_conn(pooled[0])
    if conn is not None and (pooled is None or pooled[0] is not conn):
        _close_conn(conn)


def _close_thread_pool() -> None:
    conns = getattr(_POOL, "conns", None)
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


def _make_https_connection(host: str, port: int, timeout: float) -> http.client.HTTPSConnection:
    return http.client.HTTPSConnection(host, port, timeout=timeout, context=_SSL_CONTEXT)


def _acquire_conn(host: str, port: int, timeout: float):
    key = (host.lower(), port)
    entry = _pool_map().pop(key, None)
    if entry is not None:
        conn, last_used = entry
        if conn.sock is not None and (time.monotonic() - last_used) <= _IDLE_TTL:
            return conn, True
        _close_conn(conn)
    return _make_https_connection(host, port, timeout), False


def _response_closes(resp) -> bool:
    if getattr(resp, "will_close", False):
        return True
    conn_hdr = resp.getheader("Connection") or ""
    return "close" in {tok.strip().lower() for tok in conn_hdr.split(",")}


def _is_gzip_encoded(content_encoding) -> bool:
    if not content_encoding:
        return False
    return "gzip" in {tok.strip().lower() for tok in content_encoding.split(",")}


def _pooled_https_request(
    method: str,
    parsed,
    headers: dict[str, str],
    data: bytes | None,
    timeout: float = _TIMEOUT,
) -> tuple[int, bytes]:
    host = parsed.hostname
    port = parsed.port or 443
    key = (host.lower(), port)
    target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    req_headers = dict(headers)
    req_headers["Connection"] = "keep-alive"
    req_headers["Accept-Encoding"] = "gzip"
    can_retry_stale = method.upper() in _SAFE_RETRY_METHODS

    for _attempt in range(2):
        conn, reused = _acquire_conn(host, port, timeout)
        try:
            conn.request(method, target, body=data, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
        except (OSError, http.client.HTTPException):
            _evict_conn(key, conn)
            if reused and can_retry_stale:
                continue
            raise
        if raw and _is_gzip_encoded(resp.getheader("Content-Encoding")):
            try:
                raw = gzip.decompress(raw)
            except (OSError, EOFError, zlib.error):
                _evict_conn(key, conn)
                raise
        if _response_closes(resp):
            _evict_conn(key, conn)
        else:
            _pool_map()[key] = (conn, time.monotonic())
        return resp.status, raw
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
    req = urllib.request.Request(url, data=data, method=method)  # noqa: S310 - https enforced by caller
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        with open_fn(req, timeout=timeout) as resp:
            return 200, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(app_id: str, key_path: str, now=None) -> str:
    """An RS256 JWT for the App, signed with openssl (no third-party crypto)."""
    now = int(time.time() if now is None else now)
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64url(json.dumps({"iat": now - 60, "exp": now + 540, "iss": app_id}).encode())
    signing_input = (header + "." + claims).encode()
    sig = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", key_path, "-binary"],
        input=signing_input, capture_output=True, check=True,
    ).stdout
    return header + "." + claims + "." + _b64url(sig)


class GitHubRequestError(ValueError):
    """A GitHub call violated URL or path safety rules."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


class GitHubAPIError(RuntimeError):
    """The GitHub API returned an HTTP error."""

    def __init__(self, message: str, code: str = "github_api_error"):
        super().__init__(message)
        self.code = code


class GitHub:
    def __init__(self, api: str, repo: str, token: str = "", opener=None):
        self.api = api.rstrip("/")
        self.repo = repo
        self.token = token
        self._opener = opener
        self._open = opener or urllib.request.urlopen
        self._permissions = {}
        self._trust_views = {}

    def call(self, method: str, path: str, body=None, auth: str = ""):
        if not path.startswith("/") or path.startswith("//"):
            raise GitHubRequestError(
                "GitHub calls require a path starting with a single slash",
                code="invalid_github_path",
            )
        url = self.api + path
        parsed = urllib.parse.urlsplit(url)
        if (
            not url.startswith("https://")
            or parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise GitHubRequestError(
                "GitHub calls go over https only",
                code="insecure_github_url",
            )
        data = None if body is None else json.dumps(body).encode()
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "headless-lane",
            "Authorization": auth or ("Bearer " + self.token),
        }
        if data is not None:
            headers["Content-Type"] = "application/json"

        if self._opener is not None or _uses_https_proxy(parsed):
            open_fn = self._opener if self._opener is not None else urllib.request.urlopen
            status_code, raw = _opener_request(open_fn, url, method, headers, data, timeout=_TIMEOUT)
        else:
            status_code, raw = _pooled_https_request(method, parsed, headers, data, timeout=_TIMEOUT)

        if status_code >= 400:
            detail = raw.decode(errors="replace")[:300]
            raise GitHubAPIError(f"GitHub {method} {path} -> {status_code}: {detail}") from None
        if 300 <= status_code < 400:
            return None
        return json.loads(raw) if raw else None

    def mint(self, app_id: str, installation_id: str, key_path: str) -> str:
        jwt = app_jwt(app_id, key_path)
        out = self.call("POST", f"/app/installations/{installation_id}/access_tokens",
                        body={}, auth="Bearer " + jwt)
        self.token = out["token"]
        return self.token

    # -- the few calls the lane needs, all inside self.repo --

    def queue(self, label: str, claimed_label: str):
        """Open issues carrying the lane label and not yet claimed, oldest first."""
        issues = self.call("GET", f"/repos/{self.repo}/issues?state=open&labels={label}"
                                  "&sort=created&direction=asc&per_page=50") or []
        return pick_unclaimed(issues, claimed_label)

    def claim(self, number: int, claimed_label: str, note: str):
        self.call("POST", f"/repos/{self.repo}/issues/{number}/labels",
                  body={"labels": [claimed_label]})
        self.call("POST", f"/repos/{self.repo}/issues/{number}/comments", body={"body": note})

    def comment(self, number: int, note: str):
        self.call("POST", f"/repos/{self.repo}/issues/{number}/comments", body={"body": note})

    def untrusted_reason(self, number: int, label: str):
        """None if a writer applied the lane label after the issue's last edit.

        Anyone can open an issue on a public repository; only someone with
        write access can label it. An edit after labelling voids the label.
        On success, self.visible holds GitHub's rendered title and body.
        """
        if number in self._trust_views:
            issue = self._trust_views.pop(number)
        else:
            issue = self._trust_view(number)
        if not issue:
            return "issue not readable"
        nodes = [e for e in issue["timelineItems"]["nodes"] if e]
        labelled = [e for e in nodes if (e.get("label") or {}).get("name") == label]
        if not labelled:
            return "no label event"
        last = labelled[-1]
        reason = _hidden_markup(issue.get("body") or "") or _edited_after(issue, nodes, last["createdAt"]) or self._labeller_reason(last)
        if reason is None:
            self.visible = {"title": issue.get("title", ""), "body": issue.get("bodyText", "")}
        return reason

    def prefetch_trust_views(self, numbers):
        """Batch up to 10 validated issue trust views per GraphQL call into self._trust_views."""
        validated = []
        seen = set()
        for n in numbers:
            if isinstance(n, bool) or not isinstance(n, int) or n <= 0:
                raise GitHubRequestError(
                    f"invalid issue number: {n!r}",
                    code="invalid_issue_number",
                )
            if n not in seen:
                seen.add(n)
                validated.append(n)
        if not validated:
            return
        owner, name = self.repo.split("/")
        for offset in range(0, len(validated), 10):
            chunk = validated[offset:offset + 10]
            aliases = [(f"i{idx}", num) for idx, num in enumerate(chunk)]
            fields = " ".join(
                f"{alias}: issue(number: {num}){{{_TRUST_FIELDS}}}"
                for alias, num in aliases
            )
            q = f"query($o:String!,$n:String!){{repository(owner:$o,name:$n){{{fields}}}}}"
            data = self.call("POST", "/graphql", body={"query": q, "variables": {
                "o": owner, "n": name}})
            repo = _graphql_repository(data)
            for alias, num in aliases:
                self._trust_views[num] = repo.get(alias)

    def _trust_view(self, number: int):
        owner, name = self.repo.split("/")
        q = f"query($o:String!,$n:String!,$i:Int!){{repository(owner:$o,name:$n){{issue(number:$i){{{_TRUST_FIELDS}}}}}}}"
        data = self.call("POST", "/graphql", body={"query": q, "variables": {
            "o": owner, "n": name, "i": number}})
        return _graphql_repository(data).get("issue")

    def _labeller_reason(self, event):
        actor = (event.get("actor") or {}).get("login", "")
        if not actor:
            return "label applied by an unknown actor"
        if actor in self._permissions:
            perm = self._permissions[actor]
        else:
            perm = self.call("GET", f"/repos/{self.repo}/collaborators/{actor}/permission")
            if isinstance(perm, dict):
                self._permissions[actor] = perm
        if (perm or {}).get("permission") not in ("admin", "maintain", "write"):
            return f"labelled by {actor}, who has no write access"
        return None

    def default_branch(self) -> str:
        return self.call("GET", f"/repos/{self.repo}")["default_branch"]

    def open_pr(self, head: str, base: str, title: str, body: str):
        return self.call("POST", f"/repos/{self.repo}/pulls",
                         body={"head": head, "base": base, "title": title, "body": body})

    def bot_identity(self, app_slug: str):
        """Name and noreply email GitHub attributes to the App's bot user."""
        user = self.call("GET", f"/users/{app_slug}%5Bbot%5D")
        name = f"{app_slug}[bot]"
        return name, f"{user['id']}+{name}@users.noreply.github.com"

    def app_slug(self, app_id: str, key_path: str) -> str:
        return self.call("GET", "/app", auth="Bearer " + app_jwt(app_id, key_path))["slug"]


_TRUST_FIELDS = (
    "lastEditedAt title body bodyText "
    "timelineItems(itemTypes:[LABELED_EVENT,RENAMED_TITLE_EVENT],last:50){nodes{"
    "... on LabeledEvent{createdAt label{name} actor{login}} "
    "... on RenamedTitleEvent{createdAt}}}"
)


def _graphql_repository(data):
    """Extract data.repository from a GraphQL response, surfacing errors when missing/null."""
    payload = data if isinstance(data, dict) else {}
    gql_data = payload.get("data")
    repo = gql_data.get("repository") if isinstance(gql_data, dict) else None
    if isinstance(repo, dict):
        return repo
    if payload.get("errors"):
        raise GitHubAPIError(
            f"GitHub POST /graphql -> errors: {str(payload['errors'])[:300]}",
            code="github_api_error",
        )
    return {}

HIDDEN = re.compile(r"<!--|<details\b|<summary\b|<[A-Za-z][^>]*\bhidden\b|\[[^\]]*\]:\s*\S", re.I)


def _hidden_markup(raw: str):
    """Refuse markdown that renders text a reader cannot see at a glance."""
    if HIDDEN.search(raw) or any(0xE0000 <= ord(c) <= 0xE007F or c in "\u200b\u200c\u200d\u2060\ufeff" for c in raw):
        return "body hides text (comments, collapsed blocks or invisible characters)"
    return None


def _edited_after(issue, nodes, labelled_at):
    """Fail closed: an edit or rename at or after the label time voids it."""
    if issue.get("lastEditedAt") and issue["lastEditedAt"] >= labelled_at:
        return "edited after it was labelled"
    if any("label" not in e and e.get("createdAt", "") >= labelled_at for e in nodes):
        return "retitled after it was labelled"
    return None


def pick_unclaimed(issues, claimed_label: str):
    out = []
    for issue in issues:
        if "pull_request" in issue:
            continue
        names = {lab["name"] for lab in issue.get("labels", [])}
        if claimed_label in names:
            continue
        out.append(issue)
    return out
