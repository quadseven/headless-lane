"""Unit tests for lane.tick orchestration, locking, run_agent, and error recovery."""

import fcntl
import io
import json
import os
import pathlib
import subprocess
import tempfile
import time
import unittest
import unittest.mock

from lane import config, gitops, prbody, reasons, report, sandbox, status, tick
from lane.github import GitHub

PLAN = {
    "why": "double(x) added an extra 1 to every result.",
    "summary": ["remove stray + 1 in pkg/m.py", "add regression test in tests/test_m.py"],
    "acceptance": [
        "double(2) returns 4",
        "new test fails on base commit",
        "full unittest suite passes with the fix",
    ],
    "size": "XS",
    "out_of_scope": "Other arithmetic helpers.",
}


def _make_cfg(tmpdir: str, **overrides) -> config.Config:
    env = {
        "LANE_REPO": "owner/repo",
        "LANE_APP_ID": "1",
        "LANE_INSTALLATION_ID": "2",
        "LANE_WORKDIR": os.path.join(tmpdir, "work"),
        "LANE_SANDBOX": os.path.join(tmpdir, "sandbox"),
        "LANE_LOGIN_TEMPLATE": os.path.join(tmpdir, "login"),
        "LANE_TICK_SECRET_PATH": os.path.join(tmpdir, "tick-secret"),
        "LANE_CHECK_CMD": "python3 -P -m unittest discover -s tests -t .",
        "LANE_HEARTBEAT_SECONDS": "0",
    }
    env.update(overrides)
    return config.load(env)


