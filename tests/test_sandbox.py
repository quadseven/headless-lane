"""Unit tests for lane.sandbox helpers and lane.tick backwards-compat exports."""

import os
import pathlib
import re
import stat
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from lane import gitops, sandbox, tick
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


class TreeCopyAndFilesEqualTests(unittest.TestCase):
    """Verify tree_copy, _files_equal, and _read_nofollow filesystem helpers."""

    def test_tree_copy_replaces_dst_and_excludes_git(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src")
            dst = os.path.join(d, "dst")
            _init_repo(src, {"pkg/a.py": "x = 1\n"})
            os.makedirs(dst)
            pathlib.Path(dst, "stale.txt").write_text("old", encoding="utf-8")

            sandbox.tree_copy(src, dst)

            self.assertTrue(os.path.isfile(os.path.join(dst, "pkg/a.py")))
            self.assertFalse(os.path.exists(os.path.join(dst, ".git")))
            self.assertFalse(os.path.exists(os.path.join(dst, "stale.txt")))

    def test_files_equal_handles_chunks_and_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            a = pathlib.Path(d, "a.bin")
            b = pathlib.Path(d, "b.bin")
            link = pathlib.Path(d, "link.bin")
            a.write_bytes(b"abcd" * 10)
            b.write_bytes(b"abcd" * 10)
            self.assertTrue(sandbox._files_equal(str(a), str(b), chunk_size=8))

            b.write_bytes(b"abcd" * 9 + b"abcX")
            self.assertFalse(sandbox._files_equal(str(a), str(b), chunk_size=8))

            a.write_bytes(b"")
            b.write_bytes(b"nonempty")
            self.assertFalse(sandbox._files_equal(str(a), str(b), chunk_size=8))
            self.assertFalse(sandbox._files_equal(str(b), str(a), chunk_size=8))
            b.write_bytes(b"")
            self.assertTrue(sandbox._files_equal(str(a), str(b), chunk_size=8))

            os.symlink(a, link)
            with self.assertRaises(OSError):
                sandbox._files_equal(str(a), str(link), chunk_size=8)

    def test_read_nofollow_reads_regular_file_and_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            regular = pathlib.Path(d, "data.txt")
            regular.write_bytes(b"hello")
            self.assertEqual(sandbox._read_nofollow(str(regular)), b"hello")

            link = pathlib.Path(d, "data.link")
            os.symlink(regular, link)
            with self.assertRaises(OSError):
                sandbox._read_nofollow(str(link))


class DiffTreesAndSnapshotTests(unittest.TestCase):
    """Verify diff_trees, snapshot, _inside, apply_changes, and sync_back."""

    def test_diff_trees_detects_changed_new_deleted_and_ignores_bytecode(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            _init_repo(
                work,
                {
                    "pkg/keep.py": "keep = 1\n",
                    "pkg/edit.py": "val = 1\n",
                    "pkg/drop.py": "gone = 1\n",
                },
            )
            sandbox.tree_copy(work, agent)
            pathlib.Path(agent, "pkg/edit.py").write_text("val = 2\n", encoding="utf-8")
            pathlib.Path(agent, "pkg/add.py").write_text("new = 1\n", encoding="utf-8")
            os.unlink(os.path.join(agent, "pkg/drop.py"))
            os.makedirs(os.path.join(agent, "pkg/__pycache__"))
            pathlib.Path(agent, "pkg/__pycache__/keep.cpython-312.pyc").write_bytes(
                b"\x00"
            )
            pathlib.Path(agent, "pkg/keep.pyc").write_bytes(b"\x00")

            changed, deleted = sandbox.diff_trees(agent, work)
            self.assertEqual(changed, ["pkg/add.py", "pkg/edit.py"])
            self.assertEqual(deleted, ["pkg/drop.py"])

    def test_diff_trees_rejects_git_symlinks_hardlinks_and_fifos(self):
        cases = [
            (
                "git_dir",
                lambda a: os.makedirs(os.path.join(a, ".git")),
                "agent_created_git_path",
            ),
            (
                "git_file",
                lambda a: pathlib.Path(a, "pkg/.git").write_text("x", encoding="utf-8"),
                "agent_created_git_path",
            ),
            (
                "symlink_dir",
                lambda a: os.symlink(
                    os.path.join(a, "pkg"), os.path.join(a, "pkg_link")
                ),
                "agent_created_symlink",
            ),
            (
                "symlink_file",
                lambda a: os.symlink(
                    os.path.join(a, "pkg/a.py"), os.path.join(a, "pkg/b.py")
                ),
                "agent_created_symlink",
            ),
            (
                "hardlink",
                lambda a: os.link(
                    os.path.join(a, "pkg/a.py"), os.path.join(a, "pkg/hard.py")
                ),
                "agent_special_file",
            ),
            (
                "fifo",
                lambda a: os.mkfifo(os.path.join(a, "pkg/pipe")),
                "agent_special_file",
            ),
        ]
        for label, plant, expected_code in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as d:
                work = os.path.join(d, "work")
                agent = os.path.join(d, "agent")
                _init_repo(work, {"pkg/a.py": "a = 1\n"})
                sandbox.tree_copy(work, agent)
                plant(agent)
                with self.assertRaises(Rejected) as ctx:
                    sandbox.diff_trees(agent, work)
                self.assertEqual(ctx.exception.code, expected_code)

    def test_snapshot_copies_changes_and_chowns_when_root(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            snap = os.path.join(d, "snap")
            _init_repo(work, {"pkg/a.py": "a = 1\n"})
            sandbox.tree_copy(work, agent)
            pathlib.Path(agent, "pkg/a.py").write_text("a = 2\n", encoding="utf-8")

            real_run = sandbox.subprocess.run
            chown_calls = []

            def fake_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "chown":
                    chown_calls.append((cmd, kwargs))
                    return _proc(0)
                return real_run(cmd, *args, **kwargs)

            with (
                mock.patch.object(sandbox.os, "geteuid", return_value=0),
                mock.patch.object(sandbox.subprocess, "run", side_effect=fake_run),
            ):
                changed, deleted = sandbox.snapshot(agent, work, snap)

            self.assertEqual((changed, deleted), (["pkg/a.py"], []))
            self.assertEqual(
                pathlib.Path(snap, "pkg/a.py").read_text(encoding="utf-8"),
                "a = 2\n",
            )
            snap_mode = stat.S_IMODE(os.stat(snap).st_mode)
            self.assertEqual(snap_mode, sandbox._SNAP_DIR_MODE)
            self.assertEqual(snap_mode & 0o077, 0)
            self.assertEqual(len(chown_calls), 1)
            chown_cmd, chown_kwargs = chown_calls[0]
            self.assertEqual(chown_cmd[0], "chown")
            self.assertIn("-R", chown_cmd)
            self.assertIn("-h", chown_cmd)
            self.assertIn("0:0", chown_cmd)
            self.assertEqual(chown_cmd[-1], agent)
            self.assertTrue(chown_kwargs.get("check"))

    def test_snapshot_rejects_realpath_outside_agent_dir(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            snap = os.path.join(d, "snap")
            outside = os.path.join(d, "outside.py")
            _init_repo(work, {"pkg/a.py": "a = 1\n"})
            sandbox.tree_copy(work, agent)
            pathlib.Path(agent, "pkg/a.py").write_text("a = 2\n", encoding="utf-8")

            real_realpath = os.path.realpath

            def fake_realpath(path):
                if str(path).endswith("pkg/a.py"):
                    return outside
                return real_realpath(path)

            with (
                mock.patch.object(
                    sandbox.os.path, "realpath", side_effect=fake_realpath
                ),
                self.assertRaises(Rejected) as ctx,
            ):
                sandbox.snapshot(agent, work, snap)
            self.assertEqual(ctx.exception.code, "path_outside_agent_copy")

    def test_inside_apply_changes_and_sync_back(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src")
            dst = os.path.join(d, "dst")
            os.makedirs(os.path.join(src, "pkg"))
            os.makedirs(os.path.join(dst, "pkg"))
            pathlib.Path(src, "pkg/new.py").write_bytes(b"new\n")
            pathlib.Path(dst, "pkg/old.py").write_bytes(b"old\n")

            sandbox.sync_back(src, dst, ["pkg/new.py"], ["pkg/old.py", "pkg/absent.py"])

            self.assertEqual(pathlib.Path(dst, "pkg/new.py").read_bytes(), b"new\n")
            self.assertFalse(os.path.exists(os.path.join(dst, "pkg/old.py")))

            with self.assertRaises(Rejected) as esc:
                sandbox._inside(dst, "../escape.py")
            self.assertEqual(esc.exception.code, "path_escapes_tree")

            link = pathlib.Path(dst, "pkg/link.py")
            os.symlink(pathlib.Path(dst, "pkg/new.py"), link)
            with self.assertRaises(Rejected) as sym:
                sandbox._inside(dst, "pkg/link.py")
            self.assertEqual(sym.exception.code, "path_is_symlink")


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


class TickBackwardsCompatibilityTests(unittest.TestCase):
    """Verify lane.tick re-exports and monkeypatch seams remain intact."""

    def test_tick_reexports_sandbox_symbols(self):
        for name in (
            "reap_agent",
            "tree_copy",
            "_DIFF_CHUNK_SIZE",
            "_files_equal",
            "_read_nofollow",
            "_inside",
            "apply_changes",
            "sync_back",
        ):
            with self.subTest(symbol=name):
                self.assertIs(getattr(tick, name), getattr(sandbox, name))
        for name in ("as_agent", "diff_trees", "snapshot", "prove_red_green"):
            with self.subTest(wrapper=name):
                self.assertTrue(callable(getattr(tick, name)))

    def test_tick_diff_trees_honors_files_equal_patch(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            _init_repo(work, {"pkg/a.py": "abc\n"})
            sandbox.tree_copy(work, agent)
            with mock.patch.object(tick, "_files_equal", return_value=False) as eq_mock:
                changed, deleted = tick.diff_trees(agent, work)
            self.assertEqual((changed, deleted), (["pkg/a.py"], []))
            eq_mock.assert_called_once()

    def test_tick_prove_red_green_honors_as_agent_patch(self):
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
                tick, "as_agent", side_effect=responses
            ) as agent_mock:
                tick.prove_red_green(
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
