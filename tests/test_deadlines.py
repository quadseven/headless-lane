"""Offline unit tests for monotonic deadlines and bounded subprocess timeouts."""

import fcntl
import io
import os
import pathlib
import subprocess
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.parse
from unittest import mock

from lane import (
    config,
    deadline,
    github,
    gitops,
    http_pool,
    reasons,
    report,
    sandbox,
    sprite,
    status,
    tick,
)
from lane.errors import Rejected


def _make_cfg(tmpdir: str, **overrides) -> config.Config:
    """Build a minimal Config rooted in tmpdir."""
    env = {
        "LANE_REPO": "owner/repo",
        "LANE_APP_ID": "1",
        "LANE_INSTALLATION_ID": "2",
        "LANE_WORKDIR": os.path.join(tmpdir, "work"),
        "LANE_SANDBOX": os.path.join(tmpdir, "sandbox"),
        "LANE_LOGIN_TEMPLATE": os.path.join(tmpdir, "login"),
        "LANE_TICK_SECRET_PATH": os.path.join(tmpdir, "tick-key"),
        "LANE_HEARTBEAT_SECONDS": "0",
    }
    env.update(overrides)
    return config.load(env)


def _unittest_summary(ran: int, outcome: str) -> str:
    """Build a minimal unittest stderr footer."""
    unit = "test" if ran == 1 else "tests"
    return f"{'-' * 70}\nRan {ran} {unit} in 0.001s\n\n{outcome}\n"


class DeadlineHelperTests(unittest.TestCase):
    """Verify monotonic deadline creation, remaining time, and budget checks."""

    def test_make_deadline_and_remaining_use_monotonic_without_floor(self):
        """make_deadline and remaining use time.monotonic with a zero floor."""
        with mock.patch.object(deadline.time, "monotonic", return_value=500.0):
            dl = deadline.make_deadline(900)
            self.assertEqual(dl, 1400.0)
            self.assertEqual(deadline.remaining(512.5), 12.5)
            self.assertEqual(deadline.remaining(500.0), 0.0)
            self.assertEqual(deadline.remaining(420.0), 0.0)

    def test_require_budget_caps_remaining_and_rejects_expired(self):
        """require_budget returns min(cap, remaining) and raises timeout if expired."""
        self.assertEqual(deadline.require_budget(None, 30, "op"), 30)
        with mock.patch.object(deadline.time, "monotonic", return_value=100.0):
            self.assertEqual(deadline.require_budget(150.0, 30, "op"), 30)
            self.assertEqual(deadline.require_budget(112.0, 30, "op"), 12.0)
            self.assertEqual(deadline.require_budget(112.0, operation="op"), 12.0)
            with self.assertRaises(Rejected) as ctx:
                deadline.require_budget(100.0, 30, "git push")
        self.assertEqual(ctx.exception.code, "timeout")
        self.assertEqual(
            reasons.classify_error(ctx.exception),
            ("timeout", reasons.FAILURE_REASONS["timeout"]),
        )