def _init_bare_repo(tmpdir: str) -> str:
    """Create a local bare git repository with a buggy pkg/m.py on main."""
    bare = os.path.join(tmpdir, "remote.git")
    seed = os.path.join(tmpdir, "seed")
    os.makedirs(seed)

    def run_git(args, cwd):
        subprocess.run(
            ["git", "-c", "user.name=tester", "-c", "user.email=tester@example.com", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        )

    run_git(["init", "--bare", "--initial-branch=main", bare], tmpdir)
    run_git(["init", "--initial-branch=main"], seed)
    pathlib.Path(seed, "pkg").mkdir()
    pathlib.Path(seed, "tests").mkdir()
    pathlib.Path(seed, "pkg/__init__.py").write_text("", encoding="utf-8")
    pathlib.Path(seed, "tests/__init__.py").write_text("", encoding="utf-8")
    pathlib.Path(seed, "pkg/m.py").write_text(
        "def double(x):\n    return x + x + 1\n", encoding="utf-8"
    )
    run_git(["add", "-A"], seed)
    run_git(["commit", "-m", "initial commit"], seed)
    run_git(["remote", "add", "origin", bare], seed)
    run_git(["push", "origin", "main"], seed)
    return bare


class RunAgentTests(unittest.TestCase):
    def test_parses_json_result_and_runs_home_lifecycle(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            agent_dir = os.path.join(d, "agent")
            os.makedirs(agent_dir)
            issue = {"number": 7, "title": "Fix double<!-- hidden -->", "body": "Body\u200b text"}
            completed = subprocess.CompletedProcess(
                args=["claude"],
                returncode=0,
                stdout=json.dumps({"result": "agent final answer"}),
                stderr="",
            )

            with (
                unittest.mock.patch.object(tick, "rebuild_agent_home") as rebuild,
                unittest.mock.patch.object(tick, "keep_refreshed_login") as keep_login,
                unittest.mock.patch.object(tick, "wipe_agent_home") as wipe,
                unittest.mock.patch.object(
                    sandbox, "as_agent", return_value=completed
                ) as run_as,
            ):
                with unittest.mock.patch.object(
                    tick.deadline_mod.time, "monotonic", return_value=100.0
                ):
                    result = tick.run_agent(cfg, agent_dir, issue, timeout=60)

            self.assertEqual(result, "agent final answer")
            rebuild.assert_called_once_with(cfg, deadline=160.0)
            keep_login.assert_called_once_with(cfg)
            wipe.assert_called_once_with(cfg, deadline=160.0)
            run_as.assert_called_once()
            shell_cmd = run_as.call_args.args[1]
            self.assertIn("--disallowedTools", shell_cmd)
            prompt = run_as.call_args.kwargs["stdin"]
            self.assertIn("Fix double", prompt)
            self.assertNotIn("hidden", prompt)
            self.assertIn("Body text", prompt)

    def test_falls_back_to_raw_stdout_when_not_json_or_missing_result(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            issue = {"number": 8, "title": "Title", "body": "Body"}
            for raw in ("plain non-json output", json.dumps({"other": "value"})):
                with self.subTest(raw=raw):
                    completed = subprocess.CompletedProcess(
                        args=["claude"], returncode=0, stdout=raw, stderr=""
                    )
                    with unittest.mock.patch.object(
                        sandbox, "as_agent", return_value=completed
                    ):
                        self.assertEqual(tick.run_agent(cfg, d, issue, timeout=30), raw)

    def test_raises_rejected_on_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            issue = {"number": 9, "title": "Title", "body": "Body"}
            completed = subprocess.CompletedProcess(
                args=["claude"], returncode=2, stdout="", stderr="agent failed details"
            )
            stderr = io.StringIO()
            with (
                unittest.mock.patch.object(
                    sandbox, "as_agent", return_value=completed
                ),
                unittest.mock.patch.object(tick.sys, "stderr", stderr),
                self.assertRaises(tick.Rejected) as ctx,
            ):
                tick.run_agent(cfg, d, issue, timeout=30)

            self.assertEqual(ctx.exception.code, "agent_nonzero_exit")
            self.assertIn("agent exited 2", str(ctx.exception))
            self.assertIn("agent failed details", stderr.getvalue())


class TickOrchestrationTests(unittest.TestCase):
    def test_lock_contention_returns_busy_without_calling_github(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            os.makedirs(cfg.workdir, exist_ok=True)
            lock_path = os.path.join(cfg.workdir, ".tick.lock")
            stderr = io.StringIO()
            with open(lock_path, "w", encoding="utf-8") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    with (
                        unittest.mock.patch.object(tick, "GitHub") as gh_cls,
                        unittest.mock.patch.object(tick.sys, "stderr", stderr),
                    ):
                        self.assertEqual(tick.tick(cfg), "busy")
                    gh_cls.assert_not_called()
                finally:
                    fcntl.flock(held, fcntl.LOCK_UN)
            self.assertIn("another tick is running", stderr.getvalue())

    def test_empty_queue_returns_idle_and_prunes_stale_skips(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            status.record_skip(cfg.workdir, 99, "edited_after_label", "stale")
            gh = unittest.mock.Mock()
            gh.queue.return_value = []
            stderr = io.StringIO()

            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=gh),
                unittest.mock.patch.object(tick.sys, "stderr", stderr),
            ):
                self.assertEqual(tick.tick(cfg), "idle")

            persisted = status.load(cfg.workdir)
            self.assertFalse(persisted["busy"])
            self.assertEqual(persisted["last"]["outcome"], "idle")
            self.assertIsNone(persisted["last"]["reason_code"])
            self.assertEqual(persisted["reported_skips"], {})

    def test_untrusted_queue_returns_idle_and_records_skip_reason(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            gh = unittest.mock.Mock()
            gh.queue.return_value = [
                {"number": 5, "title": "First", "html_url": "https://example.com/5"},
                {"number": 6, "title": "Second", "html_url": "https://example.com/6"},
            ]
            gh.check_trust.side_effect = [
                ("labelled by outsider, who has no write access", None),
                ("edited after it was labelled", None),
            ]
            sent = []
            stderr = io.StringIO()

            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=gh),
                unittest.mock.patch.object(
                    report, "send", side_effect=lambda *a, **kw: sent.append(a) or True
                ),
                unittest.mock.patch.object(tick.sys, "stderr", stderr),
            ):
                self.assertEqual(tick.tick(cfg), "idle")

            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0][1], "skip")
            self.assertIn("untrusted_labeller", sent[0][2])
            self.assertIn("edited_after_label", sent[1][2])
            persisted = status.load(cfg.workdir)
            self.assertEqual(persisted["last"]["outcome"], "idle")
            self.assertEqual(persisted["last"]["issue_number"], 6)
            self.assertEqual(persisted["last"]["reason_code"], "edited_after_label")

    def test_single_pass_trust_check_skips_untrusted_and_works_trusted_issue(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            untrusted = {
                "number": 12,
                "title": "Edited",
                "html_url": "https://example.com/12",
            }
            trusted = {
                "number": 13,
                "title": "Raw title",
                "body": "Raw body",
                "html_url": "https://example.com/13",
            }
            gh = unittest.mock.Mock()
            gh.queue.return_value = [untrusted, trusted]
            gh.check_trust.side_effect = [
                ("edited after it was labelled", None),
                (None, {"title": "Verified title", "body": "Verified body"}),
            ]
            sent = []
            stderr = io.StringIO()

            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=gh),
                unittest.mock.patch.object(
                    tick, "work_one", return_value={"number": 102}
                ) as work_one,
                unittest.mock.patch.object(
                    report, "send", side_effect=lambda *a, **kw: sent.append(a) or True
                ),
                unittest.mock.patch.object(tick.sys, "stderr", stderr),
            ):
                self.assertEqual(tick.tick(cfg), "pr")

            gh.prefetch_trust_views.assert_called_once_with([12, 13])
            self.assertEqual(
                gh.check_trust.call_args_list,
                [
                    unittest.mock.call(12, cfg.label),
                    unittest.mock.call(13, cfg.label),
                ],
            )
            gh.call.assert_not_called()
            work_one.assert_called_once()
            passed_issue = work_one.call_args.args[2]
            self.assertEqual(passed_issue["number"], 13)
            self.assertEqual(passed_issue["title"], "Verified title")
            self.assertEqual(passed_issue["body"], "Verified body")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][1], "skip")
            self.assertIn("edited_after_label", sent[0][2])
            persisted = status.load(cfg.workdir)
            self.assertEqual(persisted["last"]["outcome"], "pr")
            self.assertEqual(persisted["last"]["issue_number"], 13)
            self.assertIsNone(persisted["last"]["reason_code"])

    def test_tick_succeeds_and_records_pr_outcome(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            issue = {"number": 15, "title": "Raw", "body": "Raw", "html_url": "https://example.com/15"}
            gh = unittest.mock.Mock()
            gh.queue.return_value = [issue]
            gh.check_trust.return_value = (
                None,
                {"title": "Visible title", "body": "Visible body"},
            )
            gh.call.return_value = issue

            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=gh),
                unittest.mock.patch.object(tick, "work_one", return_value={"number": 101}) as work_one,
            ):
                self.assertEqual(tick.tick(cfg), "pr")

            work_one.assert_called_once()
            passed_issue = work_one.call_args.args[2]
            self.assertEqual(passed_issue["title"], "Visible title")
            self.assertEqual(passed_issue["body"], "Visible body")
            persisted = status.load(cfg.workdir)
            self.assertFalse(persisted["busy"])
            self.assertEqual(persisted["last"]["outcome"], "pr")
            self.assertEqual(persisted["last"]["issue_number"], 15)
            self.assertIsNone(persisted["last"]["reason_code"])

    def test_error_recovery_maps_exceptions_to_safe_stopped_state(self):
        cases = (
            (
                "rejected_with_code",
                tick.Rejected("raw secret detail", code="missing_tests"),
                "missing_tests",
            ),
            (
                "timeout",
                subprocess.TimeoutExpired(["claude"], 900),
                "timeout",
            ),
            (
                "git_runtime_error",
                gitops.GitCommandError("fatal: SECRET_GIT_TOKEN"),
                "git_error",
            ),
            (
                "generic_runtime_error",
                RuntimeError("SECRET_RUNTIME_DETAIL"),
                "internal_error",
            ),
            (
                "invalid_plan_value_error",
                prbody.InvalidPlan("SECRET_PLAN_DETAIL", code="invalid_pr_plan"),
                "invalid_pr_plan",
            ),
            (
                "generic_value_error",
                ValueError("SECRET_VALUE_DETAIL"),
                "internal_error",
            ),
        )

        for name, exc, expected_code in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as d:
                cfg = _make_cfg(d)
                issue = {
                    "number": 21,
                    "title": "Bug",
                    "body": "Details",
                    "html_url": "https://example.com/21",
                }
                gh = unittest.mock.Mock()
                gh.queue.return_value = [issue]
                gh.check_trust.return_value = (
                    None,
                    {"title": "Bug", "body": "Details"},
                )
                gh.call.return_value = issue
                sent = []
                stderr = io.StringIO()

                with (
                    unittest.mock.patch.object(tick, "GitHub", return_value=gh),
                    unittest.mock.patch.object(tick, "work_one", side_effect=exc),
                    unittest.mock.patch.object(
                        report,
                        "send",
                        side_effect=lambda *a, _sent=sent, **kw: _sent.append(a) or True,
                    ),
                    unittest.mock.patch.object(tick.sys, "stderr", stderr),
                ):
                    result = tick.tick(cfg)

                self.assertEqual(result, "stopped")
                expected_summary = reasons.FAILURE_REASONS[expected_code]
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0][1], "error")
                self.assertIn(expected_code, sent[0][2])
                self.assertIn(expected_summary, sent[0][2])
                self.assertNotIn("SECRET_", sent[0][2])

                gh.comment.assert_called_once()
                comment_body = gh.comment.call_args.args[1]
                self.assertIn(expected_code, comment_body)
                self.assertIn(expected_summary, comment_body)
                self.assertNotIn("SECRET_", comment_body)

                persisted = status.load(cfg.workdir)
                self.assertFalse(persisted["busy"])
                self.assertEqual(persisted["last"]["outcome"], "stopped")
                self.assertEqual(persisted["last"]["issue_number"], 21)
                self.assertEqual(persisted["last"]["reason_code"], expected_code)
                self.assertEqual(persisted["last"]["reason_summary"], expected_summary)

    def test_error_recovery_suppresses_comment_failure(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            issue = {"number": 22, "title": "Bug", "body": "Details", "html_url": "https://example.com/22"}
            gh = unittest.mock.Mock()
            gh.queue.return_value = [issue]
            gh.check_trust.return_value = (
                None,
                {"title": "Bug", "body": "Details"},
            )
            gh.call.return_value = issue
            gh.comment.side_effect = RuntimeError("github unreachable")
            stderr = io.StringIO()

            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=gh),
                unittest.mock.patch.object(
                    tick, "work_one", side_effect=tick.Rejected("bad", code="missing_tests")
                ),
                unittest.mock.patch.object(report, "send", return_value=True),
                unittest.mock.patch.object(tick.sys, "stderr", stderr),
            ):
                self.assertEqual(tick.tick(cfg), "stopped")

            persisted = status.load(cfg.workdir)
            self.assertEqual(persisted["last"]["outcome"], "stopped")
            self.assertEqual(persisted["last"]["reason_code"], "missing_tests")

    def test_uncaught_exception_persists_crashed_and_reraises(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            gh = unittest.mock.Mock()
            gh.mint.side_effect = KeyError("unexpected")

            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=gh),
                self.assertRaises(KeyError),
            ):
                tick.tick(cfg)

            persisted = status.load(cfg.workdir)
            self.assertFalse(persisted["busy"])
            self.assertEqual(persisted["last"]["outcome"], "crashed")
            self.assertEqual(persisted["last"]["reason_code"], "internal_error")


