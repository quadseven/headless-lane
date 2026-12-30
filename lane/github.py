"""The lane's own GitHub identity: a GitHub App installed on one repository.

The App key never leaves the lane's persistent volume. Each tick mints a
one-hour installation token, scoped by GitHub to the installed repository.
"""

import base64
import json
import subprocess
import time
import urllib.parse
import urllib.request

from . import deadline as deadline_mod
from . import http_pool, sanitize, trust
from .errors import GitHubAPIError, GitHubRequestError

_OPENSSL_TIMEOUT = 10


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(
    app_id: str, key_path: str, now=None, *, timeout: float = _OPENSSL_TIMEOUT
) -> str:
    """An RS256 JWT for the App, signed with openssl (no third-party crypto)."""
    now = int(time.time() if now is None else now)
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64url(
        json.dumps({"iat": now - 60, "exp": now + 540, "iss": app_id}).encode()
    )
    signing_input = (header + "." + claims).encode()
    sig = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", key_path, "-binary"],
        input=signing_input,
        capture_output=True,
        check=True,
        timeout=timeout,
    ).stdout
    return header + "." + claims + "." + _b64url(sig)


class GitHub:
    def __init__(
        self,
        api: str,
        repo: str,
        token: str = "",
        opener=None,
        deadline: float | None = None,
    ):
        self.api = api.rstrip("/")
        self.repo = repo
        self.token = token
        self._opener = opener
        self._open = opener or urllib.request.urlopen
        self.deadline = deadline
        self._permissions = {}
        self._trust_views = {}
        self.visible = None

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

        timeout = deadline_mod.require_budget(
            self.deadline, http_pool._TIMEOUT, f"GitHub {method}"
        )
        if self._opener is not None or http_pool._uses_https_proxy(parsed):
            open_fn = (
                self._opener if self._opener is not None else urllib.request.urlopen
            )
            status_code, raw = http_pool._opener_request(
                open_fn, url, method, headers, data, timeout=timeout
            )
        else:
            status_code, raw = http_pool._pooled_https_request(
                method, parsed, headers, data, timeout=timeout
            )

        if status_code >= 400:
            detail = raw.decode(errors="replace")[:300]
            raise GitHubAPIError(f"GitHub {method} {path} -> {status_code}: {detail}") from None
        if 300 <= status_code < 400:
            return None
        return json.loads(raw) if raw else None

    def _app_jwt(self, app_id: str, key_path: str) -> str:
        if self.deadline is None:
            return app_jwt(app_id, key_path)
        jwt_timeout = deadline_mod.require_budget(
            self.deadline, _OPENSSL_TIMEOUT, "openssl"
        )
        return app_jwt(app_id, key_path, timeout=jwt_timeout)

    def mint(self, app_id: str, installation_id: str, key_path: str) -> str:
        jwt = self._app_jwt(app_id, key_path)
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

    def check_trust(
        self, number: int, label: str
    ) -> tuple[str | None, dict[str, str] | None]:
        """Return ``(reason, visible)`` from the issue trust-gate evaluation.

        Anyone can open an issue on a public repository; only someone with
        write access can label it. An edit after labelling voids the label.
        Returns ``(None, {"title": ..., "body": ...})`` when verified, or
        ``(reason, None)`` when rejected.
        """
        if number in self._trust_views:
            issue = self._trust_views.pop(number)
        else:
            issue = self._trust_view(number)
        return trust.evaluate_trust(
            issue,
            label,
            self._labeller_reason,
            hidden_markup=sanitize.hidden_markup,
            edited_after_fn=trust.edited_after,
        )

    def untrusted_reason(self, number: int, label: str):
        """Compatibility wrapper around ``check_trust`` returning only ``reason``.

        On success, ``self.visible`` holds GitHub's rendered title and body.
        """
        reason, visible = self.check_trust(number, label)
        if reason is None:
            self.visible = visible
        return reason

    def prefetch_trust_views(self, numbers):
        """Batch up to 10 validated issue trust views per GraphQL call."""
        batches = trust.build_batch_queries(numbers, fields=trust.TRUST_FIELDS)
        if not batches:
            return
        owner, name = self.repo.split("/")
        for query, aliases in batches:
            data = self.call(
                "POST",
                "/graphql",
                body={"query": query, "variables": {"o": owner, "n": name}},
            )
            repo = trust.graphql_repository(data)
            for alias, num in aliases:
                self._trust_views[num] = repo.get(alias)

    def _trust_view(self, number: int):
        owner, name = self.repo.split("/")
        query = trust.build_single_query(fields=trust.TRUST_FIELDS)
        data = self.call(
            "POST",
            "/graphql",
            body={"query": query, "variables": {"o": owner, "n": name, "i": number}},
        )
        return trust.graphql_repository(data).get("issue")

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
        jwt = self._app_jwt(app_id, key_path)
        return self.call("GET", "/app", auth="Bearer " + jwt)["slug"]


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
