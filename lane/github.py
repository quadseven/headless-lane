"""The lane's own GitHub identity: a GitHub App installed on one repository.

The App key never leaves the lane's persistent volume. Each tick mints a
one-hour installation token, scoped by GitHub to the installed repository.
"""

import base64
import http.client
import json
import subprocess
import time
import urllib.parse
import urllib.request

from . import http_pool as _http_pool
from .http_pool import (
    _IDLE_TTL,
    _POOL,
    _SAFE_RETRY_METHODS,
    _SSL_CONTEXT,
    _TIMEOUT,
    _close_conn,  # noqa: F401 - re-exported for backwards compatibility
    _is_gzip_encoded,  # noqa: F401 - re-exported for backwards compatibility
    _opener_request,
    _response_closes,  # noqa: F401 - re-exported for backwards compatibility
    _uses_https_proxy,
)
from .sanitize import HIDDEN  # noqa: F401 - re-exported for backwards compatibility
from .sanitize import hidden_markup as _hidden_markup


def _pool_map() -> dict:
    return _http_pool._pool_map(pool=_POOL)


def _evict_conn(key: tuple[str, int], conn=None) -> None:
    _http_pool._evict_conn(key, conn, pool=_POOL)


def _close_thread_pool() -> None:
    _http_pool._close_thread_pool(pool=_POOL)


def _make_https_connection(
    host: str, port: int, timeout: float
) -> http.client.HTTPSConnection:
    return _http_pool._make_https_connection(host, port, timeout, context=_SSL_CONTEXT)


def _acquire_conn(host: str, port: int, timeout: float):
    return _http_pool._acquire_conn(
        host,
        port,
        timeout,
        idle_ttl=_IDLE_TTL,
        make_conn=_make_https_connection,
        pool=_POOL,
    )


def _pooled_https_request(
    method: str,
    parsed,
    headers: dict[str, str],
    data: bytes | None,
    timeout: float | None = None,
) -> tuple[int, bytes]:
    return _http_pool._pooled_https_request(
        method,
        parsed,
        headers,
        data,
        timeout=_TIMEOUT if timeout is None else timeout,
        pool=_POOL,
        idle_ttl=_IDLE_TTL,
        safe_retry_methods=_SAFE_RETRY_METHODS,
        acquire_conn=_acquire_conn,
        evict_conn=_evict_conn,
    )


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