class SubprocessTimeoutTests(unittest.TestCase):
    """Verify explicit bounded timeouts on git, openssl, and HTTP calls."""

    def test_git_passes_bounded_timeout_and_propagates_timeout_expired(self):
        """git() sets default/deadline-capped timeouts and raises TimeoutExpired."""
        ok = subprocess.CompletedProcess(["git"], returncode=0, stdout="", stderr="")
        with tempfile.TemporaryDirectory() as cwd:
            with mock.patch.object(
                gitops.subprocess, "run", return_value=ok
            ) as run_mock:
                gitops.git(["status"], cwd)
            self.assertEqual(
                run_mock.call_args.kwargs["timeout"], gitops._GIT_DEFAULT_TIMEOUT
            )

            with mock.patch.object(
                gitops.subprocess, "run", return_value=ok
            ) as run_mock:
                gitops.git(["clone", "https://example.com/r.git", cwd], cwd)
            self.assertEqual(
                run_mock.call_args.kwargs["timeout"], gitops._GIT_NETWORK_TIMEOUT
            )

            with (
                mock.patch.object(deadline.time, "monotonic", return_value=200.0),
                mock.patch.object(
                    gitops.subprocess, "run", return_value=ok
                ) as run_mock,
            ):
                gitops.git(["push", "origin", "HEAD"], cwd, deadline=215.0)
            self.assertEqual(run_mock.call_args.kwargs["timeout"], 15.0)

            err = subprocess.TimeoutExpired(["git", "push"], 15.0)
            with (
                mock.patch.object(gitops.subprocess, "run", side_effect=err),
                self.assertRaises(subprocess.TimeoutExpired),
            ):
                gitops.git(["push", "origin", "HEAD"], cwd, timeout=15.0)

    def test_app_jwt_passes_openssl_timeout_and_propagates_timeout_expired(self):
        """app_jwt() passes _OPENSSL_TIMEOUT to openssl and raises TimeoutExpired."""
        ok = subprocess.CompletedProcess(
            ["openssl"], returncode=0, stdout=b"sig", stderr=b""
        )
        with tempfile.TemporaryDirectory() as d:
            key_path = os.path.join(d, "app.pem")
            with mock.patch.object(
                github.subprocess, "run", return_value=ok
            ) as run_mock:
                github.app_jwt("123", key_path, now=1_000_000)
            self.assertEqual(
                run_mock.call_args.kwargs["timeout"], github._OPENSSL_TIMEOUT
            )

            err = subprocess.TimeoutExpired(["openssl"], github._OPENSSL_TIMEOUT)
            with (
                mock.patch.object(github.subprocess, "run", side_effect=err),
                self.assertRaises(subprocess.TimeoutExpired),
            ):
                github.app_jwt("123", key_path, now=1_000_000)

    def test_github_call_bounds_timeout_by_deadline_and_rejects_expired(self):
        """GitHub.call caps HTTP timeout at remaining deadline and fails if expired."""
        recorded_timeouts = []

        def opener(_req, timeout=None):
            recorded_timeouts.append(timeout)
            return io.BytesIO(b'{"ok": true}')

        gh = github.GitHub(
            "https://api.example.com", "owner/repo", opener=opener, deadline=112.0
        )
        with mock.patch.object(deadline.time, "monotonic", return_value=50.0):
            self.assertEqual(gh.call("GET", "/repos/owner/repo"), {"ok": True})
        with mock.patch.object(deadline.time, "monotonic", return_value=105.0):
            self.assertEqual(gh.call("GET", "/repos/owner/repo"), {"ok": True})
        self.assertEqual(recorded_timeouts, [http_pool._TIMEOUT, 7.0])

        with (
            mock.patch.object(deadline.time, "monotonic", return_value=112.0),
            self.assertRaises(Rejected) as ctx,
        ):
            gh.call("GET", "/repos/owner/repo")
        self.assertEqual(ctx.exception.code, "timeout")
        self.assertEqual(len(recorded_timeouts), 2)

    def test_classify_error_maps_socket_timeout_error_to_timeout(self):
        """reasons.classify_error maps TimeoutError to the timeout reason code."""
        self.assertEqual(
            reasons.classify_error(TimeoutError("timed out")),
            ("timeout", reasons.FAILURE_REASONS["timeout"]),
        )


