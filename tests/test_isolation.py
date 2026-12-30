"""Mocked stdlib unit tests for multi-user sandbox isolation and OAuth writeback."""

import json
import os
import pathlib
import stat
import subprocess
import tempfile
import unittest
import unittest.mock

from lane import config, sandbox, sprite, tick, tree


def _make_cfg(tmpdir: str, **overrides) -> config.Config:
    """Build a lane Config rooted in tmpdir with LANE_AGENT_USER enabled."""
    env = {
        "LANE_REPO": "owner/repo",
        "LANE_APP_ID": "1",
        "LANE_INSTALLATION_ID": "2",
        "LANE_WORKDIR": os.path.join(tmpdir, "work"),
        "LANE_SANDBOX": os.path.join(tmpdir, "sandbox"),
        "LANE_LOGIN_TEMPLATE": os.path.join(tmpdir, "login-template"),
        "LANE_TICK_SECRET_PATH": os.path.join(tmpdir, "tick-key"),
        "LANE_CHECK_CMD": "python3 -P -m unittest discover -s tests -t .",
        "LANE_AGENT_USER": "lane-agent",
        "LANE_HEARTBEAT_SECONDS": "0",
    }
    env.update(overrides)
    return config.load(env)


def _login_bytes(
    *,
    expires_at: int = 2000,
    plan: str = "max",
    extra_top: dict | None = None,
    extra_fields: dict | None = None,
) -> bytes:
    """Build a JSON login payload matching the shape checked by _is_newer_same_login."""
    entry = {
        "sessionRef": "ref-abc",
        "subscriptionType": plan,
        "expiresAt": expires_at,
    }
    if extra_fields:
        entry.update(extra_fields)
    payload = {"claudeAiOauth": entry}
    if extra_top:
        payload.update(extra_top)
    return json.dumps(payload).encode("utf-8")