class WorkOneOrchestrationTests(unittest.TestCase):
    def _redirect_git(self, bare_repo: str):
        real_git = tick.git
        remote_url = "https://github.com/owner/repo.git"

        def local_git(
            args, cwd, token="", check=True, ident=None, timeout=None, deadline=None
        ):
            rewritten = [bare_repo if a == remote_url else a for a in args]
            return real_git(
                rewritten,
                cwd,
                token="",
                check=check,
                ident=ident,
                timeout=timeout,
                deadline=deadline,
            )

        return local_git

    def _make_gh(self):
        gh = unittest.mock.Mock()
        gh.token = "test-install-token"  # noqa: S105
        gh.default_branch.return_value = "main"
        gh.app_slug.return_value = "headless-lane"
        gh.bot_identity.return_value = ("headless-lane[bot]", "bot@example.com")
        gh.open_pr.return_value = {"number": 55, "html_url": "https://example.com/owner/repo/pull/55"}
        return gh

    def _apply_valid_fix(self, _cfg, agent_dir, _issue, _timeout):
        pathlib.Path(agent_dir, "tests/test_m.py").write_text(
            "import unittest\nfrom pkg.m import double\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_double(self):\n"
            "        self.assertEqual(double(2), 4)\n",
            encoding="utf-8",
        )
        pathlib.Path(agent_dir, "pkg/m.py").write_text(
            "def double(x):\n    return x + x\n", encoding="utf-8"
        )
        return "Done.\n\n" + json.dumps(PLAN)

    def test_work_one_orchestrates_claim_red_green_commit_push_and_pr(self):
        with tempfile.TemporaryDirectory() as d:
            bare = _init_bare_repo(d)
            cfg = _make_cfg(d)
            gh = self._make_gh()
            issue = {
                "number": 31,
                "title": "Fix double(x) off-by-one",
                "body": "double(2) returns 5 instead of 4.",
                "html_url": "https://example.com/owner/repo/issues/31",
            }
            sent = []

            with (
                unittest.mock.patch.object(tick, "git", side_effect=self._redirect_git(bare)),
                unittest.mock.patch.object(tick, "run_agent", side_effect=self._apply_valid_fix),
                unittest.mock.patch.object(
                    report, "send", side_effect=lambda *a, **kw: sent.append(a) or True
                ),
            ):
                pr = tick.work_one(cfg, gh, issue, deadline=time.monotonic() + 300)

            self.assertEqual(pr["number"], 55)
            gh.claim.assert_called_once()
            gh.mint.assert_called_once_with(cfg.app_id, cfg.installation_id, cfg.key_path)
            gh.open_pr.assert_called_once()
            branch, base, title, body = gh.open_pr.call_args.args
            self.assertEqual(branch, "lane/issue-31")
            self.assertEqual(base, "main")
            self.assertEqual(title, "Fix double(x) off-by-one")
            self.assertIn("Refs #31", body)
            gh.comment.assert_called_once_with(
                31, "Pull request opened: https://example.com/owner/repo/pull/55"
            )

            # Verify branch was pushed to the local bare repo with expected commit trailer.
            log = subprocess.run(
                ["git", "--git-dir", bare, "log", "-1", "--format=%B", "refs/heads/lane/issue-31"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            self.assertIn("Fix double(x) off-by-one", log)
            self.assertIn("Refs #31", log)

            kinds = [call[1] for call in sent]
            self.assertEqual(kinds, ["claim", "heartbeat", "red", "green", "pr"])

    def test_work_one_rejects_missing_pr_plan(self):
        with tempfile.TemporaryDirectory() as d:
            bare = _init_bare_repo(d)
            cfg = _make_cfg(d)
            gh = self._make_gh()
            issue = {
                "number": 32,
                "title": "Fix double(x)",
                "body": "Details",
                "html_url": "https://example.com/owner/repo/issues/32",
            }

            def fix_without_plan(c, agent_dir, iss, timeout):
                self._apply_valid_fix(c, agent_dir, iss, timeout)
                return "Done, no JSON plan here."

            with (
                unittest.mock.patch.object(tick, "git", side_effect=self._redirect_git(bare)),
                unittest.mock.patch.object(tick, "run_agent", side_effect=fix_without_plan),
                unittest.mock.patch.object(report, "send", return_value=True),
                self.assertRaises(tick.Rejected) as ctx,
            ):
                tick.work_one(cfg, gh, issue, deadline=time.monotonic() + 300)

            self.assertEqual(ctx.exception.code, "missing_pr_plan")
            gh.open_pr.assert_not_called()

    def test_work_one_rejects_changeset_drift(self):
        with tempfile.TemporaryDirectory() as d:
            bare = _init_bare_repo(d)
            cfg = _make_cfg(d)
            gh = self._make_gh()
            issue = {
                "number": 33,
                "title": "Fix double(x)",
                "body": "Details",
                "html_url": "https://example.com/owner/repo/issues/33",
            }

            with (
                unittest.mock.patch.object(tick, "git", side_effect=self._redirect_git(bare)),
                unittest.mock.patch.object(tick, "run_agent", side_effect=self._apply_valid_fix),
                unittest.mock.patch.object(tick, "changed_files", return_value=["unexpected.py"]),
                unittest.mock.patch.object(report, "send", return_value=True),
                self.assertRaises(tick.Rejected) as ctx,
            ):
                tick.work_one(cfg, gh, issue, deadline=time.monotonic() + 300)

            self.assertEqual(ctx.exception.code, "changeset_drifted")
            gh.open_pr.assert_not_called()


class TickBoundaryTests(unittest.TestCase):
    """Verify legacy backwards-compatibility re-exports are retired on lane.tick."""

    def test_tick_does_not_expose_retired_reexports(self):
        """The 7 retired legacy re-export symbols are absent on lane.tick."""
        retired = (
            "FORBIDDEN_PREFIXES",
            "_UNITTEST_SUMMARY",
            "_validate_green_result",
            "_validate_red_result",
            "parse_unittest_result",
            "GitCommandError",
            "SOCK",
        )
        for name in retired:
            with self.subTest(symbol=name):
                self.assertFalse(hasattr(tick, name))


class TickErrorHandling(unittest.TestCase):
    def test_tick_catches_os_error_and_comments_on_claimed_issue(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = config.load({
                "LANE_REPO": "o/r",
                "LANE_APP_ID": "1",
                "LANE_INSTALLATION_ID": "2",
                "LANE_WORKDIR": d,
                "LANE_SANDBOX": os.path.join(d, "sandbox"),
            })
            issue = {"number": 42, "title": "Fix bug", "body": "Details",
                     "html_url": "https://example.com/o/r/issues/42"}
            gh = unittest.mock.Mock()
            gh.queue.return_value = [issue]
            gh.check_trust.return_value = (
                None,
                {"title": issue["title"], "body": issue["body"]},
            )
            gh.call.return_value = issue

            stderr = io.StringIO()
            with unittest.mock.patch.object(tick, "GitHub", return_value=gh), \
                    unittest.mock.patch.object(tick, "work_one",
                                               side_effect=FileNotFoundError("tests/test_old.py")), \
                    unittest.mock.patch.object(tick.report, "send") as send, \
                    unittest.mock.patch.object(tick.sys, "stderr", stderr):
                result = tick.tick(cfg)

            self.assertEqual(result, "stopped")
            expected_summary = reasons.FAILURE_REASONS["internal_error"]
            gh.comment.assert_called_once_with(
                42,
                f"headless-lane stopped without opening a pull request (internal_error): {expected_summary}"
                "\n\nRemove the `lane:claimed` label to let the lane try again.",
            )
            send.assert_called_once_with(
                cfg.report_url,
                "error",
                f"#42: stopped (internal_error): {expected_summary}",
                cfg.repo,
            )
            persisted = status.load(d)
            self.assertEqual(persisted["last"]["outcome"], "stopped")
            self.assertEqual(persisted["last"]["issue_number"], 42)
            self.assertEqual(persisted["last"]["reason_code"], "internal_error")
            self.assertIn("stopped on #42: FileNotFoundError('tests/test_old.py')", stderr.getvalue())


class TickDispatch(unittest.TestCase):
    def _run_tick(self, queue_issues, trust_views, perms):
        calls = []
        worked = []

        def fake_call(self_gh, method, path, body=None, auth=""):
            calls.append((method, path))
            if path.startswith("/app/installations/"):
                return {"token": "tok"}
            if path.startswith("/repos/o/r/issues?"):
                return queue_issues
            if path == "/graphql":
                repo = {}
                import re
                for alias, num_str in re.findall(r"(i\d+): issue\(number: (\d+)\)", body["query"]):
                    repo[alias] = trust_views.get(int(num_str))
                return {"data": {"repository": repo}}
            if "/collaborators/" in path:
                actor = path.split("/collaborators/")[1].split("/")[0]
                return {"permission": perms[actor]}
            raise AssertionError(f"unexpected GitHub call: {method} {path}")

        with tempfile.TemporaryDirectory() as d:
            cfg = config.load({
                "LANE_REPO": "o/r",
                "LANE_APP_ID": "1",
                "LANE_INSTALLATION_ID": "2",
                "LANE_WORKDIR": d,
            })
            with unittest.mock.patch.object(GitHub, "call", fake_call), \
                    unittest.mock.patch.object(GitHub, "mint", lambda self_gh, *a: setattr(self_gh, "token", "tok")), \
                    unittest.mock.patch.object(tick, "hold", lambda *a, **k: unittest.mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *e: None)), \
                    unittest.mock.patch.object(tick, "work_one", side_effect=lambda c, g, iss, dl: worked.append(iss)):
                result = tick.tick(cfg)
        return result, calls, worked

    def test_tick_batches_trust_views_drops_recheck_and_passes_visible_text(self):
        queue_issues = [{
            "number": 7,
            "html_url": "https://github.com/o/r/issues/7",
            "title": "Raw REST title",
            "body": "Raw REST body",
            "labels": [{"name": "lane:sprite"}],
        }]
        trust_views = {
            7: {
                "lastEditedAt": None,
                "title": "Verified GraphQL title",
                "body": "Verified raw body",
                "bodyText": "Verified rendered body",
                "timelineItems": {"nodes": [{
                    "createdAt": "2026-11-29T10:00:00Z",
                    "label": {"name": "lane:sprite"},
                    "actor": {"login": "maintainer"},
                }]},
            }
        }
        result, calls, worked = self._run_tick(queue_issues, trust_views, {"maintainer": "write"})
        self.assertEqual(result, "pr")
        self.assertEqual(len(worked), 1)
        self.assertEqual(worked[0]["number"], 7)
        self.assertEqual(worked[0]["html_url"], "https://github.com/o/r/issues/7")
        self.assertEqual(worked[0]["title"], "Verified GraphQL title")
        self.assertEqual(worked[0]["body"], "Verified rendered body")
        # Depth 1: 1 queue GET + 1 batched GraphQL + 1 collaborator permission GET = 3 calls.
        self.assertEqual(len(calls), 3)
        self.assertFalse(any(p == "/repos/o/r/issues/7" for _, p in calls))

    def test_tick_depth_20_uses_chunked_graphql_and_cached_permissions(self):
        actors = ["reader_a", "reader_b", "maintainer"]
        queue_issues = [
            {
                "number": n,
                "html_url": f"https://github.com/o/r/issues/{n}",
                "title": f"Issue {n}",
                "body": f"Body {n}",
                "labels": [{"name": "lane:sprite"}],
            }
            for n in range(1, 21)
        ]
        trust_views = {}
        for n in range(1, 21):
            actor = "maintainer" if n == 20 else actors[(n - 1) % 2]
            trust_views[n] = {
                "lastEditedAt": None,
                "title": f"Verified {n}",
                "body": f"Body {n}",
                "bodyText": f"Rendered {n}",
                "timelineItems": {"nodes": [{
                    "createdAt": "2026-11-29T10:00:00Z",
                    "label": {"name": "lane:sprite"},
                    "actor": {"login": actor},
                }]},
            }
        perms = {"reader_a": "read", "reader_b": "read", "maintainer": "write"}
        result, calls, worked = self._run_tick(queue_issues, trust_views, perms)
        self.assertEqual(result, "pr")
        self.assertEqual(worked[0]["number"], 20)
        self.assertEqual(worked[0]["title"], "Verified 20")
        self.assertEqual(worked[0]["body"], "Rendered 20")
        # Depth 20 with 3 unique labellers: 1 queue + 2 GraphQL chunks + 3 permission GETs = 6 calls.
        self.assertEqual(len(calls), 6)
        self.assertEqual(sum(1 for _, p in calls if p == "/graphql"), 2)
        self.assertEqual(sum(1 for _, p in calls if "/collaborators/" in p), 3)


class EvaluateCandidateTests(unittest.TestCase):
    """Direct unit tests for tick._evaluate_candidate."""

    def test_valid_rendered_payload_returns_new_dict_without_mutating_input(self):
        """Verified candidate returns a copy with rendered title/body and no skip."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            candidate = {
                "number": 10,
                "title": "Raw title",
                "body": "Raw body",
                "html_url": "https://example.com/owner/repo/issues/10",
            }
            snapshot = dict(candidate)
            gh = unittest.mock.Mock()
            gh.check_trust.return_value = (
                None,
                {"title": "Rendered title", "body": "Rendered body"},
            )

            eligible, why_not = tick._evaluate_candidate(cfg, gh, candidate)

        gh.check_trust.assert_called_once_with(10, cfg.label)
        self.assertIsNone(why_not)
        self.assertIsNot(eligible, candidate)
        self.assertEqual(
            eligible,
            {
                "number": 10,
                "title": "Rendered title",
                "body": "Rendered body",
                "html_url": "https://example.com/owner/repo/issues/10",
            },
        )
        self.assertEqual(candidate, snapshot)

    def test_rejected_candidate_returns_none_and_reason(self):
        """Candidate failing check_trust returns (None, why_not)."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            candidate = {"number": 11, "title": "Raw", "body": "Body"}
            gh = unittest.mock.Mock()
            gh.check_trust.return_value = ("edited after it was labelled", None)

            eligible, why_not = tick._evaluate_candidate(cfg, gh, candidate)

        gh.check_trust.assert_called_once_with(11, cfg.label)
        self.assertIsNone(eligible)
        self.assertEqual(why_not, "edited after it was labelled")

    def test_missing_or_invalid_rendered_payload_returns_skip_reason(self):
        """Malformed rendered payloads return the missing rendered title/body reason."""
        bad_payloads = (
            ("none", None),
            ("non_dict_str", "not a dict"),
            ("non_dict_list", ["title", "body"]),
            ("missing_title", {"body": "Rendered body"}),
            ("non_str_title", {"title": 123, "body": "Rendered body"}),
            ("none_title", {"title": None, "body": "Rendered body"}),
            ("missing_body", {"title": "Rendered title"}),
            ("non_str_body", {"title": "Rendered title", "body": 456}),
            ("none_body", {"title": "Rendered title", "body": None}),
        )
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            candidate = {"number": 12, "title": "Raw", "body": "Raw"}
            for label, payload in bad_payloads:
                with self.subTest(case=label):
                    gh = unittest.mock.Mock()
                    gh.check_trust.return_value = (None, payload)

                    eligible, why_not = tick._evaluate_candidate(cfg, gh, candidate)

                    gh.check_trust.assert_called_once_with(12, cfg.label)
                    self.assertIsNone(eligible)
                    self.assertEqual(
                        why_not, "verified issue missing rendered title/body"
                    )


if __name__ == "__main__":
    unittest.main()