class ProveRedGreenBudgetTests(unittest.TestCase):
    """Verify prove_red_green recomputes remaining budget per phase."""

    def _seed_tree(self, root: str) -> tuple[str, str, str]:
        """Create minimal work, snap, and sandbox directories for check phases."""
        work = os.path.join(root, "work")
        snap = os.path.join(root, "snap")
        sbx = os.path.join(root, "sandbox")
        os.makedirs(os.path.join(work, "tests"))
        os.makedirs(os.path.join(snap, "tests"))
        os.makedirs(sbx)
        pathlib.Path(work, "m.py").write_text("x = 1\n", encoding="utf-8")
        pathlib.Path(snap, "m.py").write_text("x = 2\n", encoding="utf-8")
        pathlib.Path(snap, "tests/test_m.py").write_text("pass\n", encoding="utf-8")
        return work, snap, sbx

    def test_recomputes_budget_between_red_and_green_phases(self):
        """prove_red_green recomputes remaining monotonic budget before each phase."""
        with tempfile.TemporaryDirectory() as d:
            work, snap, sbx = self._seed_tree(d)
            cfg = types.SimpleNamespace(
                sandbox=sbx, agent_user="", check_cmd="python3 -m unittest"
            )
            now = [100.0]
            seen_timeouts = []

            def fake_runner(_cfg, _cmd, _cwd, timeout, *, offline=False):
                self.assertTrue(offline)
                seen_timeouts.append(timeout)
                if len(seen_timeouts) == 1:
                    now[0] = 118.0  # red phase consumed 18s of 25s budget
                    return types.SimpleNamespace(
                        returncode=1,
                        stdout="",
                        stderr=_unittest_summary(1, "FAILED (failures=1)"),
                    )
                return types.SimpleNamespace(
                    returncode=0,
                    stdout="",
                    stderr=_unittest_summary(1, "OK"),
                )

            with mock.patch.object(
                deadline.time, "monotonic", side_effect=lambda: now[0]
            ):
                sandbox.prove_red_green(
                    cfg,
                    work,
                    snap,
                    ["m.py", "tests/test_m.py"],
                    [],
                    ["tests/test_m.py"],
                    300,
                    runner=fake_runner,
                    deadline=125.0,
                )

            self.assertEqual(seen_timeouts, [25.0, 7.0])

    def test_expired_deadline_blocks_red_and_green_without_floor(self):
        """Expired monotonic deadline prevents launching red or green checks."""
        with tempfile.TemporaryDirectory() as d:
            work, snap, sbx = self._seed_tree(d)
            cfg = types.SimpleNamespace(
                sandbox=sbx, agent_user="", check_cmd="python3 -m unittest"
            )
            runner = mock.Mock()
            with (
                mock.patch.object(deadline.time, "monotonic", return_value=200.0),
                self.assertRaises(Rejected) as ctx,
            ):
                sandbox.prove_red_green(
                    cfg,
                    work,
                    snap,
                    ["m.py", "tests/test_m.py"],
                    [],
                    ["tests/test_m.py"],
                    300,
                    runner=runner,
                    deadline=195.0,
                )
            self.assertEqual(ctx.exception.code, "timeout")
            runner.assert_not_called()

            # Red runs, consumes remaining budget, and green is blocked.
            now = [100.0]
            calls = []

            def red_exhausts_budget(_cfg, _cmd, _cwd, timeout, *, offline=False):
                calls.append(timeout)
                now[0] = 150.0
                return types.SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr=_unittest_summary(1, "FAILED (failures=1)"),
                )

            with (
                mock.patch.object(
                    deadline.time, "monotonic", side_effect=lambda: now[0]
                ),
                self.assertRaises(Rejected) as green_ctx,
            ):
                sandbox.prove_red_green(
                    cfg,
                    work,
                    snap,
                    ["m.py", "tests/test_m.py"],
                    [],
                    ["tests/test_m.py"],
                    300,
                    runner=red_exhausts_budget,
                    deadline=110.0,
                )
            self.assertEqual(green_ctx.exception.code, "timeout")
            self.assertEqual(calls, [10.0])