class AsAgentTests(unittest.TestCase):
    """Tests for privilege drop, namespace flags, and cleanup in lane.sandbox."""

    def test_rejects_non_root_when_agent_user_configured(self):
        """as_agent rejects non-root execution with agent_user_requires_root."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            cwd = os.path.join(tmp, "repo")
            fake_home = os.path.join(tmp, "agent-home")
            with (
                unittest.mock.patch.object(sandbox.os, "geteuid", return_value=1000),
                unittest.mock.patch.object(
                    sandbox.os.path, "expanduser", return_value=fake_home
                ) as expand,
                unittest.mock.patch.object(sandbox.subprocess, "run") as mock_run,
                unittest.mock.patch.object(sandbox, "reap_agent") as mock_reap,
                self.assertRaises(tick.Rejected) as ctx,
            ):
                sandbox.as_agent(cfg, "echo ok", cwd, timeout=30)

            self.assertEqual(ctx.exception.code, "agent_user_requires_root")
            expand.assert_called_once_with("~lane-agent")
            mock_run.assert_not_called()
            mock_reap.assert_not_called()

    def test_builds_scrubbed_sudo_command_and_reaps_in_finally(self):
        """as_agent uses sudo -n -u with scrubbed env and always reaps processes."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            cwd = os.path.join(tmp, "repo dir")
            fake_home = os.path.join(tmp, "agent-home")
            completed = subprocess.CompletedProcess(
                args=["sudo"], returncode=0, stdout="ok", stderr=""
            )
            with (
                unittest.mock.patch.object(sandbox.os, "geteuid", return_value=0),
                unittest.mock.patch.object(
                    sandbox.os.path, "expanduser", return_value=fake_home
                ),
                unittest.mock.patch.object(
                    sandbox.os.path, "exists", return_value=False
                ),
                unittest.mock.patch.object(
                    sandbox.subprocess, "run", return_value=completed
                ) as mock_run,
                unittest.mock.patch.object(sandbox, "reap_agent") as mock_reap,
            ):
                res = sandbox.as_agent(
                    cfg, "echo hi", cwd, timeout=45, stdin="prompt", offline=False
                )

            self.assertIs(res, completed)
            expected_cmd = [
                "sudo",
                "-n",
                "-u",
                "lane-agent",
                "-H",
                "env",
                "-i",
                f"HOME={fake_home}",
                "USER=lane-agent",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                "TERM=dumb",
                "bash",
                "-c",
                f"cd '{cwd}' && echo hi",
            ]
            mock_run.assert_called_once_with(
                expected_cmd,
                check=False,
                input="prompt",
                capture_output=True,
                text=True,
                timeout=45,
            )
            mock_reap.assert_called_once_with(cfg)

    def test_wraps_with_unshare_net_when_offline(self):
        """as_agent prepends unshare --net when offline=True."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            fake_home = os.path.join(tmp, "agent-home")
            completed = subprocess.CompletedProcess(
                args=["unshare"], returncode=0, stdout="", stderr=""
            )
            with (
                unittest.mock.patch.object(sandbox.os, "geteuid", return_value=0),
                unittest.mock.patch.object(
                    sandbox.os.path, "expanduser", return_value=fake_home
                ),
                unittest.mock.patch.object(
                    sandbox.os.path, "exists", return_value=False
                ),
                unittest.mock.patch.object(
                    sandbox.subprocess, "run", return_value=completed
                ) as mock_run,
                unittest.mock.patch.object(sandbox, "reap_agent") as mock_reap,
            ):
                sandbox.as_agent(cfg, "python3 -V", tmp, timeout=20, offline=True)

            cmd = mock_run.call_args.args[0]
            self.assertEqual(cmd[:3], ["unshare", "--net", "sudo"])
            mock_reap.assert_called_once_with(cfg)

    def test_wraps_with_mount_namespace_tmpfs_when_sprite_socket_exists(self):
        """as_agent hides /.sprite via private mount namespace when SOCK exists."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            fake_home = os.path.join(tmp, "agent-home")
            completed = subprocess.CompletedProcess(
                args=["unshare"], returncode=0, stdout="", stderr=""
            )
            with (
                unittest.mock.patch.object(sandbox.os, "geteuid", return_value=0),
                unittest.mock.patch.object(
                    sandbox.os.path, "expanduser", return_value=fake_home
                ),
                unittest.mock.patch.object(
                    sandbox.os.path,
                    "exists",
                    side_effect=lambda path: path == sprite.SOCK,
                ) as mock_exists,
                unittest.mock.patch.object(
                    sandbox.subprocess, "run", return_value=completed
                ) as mock_run,
                unittest.mock.patch.object(sandbox, "reap_agent") as mock_reap,
            ):
                sandbox.as_agent(cfg, "python3 -V", tmp, timeout=20, offline=True)

            mock_exists.assert_called_once_with(sprite.SOCK)
            cmd = mock_run.call_args.args[0]
            self.assertEqual(
                cmd[:8],
                [
                    "unshare",
                    "--mount",
                    "--propagation",
                    "private",
                    "sh",
                    "-c",
                    'mount -t tmpfs -o size=1m,mode=755 tmpfs /.sprite && exec "$@"',
                    "agent",
                ],
            )
            self.assertEqual(cmd[8:11], ["unshare", "--net", "sudo"])
            mock_reap.assert_called_once_with(cfg)

    def test_reaps_agent_even_when_subprocess_times_out(self):
        """as_agent still invokes reap_agent in finally when subprocess.run raises."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            fake_home = os.path.join(tmp, "agent-home")
            with (
                unittest.mock.patch.object(sandbox.os, "geteuid", return_value=0),
                unittest.mock.patch.object(
                    sandbox.os.path, "expanduser", return_value=fake_home
                ),
                unittest.mock.patch.object(
                    sandbox.os.path, "exists", return_value=False
                ),
                unittest.mock.patch.object(
                    sandbox.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired(["sudo"], 5),
                ),
                unittest.mock.patch.object(sandbox, "reap_agent") as mock_reap,
                self.assertRaises(subprocess.TimeoutExpired),
            ):
                sandbox.as_agent(cfg, "sleep 10", tmp, timeout=5)

            mock_reap.assert_called_once_with(cfg)


class ReapAgentTests(unittest.TestCase):
    """Tests for process reaping loops and failure handling in lane.sandbox."""

    def test_noop_when_agent_user_empty(self):
        """reap_agent returns immediately when agent_user is unset."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp, LANE_AGENT_USER="")
            with (
                unittest.mock.patch.object(sandbox.subprocess, "run") as mock_run,
                unittest.mock.patch.object(sandbox.time, "sleep") as mock_sleep,
            ):
                sandbox.reap_agent(cfg)
            mock_run.assert_not_called()
            mock_sleep.assert_not_called()

    def test_exits_immediately_when_pgrep_returns_nonzero(self):
        """reap_agent stops on the first iteration when pgrep finds no processes."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            results = [
                subprocess.CompletedProcess(["pkill"], returncode=0),
                subprocess.CompletedProcess(["pgrep"], returncode=1),
            ]
            with (
                unittest.mock.patch.object(
                    sandbox.subprocess, "run", side_effect=results
                ) as mock_run,
                unittest.mock.patch.object(sandbox.time, "sleep") as mock_sleep,
            ):
                sandbox.reap_agent(cfg)

            self.assertEqual(
                mock_run.call_args_list,
                [
                    unittest.mock.call(
                        ["pkill", "-KILL", "-u", "lane-agent"],
                        check=False,
                        capture_output=True,
                        timeout=10,
                    ),
                    unittest.mock.call(
                        ["pgrep", "-u", "lane-agent"],
                        check=False,
                        capture_output=True,
                        timeout=10,
                    ),
                ],
            )
            mock_sleep.assert_not_called()

    def test_retries_until_processes_terminate(self):
        """reap_agent retries pkill/pgrep with 0.1s sleeps until pgrep is nonzero."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            results = [
                subprocess.CompletedProcess(["pkill"], returncode=0),
                subprocess.CompletedProcess(["pgrep"], returncode=0),
                subprocess.CompletedProcess(["pkill"], returncode=0),
                subprocess.CompletedProcess(["pgrep"], returncode=0),
                subprocess.CompletedProcess(["pkill"], returncode=0),
                subprocess.CompletedProcess(["pgrep"], returncode=1),
            ]
            with (
                unittest.mock.patch.object(
                    sandbox.subprocess, "run", side_effect=results
                ) as mock_run,
                unittest.mock.patch.object(sandbox.time, "sleep") as mock_sleep,
            ):
                sandbox.reap_agent(cfg)

            self.assertEqual(mock_run.call_count, 6)
            self.assertEqual(
                mock_sleep.call_args_list,
                [unittest.mock.call(0.1), unittest.mock.call(0.1)],
            )

    def test_raises_rejected_after_fifty_failed_attempts(self):
        """reap_agent raises Rejected(agent_processes_stuck) after 50 stuck checks."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            still_alive = subprocess.CompletedProcess(["cmd"], returncode=0)
            with (
                unittest.mock.patch.object(
                    sandbox.subprocess, "run", return_value=still_alive
                ) as mock_run,
                unittest.mock.patch.object(sandbox.time, "sleep") as mock_sleep,
                self.assertRaises(tick.Rejected) as ctx,
            ):
                sandbox.reap_agent(cfg)

            self.assertEqual(ctx.exception.code, "agent_processes_stuck")
            self.assertEqual(mock_run.call_count, 100)
            self.assertEqual(mock_sleep.call_count, 50)


class OwnershipTransferTests(unittest.TestCase):
    """Tests for chown transfers in snapshot and prove_red_green."""

    def test_snapshot_chowns_agent_dir_to_root_when_euid_zero(self):
        """snapshot runs chown -R -h 0:0 when running as root and copies changes."""
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, "work")
            agent_dir = os.path.join(tmp, "agent")
            snap = os.path.join(tmp, "snap")
            os.makedirs(work)
            os.makedirs(agent_dir)
            pathlib.Path(work, "a.txt").write_bytes(b"old\n")
            pathlib.Path(agent_dir, "a.txt").write_bytes(b"new\n")

            with (
                unittest.mock.patch.object(tree.os, "geteuid", return_value=0),
                unittest.mock.patch.object(tree.subprocess, "run") as mock_run,
                unittest.mock.patch.object(tree, "git", return_value="a.txt\0"),
            ):
                changed, deleted = tree.snapshot(agent_dir, work, snap)

            mock_run.assert_called_once_with(
                ["chown", "-R", "-h", "0:0", agent_dir],
                check=True,
                timeout=tree._CHOWN_TIMEOUT,
            )
            self.assertEqual(stat.S_IMODE(os.stat(agent_dir).st_mode), 0o700)
            self.assertEqual(changed, ["a.txt"])
            self.assertEqual(deleted, [])
            self.assertEqual(pathlib.Path(snap, "a.txt").read_bytes(), b"new\n")

    def test_prove_red_green_chowns_check_tree_before_offline_as_agent(self):
        """prove_red_green runs chown -R lane-agent on each throwaway check tree."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            work = os.path.join(tmp, "work")
            snap = os.path.join(tmp, "snap")
            os.makedirs(os.path.join(work, "tests"))
            os.makedirs(os.path.join(snap, "tests"))
            pathlib.Path(work, "app.py").write_text("x = 1\n", encoding="utf-8")
            pathlib.Path(snap, "app.py").write_text("x = 2\n", encoding="utf-8")
            pathlib.Path(snap, "tests/test_app.py").write_text(
                "pass\n", encoding="utf-8"
            )

            events = []
            sep = "-" * 70
            outcomes = iter(
                [
                    subprocess.CompletedProcess(
                        ["check"],
                        returncode=1,
                        stdout="",
                        stderr=f"{sep}\nRan 1 test in 0.01s\n\nFAILED (failures=1)\n",
                    ),
                    subprocess.CompletedProcess(
                        ["check"],
                        returncode=0,
                        stdout="",
                        stderr=f"{sep}\nRan 1 test in 0.01s\n\nOK\n",
                    ),
                ]
            )

            def fake_run(cmd, **kwargs):
                events.append(("chown", cmd, kwargs))
                return subprocess.CompletedProcess(cmd, returncode=0)

            def fake_as_agent(c, shell_cmd, cwd, timeout, **kwargs):
                events.append(("as_agent", cwd, kwargs.get("offline")))
                return next(outcomes)

            with (
                unittest.mock.patch.object(
                    sandbox.subprocess, "run", side_effect=fake_run
                ),
                unittest.mock.patch.object(
                    sandbox, "as_agent", side_effect=fake_as_agent
                ),
            ):
                sandbox.prove_red_green(
                    cfg,
                    work,
                    snap,
                    changed=["app.py", "tests/test_app.py"],
                    deleted=[],
                    tests=["tests/test_app.py"],
                    timeout=60,
                )

            self.assertEqual(len(events), 4)
            for idx in (0, 2):
                kind, cmd, kwargs = events[idx]
                agent_kind, tree_dir, offline = events[idx + 1]
                self.assertEqual(kind, "chown")
                self.assertEqual(agent_kind, "as_agent")
                self.assertEqual(cmd, ["chown", "-R", "lane-agent", tree_dir])
                self.assertEqual(
                    kwargs, {"check": True, "timeout": sandbox._CHOWN_TIMEOUT}
                )
                self.assertTrue(offline)
                self.assertFalse(os.path.exists(tree_dir))


