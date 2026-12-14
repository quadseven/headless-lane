"""Mocked stdlib unit tests for GitHub API methods in lane/github.py."""

import io
import json
import unittest
import unittest.mock

from lane import github


def _make_opener(responses):
    """Build a recording opener stub returning queued JSON responses."""
    recorded = []
    queue = iter(responses)

    def opener(req, timeout=None):
        raw_body = req.data.decode("utf-8") if req.data is not None else None
        recorded.append(
            {
                "method": req.get_method(),
                "url": req.full_url,
                "headers": dict(req.header_items()),
                "body": json.loads(raw_body) if raw_body is not None else None,
                "timeout": timeout,
            }
        )
        payload = next(queue)
        raw = b"" if payload is None else json.dumps(payload).encode("utf-8")
        return io.BytesIO(raw)

    return opener, recorded


class GitHubMethodsTests(unittest.TestCase):
    """Tests for GitHub API write, metadata, and identity methods."""

    def test_mint_exchanges_app_jwt_and_updates_client_auth(self):
        """mint signs an App JWT, posts access_tokens, and stores the value."""
        opener, calls = _make_opener([{"token": "inst-auth-42"}])
        gh = github.GitHub("https://api.example.com", "owner/repo", opener=opener)

        with unittest.mock.patch.object(
            github, "app_jwt", return_value="hdr.claims.sig"
        ) as mock_jwt:
            minted = gh.mint("101", "202", "/var/lib/app.pem")

        mock_jwt.assert_called_once_with("101", "/var/lib/app.pem")
        self.assertEqual(minted, "inst-auth-42")
        self.assertEqual(gh.token, "inst-auth-42")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "POST")
        self.assertEqual(
            calls[0]["url"],
            "https://api.example.com/app/installations/202/access_tokens",
        )
        self.assertEqual(calls[0]["body"], {})
        self.assertEqual(
            calls[0]["headers"]["Authorization"], "Bearer hdr.claims.sig"
        )

    def test_claim_adds_label_and_posts_comment(self):
        """claim applies the claimed label and posts a note on the issue."""
        opener, calls = _make_opener([[{"name": "lane:claimed"}], {"id": 9}])
        gh = github.GitHub(
            "https://api.example.com", "owner/repo", "inst-val", opener=opener
        )

        gh.claim(17, "lane:claimed", "Claimed by headless-lane.")

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["method"], "POST")
        self.assertEqual(
            calls[0]["url"],
            "https://api.example.com/repos/owner/repo/issues/17/labels",
        )
        self.assertEqual(calls[0]["body"], {"labels": ["lane:claimed"]})
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer inst-val")

        self.assertEqual(calls[1]["method"], "POST")
        self.assertEqual(
            calls[1]["url"],
            "https://api.example.com/repos/owner/repo/issues/17/comments",
        )
        self.assertEqual(calls[1]["body"], {"body": "Claimed by headless-lane."})
        self.assertEqual(calls[1]["headers"]["Authorization"], "Bearer inst-val")

    def test_comment_posts_issue_comment(self):
        """comment posts a markdown body to the issue comments endpoint."""
        opener, calls = _make_opener([{"id": 11}])
        gh = github.GitHub(
            "https://api.example.com", "owner/repo", "inst-val", opener=opener
        )

        gh.comment(23, "Pull request opened: https://example.com/pr/1")

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "POST")
        self.assertEqual(
            calls[0]["url"],
            "https://api.example.com/repos/owner/repo/issues/23/comments",
        )
        self.assertEqual(
            calls[0]["body"],
            {"body": "Pull request opened: https://example.com/pr/1"},
        )

    def test_default_branch_returns_repository_default_branch(self):
        """default_branch fetches repository metadata and returns default_branch."""
        opener, calls = _make_opener([{"default_branch": "main"}])
        gh = github.GitHub(
            "https://api.example.com", "owner/repo", "inst-val", opener=opener
        )

        branch = gh.default_branch()

        self.assertEqual(branch, "main")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "GET")
        self.assertEqual(calls[0]["url"], "https://api.example.com/repos/owner/repo")

    def test_open_pr_posts_pull_request_payload(self):
        """open_pr sends head, base, title, and body to /pulls and returns the PR."""
        expected = {"number": 55, "html_url": "https://example.com/owner/repo/pull/55"}
        opener, calls = _make_opener([expected])
        gh = github.GitHub(
            "https://api.example.com", "owner/repo", "inst-val", opener=opener
        )

        pr = gh.open_pr("lane/issue-5", "main", "Fix gravy", "Refs #5")

        self.assertEqual(pr, expected)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "POST")
        self.assertEqual(
            calls[0]["url"], "https://api.example.com/repos/owner/repo/pulls"
        )
        self.assertEqual(
            calls[0]["body"],
            {
                "head": "lane/issue-5",
                "base": "main",
                "title": "Fix gravy",
                "body": "Refs #5",
            },
        )

    def test_bot_identity_fetches_bot_user_and_formats_noreply_email(self):
        """bot_identity queries /users/<slug>%5Bbot%5D for git author identity."""
        opener, calls = _make_opener([{"id": 98765}])
        gh = github.GitHub(
            "https://api.example.com", "owner/repo", "inst-val", opener=opener
        )

        name, email = gh.bot_identity("headless-lane")

        self.assertEqual(name, "headless-lane[bot]")
        self.assertEqual(
            email, "98765+headless-lane[bot]@users.noreply.github.com"
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "GET")
        self.assertEqual(
            calls[0]["url"],
            "https://api.example.com/users/headless-lane%5Bbot%5D",
        )

    def test_app_slug_fetches_app_metadata_with_app_jwt(self):
        """app_slug authenticates with app_jwt and returns the app slug."""
        opener, calls = _make_opener([{"slug": "headless-lane"}])
        gh = github.GitHub("https://api.example.com", "owner/repo", opener=opener)

        with unittest.mock.patch.object(
            github, "app_jwt", return_value="hdr.app.sig"
        ) as mock_jwt:
            slug = gh.app_slug("101", "/var/lib/app.pem")

        mock_jwt.assert_called_once_with("101", "/var/lib/app.pem")
        self.assertEqual(slug, "headless-lane")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "GET")
        self.assertEqual(calls[0]["url"], "https://api.example.com/app")
        self.assertEqual(
            calls[0]["headers"]["Authorization"], "Bearer hdr.app.sig"
        )


if __name__ == "__main__":
    unittest.main()