class RemainingTimeIsSharedTests(unittest.TestCase):
    """A step that follows another gets only what the first one left."""

    def test_agent_home_chown_and_agent_share_one_budget(self):
        """The home chown is capped by the budget; the agent gets the rest."""
        clock = [100.0]
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, LANE_AGENT_USER="lane-agent")
            chowns = []

            def slow_chown(cmd, **kwargs):
                chowns.append(kwargs["timeout"])
                clock[0] += 8.0
                return subprocess.CompletedProcess(cmd, 0)

            done = subprocess.CompletedProcess(["agent"], 0, stdout="ok", stderr="")
            with (
                mock.patch.object(
                    deadline.time, "monotonic", side_effect=lambda: clock[0]
                ),
                mock.patch.object(
                    tick.os.path, "expanduser", return_value=os.path.join(d, "home")
                ),
                mock.patch.object(tick.subprocess, "run", side_effect=slow_chown),
                mock.patch.object(tick, "keep_refreshed_login"),
                mock.patch.object(tick, "wipe_agent_home"),
                mock.patch.object(sandbox, "as_agent", return_value=done) as run_as,
            ):
                tick.run_agent(cfg, d, {"number": 1, "title": "t", "body": "b"}, 20.0)
        self.assertEqual(chowns, [20.0])
        self.assertEqual(run_as.call_args.args[3], 12.0)

    def _run_agent_with_login(self, d, clock, *, chown, agent):
        """Run run_agent over a real home that gets a login; return home and error."""
        cfg = _make_cfg(d, LANE_AGENT_USER="lane-agent")
        login = pathlib.Path(cfg.login_template, tick.LOGIN_FILES[0])
        login.parent.mkdir(parents=True, exist_ok=True)
        login.write_text("{}", encoding="utf-8")
        home = pathlib.Path(d, "home")
        with (
            mock.patch.object(deadline.time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(tick.os.path, "expanduser", return_value=str(home)),
            mock.patch.object(tick.subprocess, "run", side_effect=chown),
            mock.patch.object(tick, "keep_refreshed_login"),
            mock.patch.object(sandbox, "as_agent", side_effect=agent),
            self.assertRaises((Rejected, subprocess.TimeoutExpired)) as caught,
        ):
            tick.run_agent(cfg, d, {"number": 1, "title": "t", "body": "b"}, 20.0)
        return home, caught.exception

    def test_home_is_wiped_when_the_agent_runs_into_its_limit(self):
        """The wipe runs on this way out too, and the reason stays timeout."""
        clock, seen, limits = [100.0], [], []

        def chown(cmd, **kwargs):
            limits.append(kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0)

        with tempfile.TemporaryDirectory() as d:

            def agent(*_args, **_kwargs):
                seen.append((pathlib.Path(d, "home") / tick.LOGIN_FILES[0]).is_file())
                clock[0] = 120.0
                raise subprocess.TimeoutExpired(["agent"], 20.0)

            home, err = self._run_agent_with_login(d, clock, chown=chown, agent=agent)
            self.assertEqual(seen, [True])
            self.assertEqual(list(home.iterdir()), [])
        self.assertEqual(reasons.classify_error(err)[0], "timeout")
        self.assertEqual(limits, [20.0])

    def test_home_is_wiped_when_its_first_chown_runs_into_its_limit(self):
        """A chown that times out leaves no login, and the agent never starts."""
        clock, limits = [100.0], []

        def chown(cmd, **kwargs):
            limits.append(kwargs["timeout"])
            if len(limits) == 1:
                clock[0] = 115.0
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0)

        agent = mock.Mock()
        with tempfile.TemporaryDirectory() as d:
            home, err = self._run_agent_with_login(d, clock, chown=chown, agent=agent)
            self.assertEqual(list(home.iterdir()), [])
        agent.assert_not_called()
        self.assertEqual(reasons.classify_error(err)[0], "timeout")
        self.assertEqual(limits, [20.0, 5.0])

    def test_the_wipe_does_not_cover_the_first_error(self):
        """Processes that would not die are reported as such, not as a timeout."""
        clock = [100.0]

        def chown(cmd, **_kwargs):
            return subprocess.CompletedProcess(cmd, 0)

        def agent(*_args, **_kwargs):
            clock[0] = 120.0
            raise Rejected("would not die", code="agent_processes_stuck")

        with tempfile.TemporaryDirectory() as d:
            home, err = self._run_agent_with_login(d, clock, chown=chown, agent=agent)
            self.assertEqual(list(home.iterdir()), [])
        self.assertEqual(reasons.classify_error(err)[0], "agent_processes_stuck")

    def test_a_wipe_that_times_out_by_itself_is_reported(self):
        """With no error before it, the wipe's own timeout is the reason."""
        clock, limits = [100.0], []

        def chown(cmd, **kwargs):
            limits.append(kwargs["timeout"])
            if len(limits) == 2:
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0)

        done = subprocess.CompletedProcess(["agent"], 0, stdout="ok", stderr="")
        agent = mock.Mock(side_effect=[done])
        with tempfile.TemporaryDirectory() as d:
            home, err = self._run_agent_with_login(d, clock, chown=chown, agent=agent)
            self.assertEqual(list(home.iterdir()), [])
        agent.assert_called_once()
        self.assertEqual(reasons.classify_error(err)[0], "timeout")

    def test_check_phase_gives_the_run_what_the_chown_left(self):
        """A slow chown does not let the check run past the tick's deadline."""
        clock = [100.0]
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, LANE_AGENT_USER="lane-agent")
            chowns, runs = [], []

            def slow_chown(cmd, **kwargs):
                chowns.append(kwargs["timeout"])
                clock[0] += 9.0
                return subprocess.CompletedProcess(cmd, 0)

            def run_as(_cfg, _cmd, _cwd, timeout, offline=False):
                runs.append((timeout, offline))
                return subprocess.CompletedProcess(["check"], 0)

            with (
                mock.patch.object(
                    deadline.time, "monotonic", side_effect=lambda: clock[0]
                ),
                mock.patch.object(sandbox.tree, "tree_copy"),
                mock.patch.object(sandbox.tree, "apply_changes"),
                mock.patch.object(sandbox.subprocess, "run", side_effect=slow_chown),
            ):
                sandbox._run_check_phase(
                    cfg, d, d, [], [], 25.0, run_as, deadline=125.0
                )
        self.assertEqual(chowns, [25.0])
        self.assertEqual(runs, [(16.0, True)])

    def test_a_timed_out_get_on_a_reused_connection_is_not_sent_again(self):
        """Only a stale connection is retried; a timeout has used up its time."""
        conn = mock.Mock()
        conn.getresponse.side_effect = TimeoutError("timed out")
        acquire = mock.Mock(return_value=(conn, True))
        evict = mock.Mock()
        parsed = urllib.parse.urlsplit("https://api.example/resource")
        with self.assertRaises(TimeoutError):
            http_pool._pooled_https_request(
                "GET", parsed, {}, None, 5.0, acquire_conn=acquire, evict_conn=evict
            )
        acquire.assert_called_once_with("api.example", 443, 5.0)
        evict.assert_called_once_with(("api.example", 443), conn)

    def test_a_connect_timeout_behind_a_proxy_is_reported_as_timeout(self):
        """urllib wraps a connect timeout in URLError; the reason stays timeout."""
        wrapped = urllib.error.URLError(TimeoutError("timed out"))
        self.assertEqual(reasons.classify_error(wrapped)[0], "timeout")
        refused = urllib.error.URLError(ConnectionRefusedError("refused"))
        self.assertEqual(reasons.classify_error(refused)[0], "internal_error")


