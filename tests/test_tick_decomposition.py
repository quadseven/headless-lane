"""Focused stdlib unittest coverage for decomposed helpers in lane/tick.py."""

import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
import unittest.mock

from lane import config, deadline, prbody, reasons, sandbox, status, tick, tree

VALID_PLAN = {
    "why": "Decompose oversized orchestration functions into focused helpers.",
    "summary": ["extract phase helpers from tick and work_one"],
    "acceptance": [
        "each helper has a single responsibility",
        "existing monkeypatch targets remain intact",
        "all existing and new unit tests pass",
    ],
    "size": "S",
    "out_of_scope": "Other modules under lane/.",
}


def _make_cfg(workdir: str, **extra):
    env = {
        "LANE_REPO": "o/r",
        "LANE_APP_ID": "1",
        "LANE_INSTALLATION_ID": "2",
        "LANE_WORKDIR": workdir,
        "LANE_SANDBOX": os.path.join(workdir, "sandbox"),
        "LANE_LOGIN_TEMPLATE": os.path.join(workdir, "login-template"),
        "LANE_TICK_SECRET_PATH": os.path.join(workdir, "tick-secret"),
        "LANE_HEARTBEAT_SECONDS": "0",
    }
    env.update(extra)
    return config.load(env)


class WorkOneHelpers(unittest.TestCase):
    def test_time_left_uses_monotonic_clock_with_zero_floor(self):
        """_time_left returns monotonic seconds remaining and clamps expired to 0."""
        with unittest.mock.patch.object(deadline.time, "monotonic", return_value=1000.0):
            self.assertAlmostEqual(tick._time_left(1120.7), 120.7)
            self.assertEqual(tick._time_left(1010.0), 10.0)
            self.assertEqual(tick._time_left(900.0), 0.0)

    def test_claim_issue_updates_status_claims_and_reports(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            gh = unittest.mock.Mock()
            issue = {
                "number": 14,
                "title": "Fix gravy ratio",
                "html_url": "https://example.com/o/r/issues/14",
            }
            with unittest.mock.patch.object(tick.report, "send") as send:
                tick._claim_issue(cfg, gh, issue)

            gh.claim.assert_called_once()
            self.assertEqual(gh.claim.call_args.args[0], 14)
            self.assertEqual(gh.claim.call_args.args[1], cfg.claimed_label)
            send.assert_called_once_with(
                cfg.report_url,
                "claim",
                "claimed #14 Fix gravy ratio https://example.com/o/r/issues/14",
                cfg.repo,
            )
            state = status.load(d)
            self.assertEqual(state["active"]["issue_number"], 14)
            self.assertEqual(state["active"]["stage"], "claiming")

    def test_prepare_workspace_clones_branches_and_copies_sandbox(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, LANE_AGENT_USER="lane-agent")
            gh = unittest.mock.Mock()
            gh.default_branch.return_value = "main"
            gh.token = "tok"

            with (
                unittest.mock.patch.object(tick, "git") as mock_git,
                unittest.mock.patch.object(tree, "tree_copy") as mock_copy,
                unittest.mock.patch.object(tick.subprocess, "run") as mock_run,
            ):
                work, agent_dir, base, remote, branch = tick._prepare_workspace(cfg, gh, 21)

            self.assertEqual(work, os.path.join(d, "issue-21"))
            self.assertEqual(agent_dir, os.path.join(cfg.sandbox, "issue-21"))
            self.assertEqual(base, "main")
            self.assertEqual(remote, "https://github.com/o/r.git")
            self.assertEqual(branch, "lane/issue-21")
            self.assertEqual(mock_git.call_count, 2)
            self.assertEqual(
                mock_git.call_args_list[0].args[0],
                ["clone", "--quiet", "--depth", "50", "--branch", "main", remote, work],
            )
            self.assertEqual(
                mock_git.call_args_list[1].args[0],
                ["switch", "-c", "lane/issue-21"],
            )
            mock_copy.assert_called_once_with(work, agent_dir)
            mock_run.assert_called_once_with(
                ["chown", "-R", "lane-agent", agent_dir],
                check=True,
                timeout=tick._CHOWN_TIMEOUT,
            )
            self.assertEqual(status.load(d)["active"]["stage"], "cloning")

    def test_run_agent_phase_reports_heartbeat_and_uses_remaining_time(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            agent_dir = os.path.join(d, "agent-dir")
            issue = {"number": 8, "title": "Title", "body": "Body"}
            entered = []

            @contextlib.contextmanager
            def fake_heartbeat(c, num):
                entered.append((c, num))
                yield None

            with unittest.mock.patch.object(tick, "heartbeat", side_effect=fake_heartbeat), \
                    unittest.mock.patch.object(tick, "run_agent", return_value="agent output") as mock_run, \
                    unittest.mock.patch.object(tick.report, "send") as send, \
                    unittest.mock.patch.object(deadline.time, "monotonic", return_value=100.0):
                out = tick._run_agent_phase(cfg, agent_dir, issue, deadline=250.0)

            self.assertEqual(out, "agent output")
            self.assertEqual(entered, [(cfg, 8)])
            mock_run.assert_called_once_with(cfg, agent_dir, issue, 150)
            send.assert_called_once_with(
                cfg.report_url,
                "heartbeat",
                "#8: agent is writing the failing test",
                cfg.repo,
            )
            self.assertEqual(status.load(d)["active"]["stage"], "agent")

    def test_verify_and_build_pr_body_happy_path(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            work = os.path.join(d, "issue-3")
            agent_dir = os.path.join(cfg.sandbox, "issue-3")
            snap = work + ".snap"
            os.makedirs(agent_dir)
            os.makedirs(os.path.join(snap, "kitchen"))
            os.makedirs(os.path.join(snap, "tests"))
            pathlib.Path(snap, "kitchen/a.py").write_bytes(b"x = 1\n")
            pathlib.Path(snap, "tests/test_a.py").write_bytes(b"pass\n")

            plan_text = "Done.\n" + json.dumps(VALID_PLAN)
            with (
                unittest.mock.patch.object(
                    tree,
                    "snapshot",
                    return_value=(["kitchen/a.py", "tests/test_a.py"], []),
                ),
                unittest.mock.patch.object(
                    sandbox, "prove_red_green"
                ) as mock_prove,
                unittest.mock.patch.object(tree, "sync_back") as mock_sync,
                unittest.mock.patch.object(
                    tick,
                    "changed_files",
                    return_value=["tests/test_a.py", "kitchen/a.py"],
                ),
                unittest.mock.patch.object(tick.report, "send") as send,
                unittest.mock.patch.object(
                    deadline.time, "monotonic", return_value=100.0
                ),
            ):
                body = tick._verify_and_build_pr_body(
                    cfg, 3, work, agent_dir, plan_text, deadline=600.0
                )

            self.assertFalse(os.path.exists(agent_dir))
            mock_prove.assert_called_once_with(
                cfg,
                work,
                snap,
                ["kitchen/a.py", "tests/test_a.py"],
                [],
                ["tests/test_a.py"],
                tick._CHECK_PHASE_TIMEOUT,
                deadline=600.0,
            )
            mock_sync.assert_called_once_with(snap, work, ["kitchen/a.py", "tests/test_a.py"], [])
            self.assertEqual([call.args[1] for call in send.call_args_list], ["red", "green"])
            self.assertIn("Refs #3", body)
            self.assertEqual(status.load(d)["active"]["stage"], "verifying")

    def test_verify_and_build_pr_body_rejects_drift_missing_plan_and_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            work = os.path.join(d, "issue-4")
            agent_dir = os.path.join(cfg.sandbox, "issue-4")
            snap = work + ".snap"
            os.makedirs(os.path.join(snap, "kitchen"))
            os.makedirs(os.path.join(snap, "tests"))
            pathlib.Path(snap, "kitchen/a.py").write_bytes(b"x = 1\n")
            pathlib.Path(snap, "tests/test_a.py").write_bytes(b"pass\n")

            # 1. Changeset drift
            with (
                unittest.mock.patch.object(
                    tree,
                    "snapshot",
                    return_value=(["kitchen/a.py", "tests/test_a.py"], []),
                ),
                unittest.mock.patch.object(sandbox, "prove_red_green"),
                unittest.mock.patch.object(tree, "sync_back"),
                unittest.mock.patch.object(
                    tick, "changed_files", return_value=["kitchen/a.py"]
                ),
                unittest.mock.patch.object(tick.report, "send"),
            ):
                with self.assertRaises(tick.Rejected) as ctx:
                    tick._verify_and_build_pr_body(
                        cfg, 4, work, agent_dir, json.dumps(VALID_PLAN), deadline=600.0
                    )
            self.assertEqual(ctx.exception.code, "changeset_drifted")

            # 2. Missing PR plan
            with (
                unittest.mock.patch.object(
                    tree,
                    "snapshot",
                    return_value=(["kitchen/a.py", "tests/test_a.py"], []),
                ),
                unittest.mock.patch.object(sandbox, "prove_red_green"),
                unittest.mock.patch.object(tree, "sync_back"),
                unittest.mock.patch.object(
                    tick,
                    "changed_files",
                    return_value=["kitchen/a.py", "tests/test_a.py"],
                ),
                unittest.mock.patch.object(tick.report, "send"),
            ):
                with self.assertRaises(tick.Rejected) as ctx:
                    tick._verify_and_build_pr_body(
                        cfg, 4, work, agent_dir, "no json here", deadline=600.0
                    )
            self.assertEqual(ctx.exception.code, "missing_pr_plan")

            # 3. Secret in changed file
            pathlib.Path(snap, "kitchen/a.py").write_bytes(b"tok = 'sk-ant-1234567890'\n")
            with (
                unittest.mock.patch.object(
                    tree,
                    "snapshot",
                    return_value=(["kitchen/a.py", "tests/test_a.py"], []),
                ),
                unittest.mock.patch.object(sandbox, "prove_red_green"),
                unittest.mock.patch.object(tree, "sync_back"),
                unittest.mock.patch.object(
                    tick,
                    "changed_files",
                    return_value=["kitchen/a.py", "tests/test_a.py"],
                ),
                unittest.mock.patch.object(tick.report, "send"),
            ):
                with self.assertRaises(tick.Rejected) as ctx:
                    tick._verify_and_build_pr_body(
                        cfg, 4, work, agent_dir, json.dumps(VALID_PLAN), deadline=600.0
                    )
            self.assertEqual(ctx.exception.code, "secret_detected")

    def test_publish_pull_request_happy_path_and_closing_keyword_rejection(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            work = os.path.join(d, "work")
            gh = unittest.mock.Mock()
            gh.token = "fresh-tok"
            gh.app_slug.return_value = "headless-lane"
            gh.bot_identity.return_value = ("headless-lane[bot]", "bot@example.com")
            gh.open_pr.return_value = {
                "number": 99,
                "html_url": "https://example.com/o/r/pull/99",
            }
            issue = {"number": 5, "title": "Round thaw days up"}

            with unittest.mock.patch.object(tick, "git") as mock_git, \
                    unittest.mock.patch.object(tick.report, "send") as send:
                pr = tick._publish_pull_request(
                    cfg, gh, issue, work, "main", "https://github.com/o/r.git", "lane/issue-5", "BODY"
                )

            self.assertEqual(pr["number"], 99)
            gh.mint.assert_called_once_with(cfg.app_id, cfg.installation_id, cfg.key_path)
            gh.open_pr.assert_called_once_with("lane/issue-5", "main", "Round thaw days up", "BODY")
            gh.comment.assert_called_once_with(5, "Pull request opened: https://example.com/o/r/pull/99")
            send.assert_called_once_with(
                cfg.report_url,
                "pr",
                "#5: opened PR #99 <https://example.com/o/r/pull/99>",
                cfg.repo,
            )
            self.assertEqual(mock_git.call_count, 3)
            self.assertEqual(status.load(d)["active"]["stage"], "opening_pr")

            # Closing keyword in title after neutralization is rejected before commit/push
            with unittest.mock.patch.object(tick, "git") as mock_git, \
                    unittest.mock.patch.object(prbody, "neutral", side_effect=lambda s: s):
                with self.assertRaises(tick.Rejected) as ctx:
                    tick._publish_pull_request(
                        cfg,
                        gh,
                        {"number": 5, "title": "Fixes #5"},
                        work,
                        "main",
                        "https://github.com/o/r.git",
                        "lane/issue-5",
                        "BODY",
                    )
            self.assertEqual(ctx.exception.code, "title_closing_keyword")
            mock_git.assert_called_once_with(["add", "--all"], work, deadline=None)

    def test_work_one_orchestrates_all_phases_in_order(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            gh = unittest.mock.Mock()
            issue = {"number": 12, "title": "Fix pie", "html_url": "https://example.com/12"}
            order = []

            def rec(name, result=None):
                def _fn(*args, **kwargs):
                    order.append(name)
                    return result
                return _fn

            with unittest.mock.patch.object(tick, "_claim_issue", side_effect=rec("claim")), \
                    unittest.mock.patch.object(
                        tick,
                        "_prepare_workspace",
                        side_effect=rec("prepare", ("/w", "/a", "main", "https://r", "lane/issue-12")),
                    ), unittest.mock.patch.object(
                        tick, "_run_agent_phase", side_effect=rec("agent", "plan-text")
                    ), unittest.mock.patch.object(
                        tick, "_verify_and_build_pr_body", side_effect=rec("verify", "pr-body")
                    ), unittest.mock.patch.object(
                        tick, "_publish_pull_request", side_effect=rec("publish", {"number": 77})
                    ):
                pr = tick.work_one(cfg, gh, issue, deadline=9999.0)

            self.assertEqual(pr, {"number": 77})
            self.assertEqual(order, ["claim", "prepare", "agent", "verify", "publish"])

    def _seed_workspace_dirs(self, base_dir: str, cfg, issue_number: int):
        """Create temporary work, agent_dir, and snap directories with sample files."""
        work = os.path.join(base_dir, f"issue-{issue_number}")
        agent_dir = os.path.join(cfg.sandbox, f"issue-{issue_number}")
        snap = work + ".snap"
        os.makedirs(os.path.join(work, "kitchen"))
        os.makedirs(os.path.join(agent_dir, "kitchen"))
        os.makedirs(os.path.join(snap, "kitchen"))
        os.makedirs(os.path.join(snap, "tests"))
        pathlib.Path(work, "kitchen/a.py").write_bytes(b"x = 0\n")
        pathlib.Path(agent_dir, "kitchen/a.py").write_bytes(b"x = 1\n")
        pathlib.Path(snap, "kitchen/a.py").write_bytes(b"x = 1\n")
        pathlib.Path(snap, "tests/test_a.py").write_bytes(b"pass\n")
        return work, agent_dir, snap

    def test_verify_and_build_pr_body_cleans_agent_dir_when_snapshot_raises(self):
        """_verify_and_build_pr_body removes agent_dir even if snapshot() raises."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            work, agent_dir, _snap = self._seed_workspace_dirs(d, cfg, 41)
            err = RuntimeError("snapshot failed")

            with (
                unittest.mock.patch.object(tree, "snapshot", side_effect=err),
                self.assertRaises(RuntimeError) as ctx,
            ):
                tick._verify_and_build_pr_body(
                    cfg, 41, work, agent_dir, json.dumps(VALID_PLAN), deadline=600.0
                )

            self.assertIs(ctx.exception, err)
            self.assertFalse(os.path.exists(agent_dir))

    def test_render_pr_body_renders_valid_json_plan(self):
        """_render_pr_body parses the trailing JSON object and renders the PR body."""
        issue_number = 15
        plan_text = "Completed changes.\n" + json.dumps(VALID_PLAN)
        body = tick._render_pr_body(issue_number, plan_text)
        self.assertEqual(body, prbody.render(issue_number, VALID_PLAN))

    def test_render_pr_body_rejects_missing_plan(self):
        """_render_pr_body raises Rejected with missing_pr_plan when no JSON exists."""
        with self.assertRaises(tick.Rejected) as ctx:
            tick._render_pr_body(15, "no json plan in output")
        self.assertEqual(ctx.exception.code, "missing_pr_plan")
        self.assertEqual(str(ctx.exception), "agent gave no PR plan")

    def test_snapshot_and_prove_changes_happy_path_returns_changed(self):
        """_snapshot_and_prove_changes verifies red/green, syncs, and returns files."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            work, agent_dir, snap = self._seed_workspace_dirs(d, cfg, 51)
            expected_changed = ["kitchen/a.py", "tests/test_a.py"]

            with (
                unittest.mock.patch.object(
                    tree,
                    "snapshot",
                    return_value=(expected_changed, []),
                ) as mock_snap,
                unittest.mock.patch.object(
                    sandbox, "prove_red_green"
                ) as mock_prove,
                unittest.mock.patch.object(tree, "sync_back") as mock_sync,
                unittest.mock.patch.object(
                    tick,
                    "changed_files",
                    return_value=["tests/test_a.py", "kitchen/a.py"],
                ),
                unittest.mock.patch.object(tick.report, "send") as mock_send,
                unittest.mock.patch.object(
                    deadline.time, "monotonic", return_value=100.0
                ),
            ):
                changed = tick._snapshot_and_prove_changes(
                    cfg, 51, work, agent_dir, snap, deadline=600.0
                )

            self.assertEqual(changed, expected_changed)
            self.assertFalse(os.path.exists(agent_dir))
            mock_snap.assert_called_once_with(agent_dir, work, snap, deadline=600.0)
            mock_prove.assert_called_once_with(
                cfg,
                work,
                snap,
                expected_changed,
                [],
                ["tests/test_a.py"],
                tick._CHECK_PHASE_TIMEOUT,
                deadline=600.0,
            )
            mock_sync.assert_called_once_with(snap, work, expected_changed, [])
            self.assertEqual(
                [call.args[1] for call in mock_send.call_args_list],
                ["red", "green"],
            )

    def test_snapshot_and_prove_changes_cleans_agent_dir_on_snapshot_failure(self):
        """_snapshot_and_prove_changes removes agent_dir even when snapshot fails."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            work, agent_dir, snap = self._seed_workspace_dirs(d, cfg, 52)
            err = RuntimeError("snapshot failed")

            with (
                unittest.mock.patch.object(tree, "snapshot", side_effect=err),
                self.assertRaises(RuntimeError) as ctx,
            ):
                tick._snapshot_and_prove_changes(
                    cfg, 52, work, agent_dir, snap, deadline=600.0
                )

            self.assertIs(ctx.exception, err)
            self.assertFalse(os.path.exists(agent_dir))

    def test_snapshot_and_prove_changes_rejects_changeset_drift(self):
        """_snapshot_and_prove_changes raises Rejected on post-sync drift."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            work, agent_dir, snap = self._seed_workspace_dirs(d, cfg, 53)

            with (
                unittest.mock.patch.object(
                    tree,
                    "snapshot",
                    return_value=(["kitchen/a.py", "tests/test_a.py"], []),
                ),
                unittest.mock.patch.object(sandbox, "prove_red_green"),
                unittest.mock.patch.object(tree, "sync_back"),
                unittest.mock.patch.object(
                    tick, "changed_files", return_value=["kitchen/a.py"]
                ),
                unittest.mock.patch.object(tick.report, "send"),
                self.assertRaises(tick.Rejected) as ctx,
            ):
                tick._snapshot_and_prove_changes(
                    cfg, 53, work, agent_dir, snap, deadline=600.0
                )

            self.assertEqual(ctx.exception.code, "changeset_drifted")
            self.assertEqual(
                str(ctx.exception),
                "the change set moved between the check and the commit",
            )
            self.assertFalse(os.path.exists(agent_dir))

    def test_prepare_workspace_cleans_partial_dirs_on_failure(self):
        """_prepare_workspace removes work and agent_dir if preparation fails."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, LANE_AGENT_USER="lane-agent")
            gh = unittest.mock.Mock()
            gh.default_branch.return_value = "main"
            work = os.path.join(d, "issue-42")
            agent_dir = os.path.join(cfg.sandbox, "issue-42")
            err = OSError("chown failed")

            def fake_git(args, cwd, **_kwargs):
                """Simulate clone creating the work directory."""
                if args and args[0] == "clone":
                    os.makedirs(work, exist_ok=True)
                    pathlib.Path(work, "sample.txt").write_bytes(b"data\n")

            def fake_copy(_src, dst):
                """Simulate tree_copy creating the agent directory."""
                os.makedirs(dst, exist_ok=True)
                pathlib.Path(dst, "sample.txt").write_bytes(b"data\n")

            with (
                unittest.mock.patch.object(tick, "git", side_effect=fake_git),
                unittest.mock.patch.object(tree, "tree_copy", side_effect=fake_copy),
                unittest.mock.patch.object(
                    tick.subprocess, "run", side_effect=err
                ),
                self.assertRaises(OSError) as ctx,
            ):
                tick._prepare_workspace(cfg, gh, 42)

            self.assertIs(ctx.exception, err)
            self.assertFalse(os.path.exists(work))
            self.assertFalse(os.path.exists(agent_dir))

    def test_work_one_cleans_workspace_dirs_on_success(self):
        """work_one removes agent_dir, work, and snap on normal completion."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            gh = unittest.mock.Mock()
            issue = {
                "number": 43,
                "title": "Clean dirs",
                "html_url": "https://example.com/43",
            }
            work, agent_dir, snap = self._seed_workspace_dirs(d, cfg, 43)
            prep = (work, agent_dir, "main", "https://r", "lane/issue-43")
            expected_pr = {"number": 88}

            with (
                unittest.mock.patch.object(tick, "_claim_issue"),
                unittest.mock.patch.object(
                    tick, "_prepare_workspace", return_value=prep
                ),
                unittest.mock.patch.object(
                    tick, "_run_agent_phase", return_value=json.dumps(VALID_PLAN)
                ),
                unittest.mock.patch.object(
                    tick, "_verify_and_build_pr_body", return_value="pr-body"
                ),
                unittest.mock.patch.object(
                    tick, "_publish_pull_request", return_value=expected_pr
                ),
            ):
                pr = tick.work_one(cfg, gh, issue, deadline=9999.0)

            self.assertEqual(pr, expected_pr)
            self.assertFalse(os.path.exists(agent_dir))
            self.assertFalse(os.path.exists(work))
            self.assertFalse(os.path.exists(snap))

    def test_work_one_cleans_workspace_dirs_on_phase_failures(self):
        """work_one removes agent_dir, work, and snap when any phase raises."""
        failure_cases = (
            ("_run_agent_phase", RuntimeError("agent phase failed")),
            ("snapshot", OSError("snapshot failed")),
            (
                "prove_red_green",
                tick.Rejected("red/green failed", code="missing_tests"),
            ),
            ("_publish_pull_request", RuntimeError("publish failed")),
        )

        for target, err in failure_cases:
            with (
                self.subTest(failing_target=target),
                tempfile.TemporaryDirectory() as d,
            ):
                cfg = _make_cfg(d)
                gh = unittest.mock.Mock()
                issue = {
                    "number": 44,
                    "title": "Clean on failure",
                    "html_url": "https://example.com/44",
                }
                work, agent_dir, snap = self._seed_workspace_dirs(d, cfg, 44)
                prep = (work, agent_dir, "main", "https://r", "lane/issue-44")
                changed = ["kitchen/a.py", "tests/test_a.py"]

                patches = {
                    "_run_agent_phase": {"return_value": json.dumps(VALID_PLAN)},
                    "snapshot": {"return_value": (changed, [])},
                    "prove_red_green": {"return_value": None},
                    "_publish_pull_request": {"return_value": {"number": 89}},
                }
                patches[target] = {"side_effect": err}

                with (
                    unittest.mock.patch.object(tick, "_claim_issue"),
                    unittest.mock.patch.object(
                        tick, "_prepare_workspace", return_value=prep
                    ),
                    unittest.mock.patch.object(
                        tick, "_run_agent_phase", **patches["_run_agent_phase"]
                    ),
                    unittest.mock.patch.object(tree, "snapshot", **patches["snapshot"]),
                    unittest.mock.patch.object(
                        sandbox, "prove_red_green", **patches["prove_red_green"]
                    ),
                    unittest.mock.patch.object(tree, "sync_back"),
                    unittest.mock.patch.object(
                        tick, "changed_files", return_value=changed
                    ),
                    unittest.mock.patch.object(tick.report, "send"),
                    unittest.mock.patch.object(
                        tick,
                        "_publish_pull_request",
                        **patches["_publish_pull_request"],
                    ),
                    self.assertRaises(type(err)) as ctx,
                ):
                    tick.work_one(cfg, gh, issue, deadline=9999.0)

                self.assertIs(ctx.exception, err)
                self.assertFalse(os.path.exists(agent_dir))
                self.assertFalse(os.path.exists(work))
                self.assertFalse(os.path.exists(snap))


class TickHelpers(unittest.TestCase):
    def test_acquire_tick_lock_succeeds_and_returns_none_when_contended(self):
        with tempfile.TemporaryDirectory() as d:
            lock = tick._acquire_tick_lock(d)
            self.assertIsNotNone(lock)
            try:
                stderr = io.StringIO()
                with unittest.mock.patch.object(tick.sys, "stderr", stderr):
                    second = tick._acquire_tick_lock(d)
                self.assertIsNone(second)
                self.assertIn("another tick is running; skipping", stderr.getvalue())
            finally:
                lock.close()

            # After release, acquiring again succeeds
            lock2 = tick._acquire_tick_lock(d)
            self.assertIsNotNone(lock2)
            lock2.close()

    def test_select_eligible_issue_chunks_skips_and_clears_previous_skip(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            # Pre-seed an older skip for issue 12 so we verify clear_skip removes it
            status.record_skip(
                d, 12, "edited_after_label", reasons.SKIP_REASONS["edited_after_label"]
            )
            queue = [{"number": n} for n in range(1, 13)]
            gh = unittest.mock.Mock()
            gh.check_trust.side_effect = [
                ("edited after it was labelled", None)
                if n < 12
                else (None, {"title": "Verified 12", "body": "Verified body 12"})
                for n in range(1, 13)
            ]

            with unittest.mock.patch.object(tick.report, "send"), \
                    unittest.mock.patch.object(tick.sys, "stderr", io.StringIO()):
                issue, skipped, last_skip = tick._select_eligible_issue(cfg, gh, queue)

            self.assertEqual(
                issue,
                {"number": 12, "title": "Verified 12", "body": "Verified body 12"},
            )
            self.assertEqual(skipped, set(range(1, 12)))
            self.assertEqual(last_skip[0], 11)
            self.assertEqual(last_skip[1], "edited_after_label")
            self.assertEqual(
                [call.args[0] for call in gh.prefetch_trust_views.call_args_list],
                [list(range(1, 11)), [11, 12]],
            )
            self.assertNotIn("12", status.load(d)["reported_skips"])

    def test_select_eligible_issue_returns_none_when_all_untrusted(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            queue = [{"number": 1}, {"number": 2}]
            gh = unittest.mock.Mock()
            gh.check_trust.side_effect = [
                ("no label event", None),
                ("retitled after it was labelled", None),
            ]

            with unittest.mock.patch.object(tick.report, "send"), \
                    unittest.mock.patch.object(tick.sys, "stderr", io.StringIO()):
                issue, skipped, last_skip = tick._select_eligible_issue(cfg, gh, queue)

            self.assertIsNone(issue)
            self.assertEqual(skipped, {1, 2})
            self.assertEqual(last_skip[0], 2)
            self.assertEqual(last_skip[1], "retitled_after_label")

    def test_finish_idle_tick_handles_empty_and_skipped_queues(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            status.record_skip(
                d, 99, "no_label_event", reasons.SKIP_REASONS["no_label_event"]
            )
            stderr = io.StringIO()
            with unittest.mock.patch.object(tick.sys, "stderr", stderr):
                out = tick._finish_idle_tick(
                    cfg, set(), (None, None, None), "queue empty; back to sleep"
                )
            self.assertEqual(out, "idle")
            state = status.load(d)
            self.assertEqual(state["reported_skips"], {})
            self.assertEqual(state["last"]["outcome"], "idle")
            self.assertIsNone(state["last"]["reason_code"])
            self.assertIn("queue empty; back to sleep", stderr.getvalue())

            status.record_skip(
                d, 7, "no_label_event", reasons.SKIP_REASONS["no_label_event"]
            )
            status.record_skip(
                d, 8, "edited_after_label", reasons.SKIP_REASONS["edited_after_label"]
            )
            with unittest.mock.patch.object(tick.sys, "stderr", io.StringIO()):
                out2 = tick._finish_idle_tick(
                    cfg,
                    {7},
                    (7, "no_label_event", reasons.SKIP_REASONS["no_label_event"]),
                    "no trusted issue in the queue; back to sleep",
                )
            self.assertEqual(out2, "idle")
            state2 = status.load(d)
            self.assertEqual(set(state2["reported_skips"].keys()), {"7"})
            self.assertEqual(state2["last"]["issue_number"], 7)
            self.assertEqual(state2["last"]["reason_code"], "no_label_event")

    def test_record_stopped_issue_suppresses_comment_failure_and_persists_status(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            gh = unittest.mock.Mock()
            gh.comment.side_effect = RuntimeError("github down")
            err = tick.Rejected("no tests", code="missing_tests")

            with unittest.mock.patch.object(tick.report, "send") as send, \
                    unittest.mock.patch.object(tick.sys, "stderr", io.StringIO()):
                out = tick._record_stopped_issue(cfg, gh, 33, err)

            self.assertEqual(out, "stopped")
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1], "error")
            self.assertIn("missing_tests", send.call_args.args[2])
            state = status.load(d)
            self.assertEqual(state["last"]["outcome"], "stopped")
            self.assertEqual(state["last"]["issue_number"], 33)
            self.assertEqual(state["last"]["reason_code"], "missing_tests")

    def test_record_crashed_tick_persists_and_suppresses_oserror(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            tick._record_crashed_tick(cfg, 44, RuntimeError("boom"))
            state = status.load(d)
            self.assertEqual(state["last"]["outcome"], "crashed")
            self.assertEqual(state["last"]["issue_number"], 44)
            self.assertEqual(state["last"]["reason_code"], "internal_error")

            with unittest.mock.patch.object(
                tick.status_mod, "finish_tick", side_effect=OSError("disk full")
            ):
                # Must not raise
                tick._record_crashed_tick(cfg, 44, RuntimeError("boom"))

    def test_tick_returns_busy_when_locked_and_records_crash_on_unhandled_error(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            lock = tick._acquire_tick_lock(d)
            try:
                with unittest.mock.patch.object(tick.sys, "stderr", io.StringIO()):
                    self.assertEqual(tick.tick(cfg), "busy")
            finally:
                lock.close()

            fake_gh = unittest.mock.Mock()
            fake_gh.mint.side_effect = KeyError("unexpected")
            with unittest.mock.patch.object(tick, "GitHub", return_value=fake_gh):
                with self.assertRaises(KeyError):
                    tick.tick(cfg)
            state = status.load(d)
            self.assertEqual(state["last"]["outcome"], "crashed")
            self.assertIsNone(state["last"]["issue_number"])
            self.assertEqual(state["last"]["reason_code"], "internal_error")

    def test_select_eligible_issue_uses_check_trust_without_visible_attr(self):
        """_select_eligible_issue consumes check_trust without reading gh.visible."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            queue = [
                {"number": 1, "title": "Raw 1", "body": "Raw body 1"},
                {"number": 2, "title": "Raw 2", "body": "Raw body 2"},
            ]

            class _StubGitHub:
                """Minimal stub exposing only prefetch_trust_views and check_trust."""

                def __init__(self):
                    """Record calls made during selection."""
                    self.prefetched = []
                    self.checked = []

                def prefetch_trust_views(self, numbers):
                    """Record prefetched issue numbers."""
                    self.prefetched.append(list(numbers))

                def check_trust(self, number, label):
                    """Reject #1 and return rendered text for #2."""
                    self.checked.append((number, label))
                    if number == 1:
                        return "edited after it was labelled", None
                    return None, {"title": "Verified 2", "body": "Verified body 2"}

            gh = _StubGitHub()
            with (
                unittest.mock.patch.object(tick.report, "send"),
                unittest.mock.patch.object(tick.sys, "stderr", io.StringIO()),
            ):
                issue, skipped, last_skip = tick._select_eligible_issue(cfg, gh, queue)

            self.assertEqual(gh.prefetched, [[1, 2]])
            self.assertEqual(gh.checked, [(1, cfg.label), (2, cfg.label)])
            self.assertEqual(
                issue,
                {"number": 2, "title": "Verified 2", "body": "Verified body 2"},
            )
            self.assertEqual(skipped, {1})
            self.assertEqual(last_skip[0], 1)

    def test_tick_passes_verified_text_from_check_trust_without_gh_visible(self):
        """tick() passes verified title and body from check_trust, not gh.visible."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            raw_issue = {
                "number": 18,
                "title": "Raw title",
                "body": "Raw body",
                "html_url": "https://example.com/o/r/issues/18",
            }

            class _StubGitHub:
                """Minimal stub with check_trust and no visible attribute."""

                def mint(self, app_id, installation_id, key_path):
                    """No-op mint."""
                    return "minted"

                def queue(self, label, claimed_label):
                    """Return a single queued issue."""
                    return [raw_issue]

                def prefetch_trust_views(self, numbers):
                    """No-op prefetch."""

                def check_trust(self, number, label):
                    """Return explicit verified rendered text."""
                    return None, {
                        "title": "GraphQL title",
                        "body": "GraphQL body",
                    }

            stub_gh = _StubGitHub()
            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=stub_gh),
                unittest.mock.patch.object(
                    tick, "work_one", return_value={"number": 201}
                ) as work_one,
            ):
                outcome = tick.tick(cfg)

            self.assertEqual(outcome, "pr")
            work_one.assert_called_once()
            passed_issue = work_one.call_args.args[2]
            self.assertEqual(passed_issue["number"], 18)
            self.assertEqual(passed_issue["title"], "GraphQL title")
            self.assertEqual(passed_issue["body"], "GraphQL body")
            self.assertFalse(hasattr(stub_gh, "visible"))

    def test_tick_fails_closed_when_check_trust_returns_none_rendered(self):
        """tick() fails closed and never calls work_one when rendered is None."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            raw_issue = {
                "number": 19,
                "title": "Raw untrusted title",
                "body": "Raw untrusted body",
                "html_url": "https://example.com/o/r/issues/19",
            }
            gh = unittest.mock.Mock()
            gh.queue.return_value = [raw_issue]
            gh.check_trust.return_value = (None, None)

            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=gh),
                unittest.mock.patch.object(tick, "work_one") as work_one,
                unittest.mock.patch.object(tick.report, "send"),
                unittest.mock.patch.object(tick.sys, "stderr", io.StringIO()),
            ):
                outcome = tick.tick(cfg)

            self.assertEqual(outcome, "idle")
            work_one.assert_not_called()
            state = status.load(d)
            self.assertEqual(state["last"]["outcome"], "idle")
            self.assertEqual(state["last"]["issue_number"], 19)
            self.assertEqual(state["last"]["reason_code"], "untrusted_issue")


if __name__ == "__main__":
    unittest.main()
