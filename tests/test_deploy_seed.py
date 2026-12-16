"""Offline unit tests for deploy/seed.py."""

import contextlib
import io
import os
import tempfile
import unittest
import unittest.mock

from deploy import seed
from lane import config


def _make_config(fixture_dir: str) -> config.Config:
    """Build a Config pointing at fixture_dir for offline seed tests."""
    return config.load(
        {
            "LANE_REPO": "example-owner/example-repo",
            "LANE_APP_ID": "42",
            "LANE_INSTALLATION_ID": "99",
            "LANE_KEY_PATH": os.path.join(fixture_dir, "app.pem"),
        }
    )


class DeploySeedTests(unittest.TestCase):
    """Tests for deploy.seed.main() with mocked GitHub API calls."""

    def test_creates_all_labels_and_issues_on_empty_repo(self):
        """Mint installation auth and create every starter label and issue."""
        with tempfile.TemporaryDirectory() as fixture_dir:
            cfg = _make_config(fixture_dir)
            fake_gh = unittest.mock.Mock()
            created_labels = []
            created_issues = []

            issues_path = f"/repos/{cfg.repo}/issues?state=open&per_page=100"

            def fake_call(method, path, body=None):
                if method == "GET" and path == f"/repos/{cfg.repo}/labels?per_page=100":
                    return []
                if method == "POST" and path == f"/repos/{cfg.repo}/labels":
                    created_labels.append(body)
                    return body
                if method == "GET" and path == issues_path:
                    return []
                if method == "POST" and path == f"/repos/{cfg.repo}/issues":
                    created_issues.append(body)
                    return {"number": len(created_issues)}
                raise AssertionError(f"unexpected GitHub API call: {method} {path}")

            fake_gh.call.side_effect = fake_call
            stdout = io.StringIO()

            with (
                unittest.mock.patch.object(seed.config, "load", return_value=cfg),
                unittest.mock.patch.object(
                    seed, "GitHub", return_value=fake_gh
                ) as mock_gh_cls,
                contextlib.redirect_stdout(stdout),
            ):
                seed.main()

            mock_gh_cls.assert_called_once_with(cfg.api, cfg.repo)
            fake_gh.mint.assert_called_once_with(
                cfg.app_id, cfg.installation_id, cfg.key_path
            )
            expected_labels = [
                {"name": name, "color": color, "description": desc}
                for name, (color, desc) in seed.LABELS.items()
            ]
            self.assertEqual(created_labels, expected_labels)

            expected_issues = [
                {"title": title, "body": body, "labels": ["size:XS"]}
                for title, body in seed.ISSUES
            ]
            self.assertEqual(created_issues, expected_issues)

            output = stdout.getvalue()
            for name in seed.LABELS:
                self.assertIn(f"label {name}", output)
            for idx, (title, _body) in enumerate(seed.ISSUES, start=1):
                self.assertIn(f"issue {idx} {title}", output)

    def test_skips_existing_labels_and_open_issues_idempotently(self):
        """Skip labels and open issues that already exist without POSTing."""
        with tempfile.TemporaryDirectory() as fixture_dir:
            cfg = _make_config(fixture_dir)
            fake_gh = unittest.mock.Mock()
            existing_labels = [{"name": name} for name in seed.LABELS]
            existing_issues = [{"title": title} for title, _body in seed.ISSUES]
            post_calls = []

            issues_path = f"/repos/{cfg.repo}/issues?state=open&per_page=100"

            def fake_call(method, path, body=None):
                if method == "GET" and path == f"/repos/{cfg.repo}/labels?per_page=100":
                    return existing_labels
                if method == "GET" and path == issues_path:
                    return existing_issues
                if method == "POST":
                    post_calls.append((path, body))
                    return {"number": 1}
                raise AssertionError(f"unexpected GitHub API call: {method} {path}")

            fake_gh.call.side_effect = fake_call
            stdout = io.StringIO()

            with (
                unittest.mock.patch.object(seed.config, "load", return_value=cfg),
                unittest.mock.patch.object(seed, "GitHub", return_value=fake_gh),
                contextlib.redirect_stdout(stdout),
            ):
                seed.main()

            fake_gh.mint.assert_called_once_with(
                cfg.app_id, cfg.installation_id, cfg.key_path
            )
            self.assertEqual(post_calls, [])
            self.assertEqual(stdout.getvalue(), "")

    def test_ignores_pull_requests_in_open_issues_listing(self):
        """Ignore pull requests in /issues?state=open when checking open titles."""
        with tempfile.TemporaryDirectory() as fixture_dir:
            cfg = _make_config(fixture_dir)
            fake_gh = unittest.mock.Mock()
            pr_title = seed.ISSUES[0][0]
            open_issue_title = seed.ISSUES[1][0]
            created_issues = []

            issues_path = f"/repos/{cfg.repo}/issues?state=open&per_page=100"

            def fake_call(method, path, body=None):
                if method == "GET" and path == f"/repos/{cfg.repo}/labels?per_page=100":
                    return [{"name": name} for name in seed.LABELS]
                if method == "GET" and path == issues_path:
                    return [
                        {
                            "title": pr_title,
                            "pull_request": {
                                "url": "https://api.github.com/repos/example-owner/example-repo/pulls/7"
                            },
                        },
                        {"title": open_issue_title},
                    ]
                if method == "POST" and path == f"/repos/{cfg.repo}/issues":
                    created_issues.append(body)
                    return {"number": 10 + len(created_issues)}
                raise AssertionError(f"unexpected GitHub API call: {method} {path}")

            fake_gh.call.side_effect = fake_call
            stdout = io.StringIO()

            with (
                unittest.mock.patch.object(seed.config, "load", return_value=cfg),
                unittest.mock.patch.object(seed, "GitHub", return_value=fake_gh),
                contextlib.redirect_stdout(stdout),
            ):
                seed.main()

            created_titles = [item["title"] for item in created_issues]
            expected_titles = [
                title for title, _body in seed.ISSUES if title != open_issue_title
            ]
            self.assertEqual(created_titles, expected_titles)
            for item in created_issues:
                self.assertEqual(item["labels"], ["size:XS"])


if __name__ == "__main__":
    unittest.main()