class PostCheckAndHoldDeadlineTests(unittest.TestCase):
    """Verify post-check git push blocking and bounded Sprite hold renewals."""

    def test_expired_deadline_prevents_post_check_git_push_from_starting(self):
        """_publish_pull_request does not invoke git push after deadline expiry."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            work = os.path.join(d, "work")
            os.makedirs(work)
            gh = mock.Mock()
            gh.app_slug.return_value = "headless-lane"
            gh.bot_identity.return_value = ("headless-lane[bot]", "bot@example.com")
            issue = {"number": 9, "title": "Fix bug"}

            now = [100.0]
            git_cmds = []

            def fake_run(cmd, **_kwargs):
                git_cmds.append(cmd)
                if cmd[:2] == ["git", "commit"]:
                    now[0] = 200.0  # expire deadline right before push
                return subprocess.CompletedProcess(
                    cmd, returncode=0, stdout="", stderr=""
                )

            with (
                mock.patch.object(
                    deadline.time, "monotonic", side_effect=lambda: now[0]
                ),
                mock.patch.object(gitops.subprocess, "run", side_effect=fake_run),
                self.assertRaises(Rejected) as ctx,
            ):
                tick._publish_pull_request(
                    cfg,
                    gh,
                    issue,
                    work,
                    "main",
                    "https://github.com/owner/repo.git",
                    "lane/issue-9",
                    "BODY",
                    deadline=150.0,
                )

            self.assertEqual(ctx.exception.code, "timeout")
            self.assertEqual([c[1] for c in git_cmds], ["add", "commit"])
            gh.open_pr.assert_not_called()

    def test_sprite_hold_stops_put_renewals_after_deadline_and_still_deletes(self):
        """hold() stops PUT renewals after deadline expiry and sends DELETE on exit."""
        calls = []
        now = [100.0]
        beat_done = threading.Event()
        real_event = threading.Event

        class _SteppingEvent(real_event):
            def __init__(self):
                super().__init__()
                self._waits = 0

            def wait(self, timeout=None):
                self._waits += 1
                if self._waits == 1:
                    now[0] = 160.0  # still before 200.0 -> one PUT allowed
                    return False
                now[0] = 205.0  # past deadline -> must stop renewing
                beat_done.set()
                return False

        def fake_run(cmd, **_kwargs):
            calls.append((cmd[5], cmd[6]))

        with (
            mock.patch.object(sprite.os.path, "exists", return_value=True),
            mock.patch.object(sprite.subprocess, "run", side_effect=fake_run),
            mock.patch.object(sprite.threading, "Event", _SteppingEvent),
            mock.patch.object(
                deadline.time, "monotonic", side_effect=lambda: now[0]
            ),
            sprite.hold("bounded-task", deadline=200.0),
        ):
            self.assertTrue(beat_done.wait(timeout=2))

        self.assertEqual(
            calls,
            [
                ("POST", "http://sprite/v1/tasks"),
                ("PUT", "http://sprite/v1/tasks/bounded-task"),
                ("DELETE", "http://sprite/v1/tasks/bounded-task"),
            ],
        )


class TickLockLifecycleTests(unittest.TestCase):
    """Verify .tick.lock is unlocked and closed on idle, busy, pr, and timeout."""

    def _assert_lock_free(self, workdir: str) -> None:
        """Assert that a fresh non-blocking flock succeeds on workdir/.tick.lock."""
        lock_path = os.path.join(workdir, ".tick.lock")
        with open(lock_path, "w", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh, fcntl.LOCK_UN)

    def test_tick_closes_lock_on_idle_busy_success_and_timeout(self):
        """tick() unlocks and closes .tick.lock across all exit paths."""
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            issue = {
                "number": 19,
                "title": "Fix timeout",
                "body": "Body",
                "html_url": "https://example.com/19",
            }

            # 1. Idle exit
            gh_idle = mock.Mock()
            gh_idle.queue.return_value = []
            with (
                mock.patch.object(tick, "GitHub", return_value=gh_idle),
                mock.patch.object(tick.sys, "stderr", io.StringIO()),
            ):
                self.assertEqual(tick.tick(cfg), "idle")
            self._assert_lock_free(cfg.workdir)

            # 2. Busy exit (contended lock)
            lock_path = os.path.join(cfg.workdir, ".tick.lock")
            with open(lock_path, "w", encoding="utf-8") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    with mock.patch.object(tick.sys, "stderr", io.StringIO()):
                        self.assertEqual(tick.tick(cfg), "busy")
                finally:
                    fcntl.flock(held, fcntl.LOCK_UN)
            self._assert_lock_free(cfg.workdir)

            # 3. Success (pr) exit
            gh_ok = mock.Mock()
            gh_ok.queue.return_value = [issue]
            gh_ok.check_trust.return_value = (
                None,
                {"title": "Fix timeout", "body": "Body"},
            )
            with (
                mock.patch.object(tick, "GitHub", return_value=gh_ok),
                mock.patch.object(tick, "work_one", return_value={"number": 88}),
            ):
                self.assertEqual(tick.tick(cfg), "pr")
            self._assert_lock_free(cfg.workdir)

            # 4. Timeout (stopped) exit
            gh_to = mock.Mock()
            gh_to.queue.return_value = [issue]
            gh_to.check_trust.return_value = (
                None,
                {"title": "Fix timeout", "body": "Body"},
            )
            err = Rejected("wall-clock budget expired before git push", code="timeout")
            with (
                mock.patch.object(tick, "GitHub", return_value=gh_to),
                mock.patch.object(tick, "work_one", side_effect=err),
                mock.patch.object(report, "send", return_value=True),
                mock.patch.object(tick.sys, "stderr", io.StringIO()),
            ):
                self.assertEqual(tick.tick(cfg), "stopped")
            self._assert_lock_free(cfg.workdir)
            persisted = status.load(cfg.workdir)
            self.assertEqual(persisted["last"]["outcome"], "stopped")
            self.assertEqual(persisted["last"]["reason_code"], "timeout")
            gh_to.comment.assert_called_once()


if __name__ == "__main__":
    unittest.main()
