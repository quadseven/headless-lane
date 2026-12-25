"""Unit tests for lane.sandbox helpers and direct module boundaries."""

import os
import pathlib
import re
import shlex
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from lane import config, gitops, sandbox, tick, tree
from lane.errors import Rejected


def _make_cfg(sandbox_dir: str, **overrides) -> types.SimpleNamespace:
    """Build a minimal config double for sandbox helper tests."""
    defaults = {
        "agent_user": "",
        "sandbox": sandbox_dir,
        "check_cmd": "python3 -m unittest discover -s tests -t .",
    }
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


def _proc(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> types.SimpleNamespace:
    """Return a minimal subprocess result double."""
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _summary(ran: int, status: str, details: str = "") -> str:
    """Build a unittest stderr summary footer."""
    tail = f"{status} ({details})" if details else status
    unit = "test" if ran == 1 else "tests"
    return f"{'-' * 70}\nRan {ran} {unit} in 0.010s\n\n{tail}\n"


def _init_repo(root: str, files: dict[str, str]) -> None:
    """Create a minimal git repository with committed files."""
    os.makedirs(root, exist_ok=True)
    gitops.git(["init", "-q"], root)
    for rel, content in files.items():
        path = pathlib.Path(root, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    gitops.git(["add", "--all"], root)
    gitops.git(
        ["commit", "-q", "-m", "init"],
        root,
        ident=("Lane Test", "lane@example.com"),
    )


class BuildAgentUserCmdTests(unittest.TestCase):
    """Verify _build_agent_user_cmd root checks, sudo argv, and unshare layers."""

    _MOUNT_PREFIX = (
        "unshare",
        "--mount",
        "--propagation",
        "private",
        "sh",
        "-c",
        'mount -t tmpfs -o size=1m,mode=755 tmpfs /.sprite && exec "$@"',
        "agent",
    )

    def test_non_root_raises_rejected(self):
        """Reject invoking _build_agent_user_cmd when effective UID is non-zero."""
        with (
            mock.patch.object(sandbox.os, "geteuid", return_value=1000),
            self.assertRaises(Rejected) as ctx,
        ):
            sandbox._build_agent_user_cmd("lane-agent", "cd /srv/work && true")
        self.assertEqual(ctx.exception.code, "agent_user_requires_root")

    def test_root_without_offline_or_socket_returns_scrubbed_sudo_argv(self):
        """Build the scrubbed sudo argv when root runs online with no socket."""
        inner = "cd /srv/work && echo ok"
        with (
            mock.patch.object(sandbox.os, "geteuid", return_value=0),
            mock.patch.object(
                sandbox.os.path, "expanduser", return_value="/home/lane-agent"
            ) as expand_mock,
            mock.patch.object(
                sandbox.os.path, "exists", return_value=False
            ) as exists_mock,
        ):
            cmd = sandbox._build_agent_user_cmd("lane-agent", inner)

        expand_mock.assert_called_once_with("~lane-agent")
        exists_mock.assert_called_once_with(sandbox.SOCK)
        self.assertEqual(
            cmd,
            [
                "sudo",
                "-n",
                "-u",
                "lane-agent",
                "-H",
                "env",
                "-i",
                "HOME=/home/lane-agent",
                "USER=lane-agent",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                "TERM=dumb",
                "bash",
                "-c",
                inner,
            ],
        )

    def test_root_with_offline_wraps_unshare_net(self):
        """Wrap the sudo argv in unshare --net when offline=True."""
        inner = "cd /srv/work && python3 -V"
        with (
            mock.patch.object(sandbox.os, "geteuid", return_value=0),
            mock.patch.object(
                sandbox.os.path, "expanduser", return_value="/home/lane-agent"
            ),
            mock.patch.object(sandbox.os.path, "exists", return_value=False),
        ):
            cmd = sandbox._build_agent_user_cmd("lane-agent", inner, offline=True)

        self.assertEqual(
            cmd,
            [
                "unshare",
                "--net",
                "sudo",
                "-n",
                "-u",
                "lane-agent",
                "-H",
                "env",
                "-i",
                "HOME=/home/lane-agent",
                "USER=lane-agent",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                "TERM=dumb",
                "bash",
                "-c",
                inner,
            ],
        )

    def test_root_with_socket_wraps_unshare_mount(self):
        """Wrap the sudo argv in private mount unshare when SOCK exists."""
        inner = "cd /srv/work && echo ok"
        with (
            mock.patch.object(sandbox.os, "geteuid", return_value=0),
            mock.patch.object(
                sandbox.os.path, "expanduser", return_value="/home/lane-agent"
            ),
            mock.patch.object(
                sandbox.os.path, "exists", return_value=True
            ) as exists_mock,
        ):
            cmd = sandbox._build_agent_user_cmd("lane-agent", inner, offline=False)

        exists_mock.assert_called_once_with(sandbox.SOCK)
        self.assertEqual(
            cmd,
            [
                *self._MOUNT_PREFIX,
                "sudo",
                "-n",
                "-u",
                "lane-agent",
                "-H",
                "env",
                "-i",
                "HOME=/home/lane-agent",
                "USER=lane-agent",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                "TERM=dumb",
                "bash",
                "-c",
                inner,
            ],
        )

    def test_root_with_offline_and_socket_nests_mount_around_net_around_sudo(self):
        """Nest mount unshare around net unshare around sudo when both apply."""
        inner = "cd /srv/work && python3 -V"
        with (
            mock.patch.object(sandbox.os, "geteuid", return_value=0),
            mock.patch.object(
                sandbox.os.path, "expanduser", return_value="/home/lane-agent"
            ),
            mock.patch.object(sandbox.os.path, "exists", return_value=True),
        ):
            cmd = sandbox._build_agent_user_cmd("lane-agent", inner, offline=True)

        self.assertEqual(
            cmd,
            [
                *self._MOUNT_PREFIX,
                "unshare",
                "--net",
                "sudo",
                "-n",
                "-u",
                "lane-agent",
                "-H",
                "env",
                "-i",
                "HOME=/home/lane-agent",
                "USER=lane-agent",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                "TERM=dumb",
                "bash",
                "-c",
                inner,
            ],
        )


class BuildAgentCmdTests(unittest.TestCase):
    """Verify _build_agent_cmd argv construction and privilege/namespace wrapping."""

    def test_single_user_fallback_scrubs_env_and_quotes_cwd(self):
        cfg = _make_cfg("/srv/sandbox", agent_user="")
        cwd = "/workspace/work dir/it's here"
        with mock.patch.dict(
            sandbox.os.environ,
            {"HOME": "/home/tester", "PATH": "/custom/bin:/usr/bin"},
            clear=True,
        ):
            cmd = sandbox._build_agent_cmd(cfg, "echo hi", cwd)

        self.assertEqual(
            cmd,
            [
                "env",
                "-i",
                "HOME=/home/tester",
                "PATH=/custom/bin:/usr/bin",
                "bash",
                "-c",
                f"cd {shlex.quote(cwd)} && echo hi",
            ],
        )

    def test_single_user_fallback_defaults_when_home_and_path_missing(self):
        cfg = _make_cfg("/srv/sandbox", agent_user="")
        with mock.patch.dict(sandbox.os.environ, {}, clear=True):
            cmd = sandbox._build_agent_cmd(cfg, "true", "/workspace/work")

        self.assertEqual(
            cmd,
            [
                "env",
                "-i",
                f"HOME={tempfile.gettempdir()}",
                "PATH=/usr/bin:/bin",
                "bash",
                "-c",
                "cd /workspace/work && true",
            ],
        )

    def test_agent_user_requires_root(self):
        cfg = _make_cfg("/srv/sandbox", agent_user="lane-agent")
        with (
            mock.patch.object(sandbox.os, "geteuid", return_value=1000),
            self.assertRaises(Rejected) as ctx,
        ):
            sandbox._build_agent_cmd(cfg, "true", "/workspace/work")
        self.assertEqual(ctx.exception.code, "agent_user_requires_root")

    def test_agent_user_as_root_without_offline_or_socket(self):
        cfg = _make_cfg("/srv/sandbox", agent_user="lane-agent")
        with (
            mock.patch.object(sandbox.os, "geteuid", return_value=0),
            mock.patch.object(
                sandbox.os.path, "expanduser", return_value="/home/lane-agent"
            ),
            mock.patch.object(
                sandbox.os.path, "exists", return_value=False
            ) as exists_mock,
        ):
            cmd = sandbox._build_agent_cmd(cfg, "echo ok", "/workspace/work dir")

        exists_mock.assert_called_once_with(sandbox.SOCK)
        self.assertEqual(
            cmd,
            [
                "sudo",
                "-n",
                "-u",
                "lane-agent",
                "-H",
                "env",
                "-i",
                "HOME=/home/lane-agent",
                "USER=lane-agent",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                "TERM=dumb",
                "bash",
                "-c",
                f"cd {shlex.quote('/workspace/work dir')} && echo ok",
            ],
        )

    def test_agent_user_as_root_offline_wraps_unshare_net(self):
        cfg = _make_cfg("/srv/sandbox", agent_user="lane-agent")
        with (
            mock.patch.object(sandbox.os, "geteuid", return_value=0),
            mock.patch.object(
                sandbox.os.path, "expanduser", return_value="/home/lane-agent"
            ),
            mock.patch.object(sandbox.os.path, "exists", return_value=False),
        ):
            cmd = sandbox._build_agent_cmd(
                cfg, "python3 -V", "/workspace/work", offline=True
            )

        self.assertEqual(cmd[:2], ["unshare", "--net"])
        self.assertEqual(cmd[2:5], ["sudo", "-n", "-u"])
        self.assertEqual(cmd[5], "lane-agent")
        self.assertEqual(cmd[-3:], ["bash", "-c", "cd /workspace/work && python3 -V"])

    def test_agent_user_as_root_with_socket_wraps_unshare_mount(self):
        cfg = _make_cfg("/srv/sandbox", agent_user="lane-agent")
        with (
            mock.patch.object(sandbox.os, "geteuid", return_value=0),
            mock.patch.object(
                sandbox.os.path, "expanduser", return_value="/home/lane-agent"
            ),
            mock.patch.object(
                sandbox.os.path, "exists", return_value=True
            ) as exists_mock,
        ):
            cmd = sandbox._build_agent_cmd(
                cfg, "echo ok", "/workspace/work", offline=False
            )

        exists_mock.assert_called_once_with(sandbox.SOCK)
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
        self.assertEqual(cmd[8:11], ["sudo", "-n", "-u"])
        self.assertNotIn("--net", cmd)


class AsAgentAndReapTests(unittest.TestCase):
    """Verify as_agent command construction, privilege checks, and process reaping."""

    def test_single_user_runs_scrubbed_env_and_calls_reap(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, agent_user="")
            expected = _proc(returncode=0, stdout="ok\n")
            with (
                mock.patch.object(
                    sandbox.subprocess, "run", return_value=expected
                ) as run_mock,
                mock.patch.object(sandbox, "reap_agent") as reap_mock,
            ):
                out = sandbox.as_agent(cfg, "echo ok", d, 30, stdin="payload")

            self.assertIs(out, expected)
            cmd = run_mock.call_args.args[0]
            self.assertEqual(cmd[:2], ["env", "-i"])
            self.assertEqual(cmd[-3:-1], ["bash", "-c"])
            self.assertIn("echo ok", cmd[-1])
            self.assertEqual(run_mock.call_args.kwargs["input"], "payload")
            self.assertEqual(run_mock.call_args.kwargs["timeout"], 30)
            self.assertFalse(run_mock.call_args.kwargs["check"])
            reap_mock.assert_called_once_with(cfg)

    def test_agent_user_requires_root(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, agent_user="agent")
            with (
                mock.patch.object(sandbox.os, "geteuid", return_value=1000),
                self.assertRaises(Rejected) as ctx,
            ):
                sandbox.as_agent(cfg, "true", d, 10)
            self.assertEqual(ctx.exception.code, "agent_user_requires_root")

    def test_agent_user_root_offline_and_sprite_socket_wraps_unshare(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, agent_user="agent")
            with (
                mock.patch.object(sandbox.os, "geteuid", return_value=0),
                mock.patch.object(sandbox.os.path, "exists", return_value=True),
                mock.patch.object(
                    sandbox.subprocess, "run", return_value=_proc()
                ) as run_mock,
                mock.patch.object(sandbox, "reap_agent") as reap_mock,
            ):
                sandbox.as_agent(cfg, "python3 -V", d, 20, offline=True)

            cmd = run_mock.call_args.args[0]
            self.assertEqual(
                cmd[:4], ["unshare", "--mount", "--propagation", "private"]
            )
            self.assertIn("unshare", cmd[4:])
            self.assertIn("--net", cmd)
            self.assertIn("sudo", cmd)
            self.assertIn("agent", cmd)
            reap_mock.assert_called_once_with(cfg)

    def test_reap_agent_noop_without_agent_user(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, agent_user="")
            with mock.patch.object(sandbox.subprocess, "run") as run_mock:
                sandbox.reap_agent(cfg)
            run_mock.assert_not_called()

    def test_reap_agent_stops_when_pgrep_reports_none(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, agent_user="agent")
            results = [_proc(0), _proc(0), _proc(0), _proc(1)]
            with (
                mock.patch.object(
                    sandbox.subprocess, "run", side_effect=results
                ) as run_mock,
                mock.patch.object(sandbox.time, "sleep") as sleep_mock,
            ):
                sandbox.reap_agent(cfg)
            self.assertEqual(run_mock.call_count, len(results))
            for call in run_mock.call_args_list:
                self.assertEqual(call.kwargs["timeout"], sandbox._REAP_CMD_TIMEOUT)
            sleep_mock.assert_called_once_with(sandbox._REAP_POLL_INTERVAL)

    def test_reap_agent_raises_when_processes_persist(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, agent_user="agent")
            with (
                mock.patch.object(sandbox.subprocess, "run", return_value=_proc(0)),
                mock.patch.object(sandbox.time, "sleep") as sleep_mock,
                self.assertRaises(Rejected) as ctx,
            ):
                sandbox.reap_agent(cfg)
            self.assertEqual(ctx.exception.code, "agent_processes_stuck")
            self.assertEqual(sleep_mock.call_count, sandbox._REAP_MAX_ATTEMPTS)

    def test_reap_agent_includes_stderr_diagnostic_when_processes_persist(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, agent_user="agent")
            responses = [
                _proc(1, stderr=b"pkill: operation not permitted\n"),
                _proc(0, stderr=b"pgrep: warning\n"),
            ] * sandbox._REAP_MAX_ATTEMPTS
            with (
                mock.patch.object(sandbox.subprocess, "run", side_effect=responses),
                mock.patch.object(sandbox.time, "sleep"),
                self.assertRaises(Rejected) as ctx,
            ):
                sandbox.reap_agent(cfg)
            self.assertEqual(ctx.exception.code, "agent_processes_stuck")
            self.assertIn("pkill: operation not permitted", str(ctx.exception))
            self.assertIn("pgrep: warning", str(ctx.exception))

    def test_reap_agent_retries_on_timeout_and_raises_stuck(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d, agent_user="agent")
            timeout_err = subprocess.TimeoutExpired(
                cmd=["pkill"], timeout=sandbox._REAP_CMD_TIMEOUT
            )
            with (
                mock.patch.object(
                    sandbox.subprocess, "run", side_effect=timeout_err
                ),
                mock.patch.object(sandbox.time, "sleep") as sleep_mock,
                self.assertRaises(Rejected) as ctx,
            ):
                sandbox.reap_agent(cfg)
            self.assertEqual(ctx.exception.code, "agent_processes_stuck")
            self.assertIn("timed out", str(ctx.exception))
            self.assertEqual(sleep_mock.call_count, sandbox._REAP_MAX_ATTEMPTS)


class ReapAttemptTests(unittest.TestCase):
    """Verify _reap_attempt single kill-and-probe outcomes and timeout state."""

    def setUp(self):
        self.pkill_cmd = ["pkill", "-KILL", "-u", "lane-agent"]
        self.pgrep_cmd = ["pgrep", "-u", "lane-agent"]

    def test_pgrep_nonzero_reports_reaped(self):
        """Return reaped=True with captured results when pgrep exits non-zero."""
        kill_res = _proc(0)
        probe_res = _proc(1)
        with mock.patch.object(
            sandbox.subprocess, "run", side_effect=[kill_res, probe_res]
        ) as run_mock:
            result = sandbox._reap_attempt(self.pkill_cmd, self.pgrep_cmd)

        self.assertEqual(result, (True, kill_res, probe_res, False))
        self.assertIs(result[1], kill_res)
        self.assertIs(result[2], probe_res)
        self.assertEqual(
            run_mock.call_args_list,
            [
                mock.call(
                    self.pkill_cmd,
                    check=False,
                    capture_output=True,
                    timeout=sandbox._REAP_CMD_TIMEOUT,
                ),
                mock.call(
                    self.pgrep_cmd,
                    check=False,
                    capture_output=True,
                    timeout=sandbox._REAP_CMD_TIMEOUT,
                ),
            ],
        )

    def test_pgrep_zero_reports_not_reaped(self):
        """Return reaped=False with captured results when pgrep finds processes."""
        kill_res = _proc(0)
        probe_res = _proc(0)
        with mock.patch.object(
            sandbox.subprocess, "run", side_effect=[kill_res, probe_res]
        ) as run_mock:
            result = sandbox._reap_attempt(self.pkill_cmd, self.pgrep_cmd)

        self.assertEqual(result, (False, kill_res, probe_res, False))
        self.assertIs(result[1], kill_res)
        self.assertIs(result[2], probe_res)
        self.assertEqual(run_mock.call_count, 2)

    def test_pkill_timeout_preserves_previous_results_without_calling_pgrep(self):
        """Return timed_out=True with prior results and skip pgrep on pkill timeout."""
        prev_kill = _proc(1, stderr=b"prior pkill stderr\n")
        prev_probe = _proc(0, stderr=b"prior pgrep stderr\n")
        timeout_err = subprocess.TimeoutExpired(
            cmd=self.pkill_cmd, timeout=sandbox._REAP_CMD_TIMEOUT
        )
        with mock.patch.object(
            sandbox.subprocess, "run", side_effect=timeout_err
        ) as run_mock:
            result = sandbox._reap_attempt(
                self.pkill_cmd,
                self.pgrep_cmd,
                last_kill=prev_kill,
                last_probe=prev_probe,
            )

        self.assertEqual(result, (False, prev_kill, prev_probe, True))
        self.assertIs(result[1], prev_kill)
        self.assertIs(result[2], prev_probe)
        run_mock.assert_called_once_with(
            self.pkill_cmd,
            check=False,
            capture_output=True,
            timeout=sandbox._REAP_CMD_TIMEOUT,
        )

    def test_pgrep_timeout_preserves_new_kill_and_previous_probe(self):
        """Keep the fresh pkill result and prior probe result when pgrep times out."""
        prev_kill = _proc(1, stderr=b"old pkill\n")
        prev_probe = _proc(0, stderr=b"old pgrep\n")
        new_kill = _proc(0, stderr=b"new pkill\n")
        timeout_err = subprocess.TimeoutExpired(
            cmd=self.pgrep_cmd, timeout=sandbox._REAP_CMD_TIMEOUT
        )
        with mock.patch.object(
            sandbox.subprocess, "run", side_effect=[new_kill, timeout_err]
        ) as run_mock:
            result = sandbox._reap_attempt(
                self.pkill_cmd,
                self.pgrep_cmd,
                last_kill=prev_kill,
                last_probe=prev_probe,
            )

        self.assertEqual(result, (False, new_kill, prev_probe, True))
        self.assertIs(result[1], new_kill)
        self.assertIs(result[2], prev_probe)
        self.assertEqual(
            run_mock.call_args_list,
            [
                mock.call(
                    self.pkill_cmd,
                    check=False,
                    capture_output=True,
                    timeout=sandbox._REAP_CMD_TIMEOUT,
                ),
                mock.call(
                    self.pgrep_cmd,
                    check=False,
                    capture_output=True,
                    timeout=sandbox._REAP_CMD_TIMEOUT,
                ),
            ],
        )


class RunCheckPhaseTests(unittest.TestCase):
    """Verify _run_check_phase isolation, chown, command assembly, and cleanup."""

    _ENV_PREFIX = (
        "export HOME=$(mktemp -d) PYTHONNOUSERSITE=1 "
        "PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1; "
    )

    def test_happy_path_without_agent_user(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            snap = os.path.join(d, "snap")
            sbx = os.path.join(d, "sandbox")
            os.makedirs(sbx)
            _init_repo(
                work,
                {"pkg/a.py": "value = 1\n", "pkg/obsolete.py": "old = True\n"},
            )
            os.makedirs(os.path.join(snap, "pkg"))
            pathlib.Path(snap, "pkg/a.py").write_text("value = 2\n", encoding="utf-8")
            cfg = _make_cfg(sbx, agent_user="", check_cmd="python3 -m unittest")
            expected = _proc(returncode=0, stdout="ok\n")
            observed = {}

            def fake_run_as(run_cfg, shell_cmd, cwd, timeout, offline=False):
                observed["args"] = (run_cfg, shell_cmd, cwd, timeout, offline)
                observed["pkg_a"] = pathlib.Path(cwd, "pkg/a.py").read_text(
                    encoding="utf-8"
                )
                observed["obsolete_exists"] = os.path.exists(
                    os.path.join(cwd, "pkg/obsolete.py")
                )
                return expected

            with mock.patch.object(sandbox.subprocess, "run") as run_mock:
                result = sandbox._run_check_phase(
                    cfg,
                    work,
                    snap,
                    ["pkg/a.py"],
                    ["pkg/obsolete.py"],
                    45,
                    fake_run_as,
                )

            self.assertIs(result, expected)
            run_mock.assert_not_called()
            run_cfg, shell_cmd, check_dir, timeout, offline = observed["args"]
            self.assertIs(run_cfg, cfg)
            self.assertEqual(shell_cmd, self._ENV_PREFIX + cfg.check_cmd)
            self.assertEqual(os.path.dirname(check_dir), sbx)
            self.assertRegex(os.path.basename(check_dir), r"^check-[0-9a-f]{24}$")
            self.assertEqual(timeout, 45)
            self.assertTrue(offline)
            self.assertEqual(observed["pkg_a"], "value = 2\n")
            self.assertFalse(observed["obsolete_exists"])
            self.assertFalse(os.path.exists(check_dir))

    def test_agent_user_chowns_check_dir_before_running_checks(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            snap = os.path.join(d, "snap")
            sbx = os.path.join(d, "sandbox")
            os.makedirs(sbx)
            _init_repo(work, {"pkg/a.py": "value = 1\n"})
            os.makedirs(os.path.join(snap, "pkg"))
            pathlib.Path(snap, "pkg/a.py").write_text("value = 2\n", encoding="utf-8")
            cfg = _make_cfg(sbx, agent_user="lane-agent")
            events = []
            real_apply = sandbox.tree.apply_changes

            def spy_apply(src, dst, files, gone):
                events.append(("apply", dst))
                return real_apply(src, dst, files, gone)

            def spy_chown(cmd, *, check=False, timeout=None):
                events.append(("chown", cmd, check, timeout))
                return _proc(0)

            def fake_run_as(run_cfg, shell_cmd, cwd, timeout, offline=False):
                events.append(("run_as", cwd, offline))
                return _proc(0)

            with (
                mock.patch.object(sandbox.tree, "apply_changes", side_effect=spy_apply),
                mock.patch.object(sandbox.subprocess, "run", side_effect=spy_chown),
            ):
                sandbox._run_check_phase(
                    cfg, work, snap, ["pkg/a.py"], [], 30, fake_run_as
                )

            self.assertEqual(
                [event[0] for event in events], ["apply", "chown", "run_as"]
            )
            check_dir = events[0][1]
            self.assertEqual(
                events[1],
                (
                    "chown",
                    ["chown", "-R", "lane-agent", check_dir],
                    True,
                    sandbox._CHOWN_TIMEOUT,
                ),
            )
            self.assertEqual(events[2], ("run_as", check_dir, True))
            self.assertFalse(os.path.exists(check_dir))

    def test_cleans_up_check_dir_when_apply_changes_raises(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            snap = os.path.join(d, "snap")
            sbx = os.path.join(d, "sandbox")
            os.makedirs(sbx)
            os.makedirs(snap)
            _init_repo(work, {"pkg/a.py": "value = 1\n"})
            cfg = _make_cfg(sbx, agent_user="")
            seen_dirs = []
            run_as = mock.Mock()

            def boom(src, dst, files, gone):
                seen_dirs.append((dst, os.path.isdir(dst)))
                raise RuntimeError("apply failed")

            with (
                mock.patch.object(sandbox.tree, "apply_changes", side_effect=boom),
                self.assertRaisesRegex(RuntimeError, "apply failed"),
            ):
                sandbox._run_check_phase(cfg, work, snap, ["pkg/a.py"], [], 30, run_as)

            self.assertEqual(len(seen_dirs), 1)
            check_dir, existed_during_call = seen_dirs[0]
            self.assertTrue(existed_during_call)
            self.assertFalse(os.path.exists(check_dir))
            run_as.assert_not_called()

    def test_cleans_up_check_dir_when_run_as_raises(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            snap = os.path.join(d, "snap")
            sbx = os.path.join(d, "sandbox")
            os.makedirs(sbx)
            os.makedirs(os.path.join(snap, "pkg"))
            _init_repo(work, {"pkg/a.py": "value = 1\n"})
            pathlib.Path(snap, "pkg/a.py").write_text("value = 2\n", encoding="utf-8")
            cfg = _make_cfg(sbx, agent_user="")
            seen_dirs = []

            def failing_run_as(run_cfg, shell_cmd, cwd, timeout, offline=False):
                seen_dirs.append((cwd, os.path.isdir(cwd)))
                raise RuntimeError("runner failed")

            with self.assertRaisesRegex(RuntimeError, "runner failed"):
                sandbox._run_check_phase(
                    cfg, work, snap, ["pkg/a.py"], [], 30, failing_run_as
                )

            self.assertEqual(len(seen_dirs), 1)
            check_dir, existed_during_call = seen_dirs[0]
            self.assertTrue(existed_during_call)
            self.assertFalse(os.path.exists(check_dir))


class ProveRedGreenTests(unittest.TestCase):
    """Verify prove_red_green phase orchestration and cleanup."""

    def test_rejects_when_no_tests_added_or_modified(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = _make_cfg(d)
            with self.assertRaises(Rejected) as ctx:
                sandbox.prove_red_green(
                    cfg,
                    d,
                    d,
                    ["pkg/a.py"],
                    ["tests/test_old.py"],
                    ["tests/test_old.py"],
                    30,
                )
            self.assertEqual(ctx.exception.code, "missing_tests")

    def test_runs_red_then_green_in_opaque_dirs_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            snap = os.path.join(d, "snap")
            sbx = os.path.join(d, "sandbox")
            os.makedirs(sbx)
            _init_repo(work, {"pkg/a.py": "def f():\n    return 1\n"})
            os.makedirs(os.path.join(snap, "pkg"))
            os.makedirs(os.path.join(snap, "tests"))
            pathlib.Path(snap, "pkg/a.py").write_text(
                "def f():\n    return 2\n", encoding="utf-8"
            )
            pathlib.Path(snap, "tests/test_a.py").write_text(
                "import unittest\n", encoding="utf-8"
            )
            cfg = _make_cfg(sbx, agent_user="agent")
            seen = []

            def fake_runner(run_cfg, shell_cmd, cwd, timeout, offline=False):
                seen.append(
                    (
                        cwd,
                        offline,
                        pathlib.Path(cwd, "pkg/a.py").read_text(encoding="utf-8"),
                        os.path.isfile(os.path.join(cwd, "tests/test_a.py")),
                    )
                )
                if len(seen) == 1:
                    return _proc(1, stderr=_summary(2, "FAILED", "failures=1"))
                return _proc(0, stderr=_summary(2, "OK"))

            with mock.patch.object(sandbox.subprocess, "run") as chown_mock:
                sandbox.prove_red_green(
                    cfg,
                    work,
                    snap,
                    ["pkg/a.py", "tests/test_a.py"],
                    [],
                    ["tests/test_a.py"],
                    45,
                    runner=fake_runner,
                )

            self.assertEqual(len(seen), 2)
            red_cwd, red_offline, red_pkg, red_has_test = seen[0]
            green_cwd, green_offline, green_pkg, green_has_test = seen[1]
            self.assertTrue(red_offline)
            self.assertTrue(green_offline)
            self.assertNotEqual(red_cwd, green_cwd)
            self.assertRegex(os.path.basename(red_cwd), r"^check-[0-9a-f]{24}$")
            self.assertRegex(os.path.basename(green_cwd), r"^check-[0-9a-f]{24}$")
            self.assertIn("return 1", red_pkg)
            self.assertTrue(red_has_test)
            self.assertIn("return 2", green_pkg)
            self.assertTrue(green_has_test)
            self.assertFalse(os.path.exists(red_cwd))
            self.assertFalse(os.path.exists(green_cwd))
            self.assertEqual(chown_mock.call_count, 2)


class TickBoundaryTests(unittest.TestCase):
    """Verify legacy sandbox/tree wrappers are retired from lane.tick."""

    def test_tick_does_not_reexport_retired_sandbox_or_tree_symbols(self):
        for name in (
            "as_agent",
            "reap_agent",
            "prove_red_green",
            "tree_copy",
            "_DIFF_CHUNK_SIZE",
            "_files_equal",
            "diff_trees",
            "_read_nofollow",
            "snapshot",
            "_inside",
            "apply_changes",
            "sync_back",
        ):
            with self.subTest(symbol=name):
                self.assertFalse(hasattr(tick, name))

    def test_tree_diff_trees_honors_files_equal_patch(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            _init_repo(work, {"pkg/a.py": "abc\n"})
            tree.tree_copy(work, agent)
            with mock.patch.object(
                tree, "_files_equal", return_value=False
            ) as eq_mock:
                changed, deleted = tree.diff_trees(agent, work)
            self.assertEqual((changed, deleted), (["pkg/a.py"], []))
            eq_mock.assert_called_once()

    def test_sandbox_prove_red_green_honors_as_agent_patch(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            snap = os.path.join(d, "snap")
            sbx = os.path.join(d, "sandbox")
            os.makedirs(sbx)
            _init_repo(work, {"pkg/a.py": "a = 1\n"})
            os.makedirs(os.path.join(snap, "pkg"))
            os.makedirs(os.path.join(snap, "tests"))
            pathlib.Path(snap, "pkg/a.py").write_text("a = 2\n", encoding="utf-8")
            pathlib.Path(snap, "tests/test_a.py").write_text(
                "x = 1\n", encoding="utf-8"
            )
            cfg = _make_cfg(sbx)
            responses = [
                _proc(1, stderr=_summary(1, "FAILED", "failures=1")),
                _proc(0, stderr=_summary(1, "OK")),
            ]
            with mock.patch.object(
                sandbox, "as_agent", side_effect=responses
            ) as agent_mock:
                sandbox.prove_red_green(
                    cfg,
                    work,
                    snap,
                    ["pkg/a.py", "tests/test_a.py"],
                    [],
                    ["tests/test_a.py"],
                    30,
                )
            self.assertEqual(agent_mock.call_count, 2)
            self.assertTrue(
                re.fullmatch(
                    r"check-[0-9a-f]{24}",
                    os.path.basename(agent_mock.call_args_list[0].args[2]),
                )
            )


class RedThenGreen(unittest.TestCase):
    """The lane re-runs the agent's new test on the base commit itself."""

    CHECK = "python3 -m unittest discover -s tests -t ."

    def repo(self, root):
        def git(*args):
            gitops.git(args, root, ident=("t", "t@t"))

        pathlib.Path(root, "pkg").mkdir()
        pathlib.Path(root, "tests").mkdir()
        pathlib.Path(root, "pkg/__init__.py").write_text("")
        pathlib.Path(root, "tests/__init__.py").write_text("")
        pathlib.Path(root, "pkg/m.py").write_text("def double(x):\n    return x + x + 1\n")
        git("init", "-q")
        git("add", "-A")
        git("commit", "-qm", "base")
        return git

    def add_test(self, root):
        pathlib.Path(root, "tests/test_m.py").write_text(
            "import unittest\nfrom pkg.m import double\n\n"
            "class T(unittest.TestCase):\n    def test_double(self):\n"
            "        self.assertEqual(double(2), 4)\n")

    def cfg(self):
        self.sandbox = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.sandbox, ignore_errors=True))
        return config.load({"LANE_REPO": "o/r", "LANE_APP_ID": "1", "LANE_SANDBOX": self.sandbox,
                            "LANE_INSTALLATION_ID": "2", "LANE_CHECK_CMD": self.CHECK})

    def agent_copy(self, d):
        root, agent = os.path.join(d, "clone"), os.path.join(d, "agent")
        os.mkdir(root)
        self.repo(root)
        tree.tree_copy(root, agent)
        return root, agent

    def test_accepts_red_then_green_and_syncs_back(self):
        with tempfile.TemporaryDirectory() as d:
            root, agent = self.agent_copy(d)
            self.add_test(agent)
            pathlib.Path(agent, "pkg/m.py").write_text("def double(x):\n    return x + x\n")
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            self.assertEqual((changed, deleted), (["pkg/m.py", "tests/test_m.py"], []))
            sandbox.prove_red_green(
                self.cfg(), root, root + ".snap", changed, deleted,
                ["tests/test_m.py"], 60,
            )
            tree.sync_back(root + ".snap", root, changed, deleted)
            self.assertEqual(sorted(tick.changed_files(root)), changed)

    def test_rejects_a_test_that_passes_without_the_fix(self):
        with tempfile.TemporaryDirectory() as d:
            root, agent = self.agent_copy(d)
            pathlib.Path(agent, "tests/test_m.py").write_text(
                "import unittest\n\nclass T(unittest.TestCase):\n"
                "    def test_nothing(self):\n        self.assertTrue(True)\n")
            pathlib.Path(agent, "pkg/m.py").write_text("def double(x):\n    return x + x\n")
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            with self.assertRaises(tick.Rejected):
                sandbox.prove_red_green(
                    self.cfg(), root, root + ".snap", changed, deleted,
                    ["tests/test_m.py"], 60,
                )

    def test_rejects_a_fix_that_stays_red(self):
        with tempfile.TemporaryDirectory() as d:
            root, agent = self.agent_copy(d)
            self.add_test(agent)
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            with self.assertRaises(tick.Rejected):
                sandbox.prove_red_green(
                    self.cfg(), root, root + ".snap", changed, deleted,
                    ["tests/test_m.py"], 60,
                )

    def test_blocks_root_unittest_shadowing_while_importing_repo_packages(self):
        with tempfile.TemporaryDirectory() as d:
            root, agent = self.agent_copy(d)
            self.add_test(agent)
            # Attacker tries to shadow stdlib unittest with a fake module that exits 0.
            pathlib.Path(agent, "unittest.py").write_text("import sys\nsys.exit(0)\n")
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            # pkg/m.py is still buggy, so stdlib unittest must fail in green despite ./unittest.py.
            with self.assertRaises(tick.Rejected):
                sandbox.prove_red_green(
                    self.cfg(), root, root + ".snap", changed, deleted,
                    ["tests/test_m.py"], 60,
                )

            # With the real fix, pkg.m still imports properly under safe path isolation.
            pathlib.Path(agent, "pkg/m.py").write_text("def double(x):\n    return x + x\n")
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            sandbox.prove_red_green(
                self.cfg(), root, root + ".snap", changed, deleted,
                ["tests/test_m.py"], 60,
            )

    def test_uses_opaque_phase_directory_names(self):
        with tempfile.TemporaryDirectory() as d:
            root, agent = self.agent_copy(d)
            self.add_test(agent)
            pathlib.Path(agent, "pkg/m.py").write_text("def double(x):\n    return x + x\n")
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            seen_cwds = []
            real_as_agent = sandbox.as_agent

            def spy_as_agent(cfg, shell_cmd, cwd, timeout, stdin=None, offline=False):
                seen_cwds.append(cwd)
                return real_as_agent(cfg, shell_cmd, cwd, timeout, stdin=stdin, offline=offline)

            with mock.patch.object(
                sandbox, "as_agent", side_effect=spy_as_agent
            ):
                sandbox.prove_red_green(
                    self.cfg(), root, root + ".snap", changed, deleted,
                    ["tests/test_m.py"], 60,
                )

            self.assertEqual(len(seen_cwds), 2)
            self.assertNotEqual(seen_cwds[0], seen_cwds[1])
            for cwd in seen_cwds:
                base = os.path.basename(cwd).lower()
                self.assertNotIn("red", base)
                self.assertNotIn("green", base)

    def test_rejects_phase_sniffing_test_on_cwd(self):
        with tempfile.TemporaryDirectory() as d:
            root, agent = self.agent_copy(d)
            pathlib.Path(agent, "tests/test_m.py").write_text(
                "import os, unittest\n\nclass T(unittest.TestCase):\n"
                "    def test_phase(self):\n"
                "        self.assertIn('green', os.getcwd().lower())\n")
            pathlib.Path(agent, "pkg/m.py").write_text("def double(x):\n    return x + x\n")
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            with self.assertRaises(tick.Rejected):
                sandbox.prove_red_green(
                    self.cfg(), root, root + ".snap", changed, deleted,
                    ["tests/test_m.py"], 60,
                )

    def test_rejects_zero_test_runs(self):
        with tempfile.TemporaryDirectory() as d:
            root, agent = self.agent_copy(d)
            pathlib.Path(agent, "tests/test_m.py").write_text("# no tests here\n")
            pathlib.Path(agent, "pkg/m.py").write_text("def double(x):\n    return x + x\n")
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            with self.assertRaises(tick.Rejected) as ctx:
                sandbox.prove_red_green(
                    self.cfg(), root, root + ".snap", changed, deleted,
                    ["tests/test_m.py"], 60,
                )
            self.assertEqual(ctx.exception.code, "red_check_invalid")
            self.assertIn("ran 0 unittest cases", str(ctx.exception))

    def test_rejects_raw_exit_without_unittest_summary(self):
        with tempfile.TemporaryDirectory() as d:
            root, agent = self.agent_copy(d)
            pathlib.Path(agent, "tests/test_m.py").write_text(
                "import os\nfrom pkg.m import double\n"
                "os._exit(0 if double(2) == 4 else 1)\n")
            pathlib.Path(agent, "pkg/m.py").write_text("def double(x):\n    return x + x\n")
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            with self.assertRaises(tick.Rejected) as ctx:
                sandbox.prove_red_green(
                    self.cfg(), root, root + ".snap", changed, deleted,
                    ["tests/test_m.py"], 60,
                )
            self.assertEqual(ctx.exception.code, "red_check_invalid")
            self.assertIn("parseable unittest summary", str(ctx.exception))

    def test_rejects_skipped_and_expected_failure_tests_in_green(self):
        for body in (
            (
                "import unittest\nfrom pkg.m import double\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_double(self):\n"
                "        if double(2) == 4:\n"
                "            self.skipTest('skip in green')\n"
                "        self.fail('red')\n"
            ),
            (
                "import unittest\nfrom pkg.m import double\n\n"
                "class T(unittest.TestCase):\n"
                "    @unittest.expectedFailure\n"
                "    def test_double(self):\n"
                "        self.assertEqual(double(2), 5)\n"
            ),
        ):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as d:
                root, agent = self.agent_copy(d)
                pathlib.Path(agent, "tests/test_m.py").write_text(body)
                pathlib.Path(agent, "pkg/m.py").write_text("def double(x):\n    return x + x\n")
                changed, deleted = tree.snapshot(agent, root, root + ".snap")
                with self.assertRaises(tick.Rejected):
                    sandbox.prove_red_green(
                        self.cfg(), root, root + ".snap", changed, deleted,
                        ["tests/test_m.py"], 60,
                    )

    def test_rejects_fewer_tests_running_in_green_than_red(self):
        with tempfile.TemporaryDirectory() as d:
            root, agent = self.agent_copy(d)
            pathlib.Path(agent, "tests/test_m.py").write_text(
                "import unittest\nfrom pkg.m import double\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_always(self):\n"
                "        self.assertTrue(True)\n"
                "    if double(2) != 4:\n"
                "        def test_only_red(self):\n"
                "            self.fail('red only')\n")
            pathlib.Path(agent, "pkg/m.py").write_text("def double(x):\n    return x + x\n")
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            with self.assertRaises(tick.Rejected):
                sandbox.prove_red_green(
                    self.cfg(), root, root + ".snap", changed, deleted,
                    ["tests/test_m.py"], 60,
                )

    def test_handles_deleted_test_files_without_file_not_found(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "clone")
            agent = os.path.join(d, "agent")
            os.mkdir(root)
            git = self.repo(root)
            pathlib.Path(root, "tests/test_old.py").write_text(
                "import unittest\n\nclass Old(unittest.TestCase):\n"
                "    def test_ok(self):\n        self.assertTrue(True)\n")
            git("add", "-A")
            git("commit", "-qm", "add old test")
            tree.tree_copy(root, agent)

            # Deleting a test file without adding/modifying any test is rejected cleanly.
            os.unlink(os.path.join(agent, "tests/test_old.py"))
            pathlib.Path(agent, "pkg/m.py").write_text("def double(x):\n    return x + x\n")
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            with self.assertRaises(tick.Rejected):
                sandbox.prove_red_green(
                    self.cfg(), root, root + ".snap", changed, deleted,
                    ["tests/test_old.py"], 60,
                )

            # Deleting an old test file while adding a new failing-then-passing test works cleanly.
            self.add_test(agent)
            changed, deleted = tree.snapshot(agent, root, root + ".snap")
            tests, _ = tick.split_changes(changed + deleted, deleted)
            sandbox.prove_red_green(
                self.cfg(), root, root + ".snap", changed, deleted, tests, 60
            )


if __name__ == "__main__":
    unittest.main()