class AgentHomeLifecycleTests(unittest.TestCase):
    """Tests for rebuild_agent_home and wipe_agent_home."""

    def test_rebuild_agent_home_noop_when_agent_user_empty(self):
        """rebuild_agent_home does nothing when agent_user is empty."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp, LANE_AGENT_USER="")
            with unittest.mock.patch.object(tick.subprocess, "run") as mock_run:
                tick.rebuild_agent_home(cfg)
            mock_run.assert_not_called()

    def test_rebuild_agent_home_cleans_stale_files_copies_login_and_chowns(self):
        """rebuild_agent_home wipes stale files, sets 0700/0600 modes, and chowns."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            fake_home = os.path.join(tmp, "agent-home")
            os.makedirs(os.path.join(fake_home, "stale-dir"))
            pathlib.Path(fake_home, "stale-dir/old.txt").write_text(
                "stale", encoding="utf-8"
            )
            pathlib.Path(fake_home, ".bashrc").write_text("evil", encoding="utf-8")

            cred_src = pathlib.Path(cfg.login_template, ".claude/.credentials.json")
            cred_src.parent.mkdir(parents=True, exist_ok=True)
            cred_src.write_bytes(_login_bytes(expires_at=1000))
            state_src = pathlib.Path(cfg.login_template, ".claude.json")
            state_src.write_text('{"ok": true}\n', encoding="utf-8")

            with (
                unittest.mock.patch.object(
                    tick.os.path, "expanduser", return_value=fake_home
                ) as expand,
                unittest.mock.patch.object(tick.subprocess, "run") as mock_run,
            ):
                tick.rebuild_agent_home(cfg)

            expand.assert_called_once_with("~lane-agent")
            self.assertFalse(os.path.exists(os.path.join(fake_home, "stale-dir")))
            self.assertFalse(os.path.exists(os.path.join(fake_home, ".bashrc")))
            self.assertEqual(stat.S_IMODE(os.stat(fake_home).st_mode), 0o700)
            for rel in tick.LOGIN_FILES:
                dst = os.path.join(fake_home, rel)
                src = os.path.join(cfg.login_template, rel)
                self.assertTrue(os.path.isfile(dst))
                self.assertEqual(
                    pathlib.Path(dst).read_bytes(),
                    pathlib.Path(src).read_bytes(),
                )
                self.assertEqual(stat.S_IMODE(os.stat(dst).st_mode), 0o600)
            mock_run.assert_called_once_with(
                ["chown", "-R", "-h", "lane-agent:lane-agent", fake_home],
                check=True,
                timeout=tick._CHOWN_TIMEOUT,
            )

    def test_rebuild_agent_home_skips_missing_login_files(self):
        """rebuild_agent_home copies only login template files that exist."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp)
            fake_home = os.path.join(tmp, "agent-home")
            os.makedirs(cfg.login_template, exist_ok=True)
            state_src = pathlib.Path(cfg.login_template, ".claude.json")
            state_src.write_text('{"only": 1}\n', encoding="utf-8")

            with (
                unittest.mock.patch.object(
                    tick.os.path, "expanduser", return_value=fake_home
                ),
                unittest.mock.patch.object(tick.subprocess, "run") as mock_run,
            ):
                tick.rebuild_agent_home(cfg)

            self.assertFalse(
                os.path.exists(os.path.join(fake_home, ".claude/.credentials.json"))
            )
            copied = os.path.join(fake_home, ".claude.json")
            self.assertTrue(os.path.isfile(copied))
            self.assertEqual(stat.S_IMODE(os.stat(copied).st_mode), 0o600)
            mock_run.assert_called_once_with(
                ["chown", "-R", "-h", "lane-agent:lane-agent", fake_home],
                check=True,
                timeout=tick._CHOWN_TIMEOUT,
            )

    def test_wipe_agent_home_noop_when_empty_and_wipes_when_configured(self):
        """wipe_agent_home skips empty user and recreates an empty 0700 home."""
        with tempfile.TemporaryDirectory() as tmp:
            empty_cfg = _make_cfg(tmp, LANE_AGENT_USER="")
            with unittest.mock.patch.object(tick.subprocess, "run") as mock_run:
                tick.wipe_agent_home(empty_cfg)
            mock_run.assert_not_called()

            cfg = _make_cfg(tmp)
            fake_home = os.path.join(tmp, "agent-home")
            os.makedirs(fake_home)
            pathlib.Path(fake_home, "leftover.txt").write_text("bye", encoding="utf-8")

            with (
                unittest.mock.patch.object(
                    tick.os.path, "expanduser", return_value=fake_home
                ) as expand,
                unittest.mock.patch.object(tick.subprocess, "run") as mock_run,
            ):
                tick.wipe_agent_home(cfg)

            expand.assert_called_once_with("~lane-agent")
            self.assertEqual(os.listdir(fake_home), [])
            self.assertEqual(stat.S_IMODE(os.stat(fake_home).st_mode), 0o700)
            mock_run.assert_called_once_with(
                ["chown", "-h", "lane-agent:lane-agent", fake_home],
                check=True,
                timeout=tick._CHOWN_TIMEOUT,
            )


class RefreshedLoginTests(unittest.TestCase):
    """Tests for _is_newer_same_login and keep_refreshed_login."""

    def _write_template(self, tmp: str, data: bytes) -> tuple[config.Config, str]:
        """Create a config and template login file under tmp."""
        cfg = _make_cfg(tmp)
        dst = os.path.join(cfg.login_template, ".claude/.credentials.json")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        pathlib.Path(dst).write_bytes(data)
        return cfg, dst

    def test_is_newer_same_login_validation_matrix(self):
        """_is_newer_same_login accepts only strictly newer same-plan JSON."""
        with tempfile.TemporaryDirectory() as tmp:
            base = _login_bytes(expires_at=2000, plan="max")
            _, dst = self._write_template(tmp, base)
            self.assertTrue(
                tick._is_newer_same_login(
                    _login_bytes(expires_at=2001, plan="max"), dst
                )
            )
            rejected_cases = [
                ("equal_expiry", _login_bytes(expires_at=2000, plan="max")),
                ("older_expiry", _login_bytes(expires_at=1999, plan="max")),
                ("changed_plan", _login_bytes(expires_at=3000, plan="pro")),
                (
                    "extra_top_key",
                    _login_bytes(expires_at=3000, extra_top={"other": 1}),
                ),
                (
                    "extra_nested_key",
                    _login_bytes(expires_at=3000, extra_fields={"scope": "x"}),
                ),
                ("invalid_json", b"{not-json"),
                ("non_dict_json", b"[]"),
                (
                    "non_int_expiry",
                    json.dumps(
                        {
                            "claudeAiOauth": {
                                "sessionRef": "ref-abc",
                                "subscriptionType": "max",
                                "expiresAt": "later",
                            }
                        }
                    ).encode("utf-8"),
                ),
            ]
            for name, candidate in rejected_cases:
                with self.subTest(case=name):
                    self.assertFalse(tick._is_newer_same_login(candidate, dst))

            missing_path = os.path.join(tmp, "missing.json")
            self.assertFalse(
                tick._is_newer_same_login(_login_bytes(expires_at=3000), missing_path)
            )

    def test_keep_refreshed_login_noop_when_agent_user_empty(self):
        """keep_refreshed_login returns immediately when agent_user is empty."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp, LANE_AGENT_USER="")
            with unittest.mock.patch.object(tick.subprocess, "run") as mock_run:
                tick.keep_refreshed_login(cfg)
            mock_run.assert_not_called()

    def test_keep_refreshed_login_atomically_replaces_template_with_newer_payload(self):
        """keep_refreshed_login writes via .new at 0600 and replaces the template."""
        with tempfile.TemporaryDirectory() as tmp:
            initial = _login_bytes(expires_at=2000, plan="max")
            newer = _login_bytes(expires_at=5000, plan="max")
            cfg, dst = self._write_template(tmp, initial)
            fake_home = os.path.join(tmp, "agent-home")
            completed = subprocess.CompletedProcess(
                args=["sudo"], returncode=0, stdout=newer, stderr=b""
            )

            with (
                unittest.mock.patch.object(
                    tick.os.path, "expanduser", return_value=fake_home
                ),
                unittest.mock.patch.object(
                    tick.subprocess, "run", return_value=completed
                ) as mock_run,
            ):
                tick.keep_refreshed_login(cfg)

            mock_run.assert_called_once_with(
                [
                    "sudo",
                    "-n",
                    "-u",
                    "lane-agent",
                    "cat",
                    "--",
                    fake_home + "/.claude/.credentials.json",
                ],
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(pathlib.Path(dst).read_bytes(), newer)
            self.assertEqual(stat.S_IMODE(os.stat(dst).st_mode), 0o600)
            self.assertFalse(os.path.exists(dst + ".new"))

    def test_keep_refreshed_login_skips_writeback_on_invalid_or_stale_outputs(self):
        """keep_refreshed_login skips writeback on error, size, or shape fail."""
        initial = _login_bytes(expires_at=2000, plan="max")
        cases = [
            ("nonzero_exit", 1, _login_bytes(expires_at=9000)),
            ("empty_payload", 0, b""),
            ("oversized_payload", 0, b"x" * 65537),
            ("older_expiry", 0, _login_bytes(expires_at=1000)),
            ("equal_expiry", 0, _login_bytes(expires_at=2000)),
            ("changed_plan", 0, _login_bytes(expires_at=9000, plan="team")),
            ("mismatched_keys", 0, _login_bytes(expires_at=9000, extra_top={"k": 1})),
            ("invalid_json", 0, b"not-json"),
        ]
        for name, rc, payload in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                cfg, dst = self._write_template(tmp, initial)
                fake_home = os.path.join(tmp, "agent-home")
                completed = subprocess.CompletedProcess(
                    args=["sudo"], returncode=rc, stdout=payload, stderr=b""
                )
                with (
                    unittest.mock.patch.object(
                        tick.os.path, "expanduser", return_value=fake_home
                    ),
                    unittest.mock.patch.object(
                        tick.subprocess, "run", return_value=completed
                    ),
                ):
                    tick.keep_refreshed_login(cfg)

                self.assertEqual(pathlib.Path(dst).read_bytes(), initial)
                self.assertFalse(os.path.exists(dst + ".new"))

    def test_keep_refreshed_login_refuses_symlinked_new_target(self):
        """keep_refreshed_login rejects a symlinked .new file via O_NOFOLLOW."""
        with tempfile.TemporaryDirectory() as tmp:
            initial = _login_bytes(expires_at=2000, plan="max")
            newer = _login_bytes(expires_at=5000, plan="max")
            cfg, dst = self._write_template(tmp, initial)
            victim = os.path.join(tmp, "victim.txt")
            pathlib.Path(victim).write_bytes(b"original")
            os.symlink(victim, dst + ".new")
            fake_home = os.path.join(tmp, "agent-home")
            completed = subprocess.CompletedProcess(
                args=["sudo"], returncode=0, stdout=newer, stderr=b""
            )

            with (
                unittest.mock.patch.object(
                    tick.os.path, "expanduser", return_value=fake_home
                ),
                unittest.mock.patch.object(
                    tick.subprocess, "run", return_value=completed
                ),
                self.assertRaises(OSError),
            ):
                tick.keep_refreshed_login(cfg)

            self.assertEqual(pathlib.Path(dst).read_bytes(), initial)
            self.assertEqual(pathlib.Path(victim).read_bytes(), b"original")


if __name__ == "__main__":
    unittest.main()
