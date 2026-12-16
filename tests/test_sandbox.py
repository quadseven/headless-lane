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

from lane import gitops, sandbox, tick, tree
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


if __name__ == "__main__":
    unittest.main()
