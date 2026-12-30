"""Unit tests for lane.tree filesystem helpers and module boundaries."""

import errno
import os
import pathlib
import shutil
import stat
import tempfile
import types
import unittest
from unittest import mock

from lane import gitops, sandbox, tree
from lane.errors import Rejected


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


class TreeCopyTests(unittest.TestCase):
    """Verify tree_copy replaces dst and excludes .git metadata."""

    def test_tree_copy_replaces_dst_and_excludes_git(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src")
            dst = os.path.join(d, "dst")
            _init_repo(src, {"pkg/mod.py": "x = 1\n", "README.txt": "hi\n"})
            os.makedirs(dst)
            pathlib.Path(dst, "stale.txt").write_text("stale", encoding="utf-8")

            tree.tree_copy(src, dst)

            self.assertEqual(
                pathlib.Path(dst, "pkg/mod.py").read_text(encoding="utf-8"),
                "x = 1\n",
            )
            self.assertEqual(
                pathlib.Path(dst, "README.txt").read_text(encoding="utf-8"),
                "hi\n",
            )
            self.assertFalse(os.path.exists(os.path.join(dst, ".git")))
            self.assertFalse(os.path.exists(os.path.join(dst, "stale.txt")))


class FilesEqualTests(unittest.TestCase):
    """Verify _files_equal chunked comparisons and O_NOFOLLOW protection."""

    def test_files_equal_handles_multi_chunk_and_empty_files(self):
        with tempfile.TemporaryDirectory() as d:
            a = pathlib.Path(d, "a.bin")
            b = pathlib.Path(d, "b.bin")

            a.write_bytes(b"01234567" * 5)
            b.write_bytes(b"01234567" * 5)
            self.assertTrue(tree._files_equal(str(a), str(b), chunk_size=8))

            b.write_bytes(b"01234567" * 4 + b"0123456X")
            self.assertFalse(tree._files_equal(str(a), str(b), chunk_size=8))

            a.write_bytes(b"")
            b.write_bytes(b"data")
            self.assertFalse(tree._files_equal(str(a), str(b), chunk_size=8))
            self.assertFalse(tree._files_equal(str(b), str(a), chunk_size=8))

            b.write_bytes(b"")
            self.assertTrue(tree._files_equal(str(a), str(b), chunk_size=8))

    def test_files_equal_rejects_symlink_agent_path(self):
        with tempfile.TemporaryDirectory() as d:
            regular = pathlib.Path(d, "regular.bin")
            link = pathlib.Path(d, "link.bin")
            regular.write_bytes(b"payload")
            os.symlink(regular, link)

            with self.assertRaises(OSError):
                tree._files_equal(str(regular), str(link), chunk_size=4)


class DiffTreesTests(unittest.TestCase):
    """Verify diff_trees change detection, bytecode skips, guards, and seams."""

    def test_diff_trees_detects_changed_new_deleted_and_skips_bytecode(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            _init_repo(
                work,
                {
                    "pkg/keep.py": "keep = 1\n",
                    "pkg/edit.py": "val = 1\n",
                    "pkg/drop.py": "gone = 1\n",
                    "pkg/empty.py": "",
                },
            )
            tree.tree_copy(work, agent)
            pathlib.Path(agent, "pkg/edit.py").write_text("val = 2\n", encoding="utf-8")
            pathlib.Path(agent, "pkg/add.py").write_text("new = 1\n", encoding="utf-8")
            os.unlink(os.path.join(agent, "pkg/drop.py"))
            os.makedirs(os.path.join(agent, "pkg/__pycache__"))
            pathlib.Path(agent, "pkg/__pycache__/keep.cpython-312.pyc").write_bytes(
                b"\x00"
            )
            pathlib.Path(agent, "pkg/keep.pyc").write_bytes(b"\x00")
            pathlib.Path(agent, "pkg/keep.pyo").write_bytes(b"\x00")

            changed, deleted = tree.diff_trees(agent, work)
            self.assertEqual(changed, ["pkg/add.py", "pkg/edit.py"])
            self.assertEqual(deleted, ["pkg/drop.py"])

    def test_diff_trees_rejects_git_symlinks_hardlinks_and_special_files(self):
        cases = [
            (
                "root_git_dir",
                lambda a: os.makedirs(os.path.join(a, ".git")),
                "agent_created_git_path",
            ),
            (
                "nested_git_dir",
                lambda a: os.makedirs(os.path.join(a, "pkg/.git")),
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
                    os.path.join(a, "pkg/a.py"), os.path.join(a, "pkg/sym.py")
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
                tree.tree_copy(work, agent)
                plant(agent)
                with self.assertRaises(Rejected) as ctx:
                    tree.diff_trees(agent, work)
                self.assertEqual(ctx.exception.code, expected_code)

    def test_diff_trees_honors_injectable_files_equal_and_git_fn(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            os.makedirs(os.path.join(work, "pkg"))
            os.makedirs(os.path.join(agent, "pkg"))
            pathlib.Path(work, "pkg/same_size.py").write_text("aaaa", encoding="utf-8")
            pathlib.Path(agent, "pkg/same_size.py").write_text("aaaa", encoding="utf-8")
            pathlib.Path(work, "pkg/diff_size.py").write_text("a", encoding="utf-8")
            pathlib.Path(agent, "pkg/diff_size.py").write_text("ab", encoding="utf-8")

            eq_calls = []

            def fake_eq(work_path, agent_path):
                eq_calls.append((work_path, agent_path))
                return False

            def fake_git(args, cwd):
                self.assertEqual(args, ["ls-files", "-z"])
                self.assertEqual(cwd, work)
                return "pkg/same_size.py\0pkg/diff_size.py\0pkg/removed.py\0"

            changed, deleted = tree.diff_trees(
                agent, work, files_equal=fake_eq, git_fn=fake_git
            )

            self.assertEqual(changed, ["pkg/diff_size.py", "pkg/same_size.py"])
            self.assertEqual(deleted, ["pkg/removed.py"])
            # Only same_size.py triggers files_equal; diff_size.py checks size.
            self.assertEqual(len(eq_calls), 1)
            self.assertTrue(eq_calls[0][1].endswith("pkg/same_size.py"))


class ReadNofollowAndSnapshotTests(unittest.TestCase):
    """Verify _read_nofollow and snapshot staging permissions, chown, and guards."""

    def test_read_nofollow_reads_regular_file_and_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            regular = pathlib.Path(d, "file.bin")
            regular.write_bytes(b"hello world")
            self.assertEqual(tree._read_nofollow(str(regular)), b"hello world")

            link = pathlib.Path(d, "file.link")
            os.symlink(regular, link)
            with self.assertRaises(OSError):
                tree._read_nofollow(str(link))

    def test_snapshot_stages_changes_sets_permissions_and_chowns_when_root(self):
        """Verify snapshot stages changes, restricts permissions, and chowns as root."""
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            snap = os.path.join(d, "snap")
            _init_repo(work, {"pkg/a.py": "a = 1\n", "pkg/b.py": "b = 1\n"})
            tree.tree_copy(work, agent)
            pathlib.Path(agent, "pkg/a.py").write_text("a = 2\n", encoding="utf-8")
            os.unlink(os.path.join(agent, "pkg/b.py"))
            os.makedirs(snap)
            pathlib.Path(snap, "stale.txt").write_text("old", encoding="utf-8")

            real_run = tree.subprocess.run
            chown_calls = []

            def fake_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "chown":
                    chown_calls.append((cmd, kwargs))
                    return types.SimpleNamespace(returncode=0)
                return real_run(cmd, *args, **kwargs)

            with (
                mock.patch.object(tree.os, "geteuid", return_value=0),
                mock.patch.object(tree.subprocess, "run", side_effect=fake_run),
            ):
                changed, deleted = tree.snapshot(agent, work, snap)

            self.assertEqual(changed, ["pkg/a.py"])
            self.assertEqual(deleted, ["pkg/b.py"])
            self.assertEqual(
                pathlib.Path(snap, "pkg/a.py").read_text(encoding="utf-8"),
                "a = 2\n",
            )
            self.assertFalse(os.path.exists(os.path.join(snap, "stale.txt")))
            self.assertEqual(stat.S_IMODE(os.stat(agent).st_mode), tree._SNAP_DIR_MODE)
            snap_mode = stat.S_IMODE(os.stat(snap).st_mode)
            self.assertEqual(snap_mode, tree._SNAP_DIR_MODE)
            self.assertEqual(snap_mode & 0o077, 0)
            self.assertEqual(
                chown_calls,
                [
                    (
                        ["chown", "-R", "-h", "0:0", agent],
                        {"check": True, "timeout": tree._CHOWN_TIMEOUT},
                    )
                ],
            )

    def test_snapshot_skips_chown_when_non_root_and_honors_diff_fn(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            snap = os.path.join(d, "snap")
            os.makedirs(work)
            os.makedirs(os.path.join(agent, "pkg"))
            pathlib.Path(agent, "pkg/c.py").write_bytes(b"c = 3\n")

            with (
                mock.patch.object(tree.os, "geteuid", return_value=1000),
                mock.patch.object(tree.subprocess, "run") as run_mock,
            ):
                changed, deleted = tree.snapshot(
                    agent,
                    work,
                    snap,
                    diff_fn=lambda a, w: (["pkg/c.py"], ["pkg/old.py"]),
                )

            run_mock.assert_not_called()
            self.assertEqual(changed, ["pkg/c.py"])
            self.assertEqual(deleted, ["pkg/old.py"])
            self.assertEqual(pathlib.Path(snap, "pkg/c.py").read_bytes(), b"c = 3\n")

    def test_snapshot_rejects_path_resolving_outside_agent_dir(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            snap = os.path.join(d, "snap")
            outside = pathlib.Path(d, "outside.py")
            outside.write_text("secret\n", encoding="utf-8")
            os.makedirs(work)
            os.makedirs(os.path.join(agent, "pkg"))
            pathlib.Path(agent, "pkg/a.py").write_text("a = 1\n", encoding="utf-8")

            with self.assertRaises(Rejected) as ctx:
                tree.snapshot(
                    agent,
                    work,
                    snap,
                    diff_fn=lambda a, w: (["../outside.py"], []),
                )
            self.assertEqual(ctx.exception.code, "path_outside_agent_copy")

    def test_snapshot_rejects_realpath_outside_agent_dir_after_diff(self):
        """Verify snapshot rejects a post-diff realpath outside the agent directory."""
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            snap = os.path.join(d, "snap")
            outside = os.path.join(d, "outside.py")
            _init_repo(work, {"pkg/a.py": "a = 1\n"})
            tree.tree_copy(work, agent)
            pathlib.Path(agent, "pkg/a.py").write_text("a = 2\n", encoding="utf-8")

            real_realpath = os.path.realpath

            def fake_realpath(path):
                if str(path).endswith("pkg/a.py"):
                    return outside
                return real_realpath(path)

            with (
                mock.patch.object(
                    tree.os.path, "realpath", side_effect=fake_realpath
                ),
                self.assertRaises(Rejected) as ctx,
            ):
                tree.snapshot(agent, work, snap)
            self.assertEqual(ctx.exception.code, "path_outside_agent_copy")

    def test_snapshot_rejects_symlink_via_read_nofollow(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            snap = os.path.join(d, "snap")
            os.makedirs(work)
            os.makedirs(os.path.join(agent, "pkg"))
            target = pathlib.Path(agent, "pkg/target.py")
            target.write_bytes(b"ok\n")
            os.symlink(target, os.path.join(agent, "pkg/link.py"))

            with self.assertRaises(OSError):
                tree.snapshot(
                    agent,
                    work,
                    snap,
                    diff_fn=lambda a, w: (["pkg/link.py"], []),
                )


class InsideAndSyncTests(unittest.TestCase):
    """Verify _inside guards, apply_changes, and sync_back."""

    def test_inside_accepts_valid_paths_and_rejects_escapes_and_symlinks(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "root")
            outside_dir = os.path.join(d, "outside")
            os.makedirs(os.path.join(root, "pkg"))
            os.makedirs(outside_dir)

            self.assertEqual(tree._inside(root, "top.py"), pathlib.Path(root, "top.py"))
            self.assertEqual(
                tree._inside(root, "pkg/mod.py"), pathlib.Path(root, "pkg/mod.py")
            )

            for bad in ("../escape.py", "pkg/../../escape.py"):
                with self.subTest(path=bad), self.assertRaises(Rejected) as ctx:
                    tree._inside(root, bad)
                self.assertEqual(ctx.exception.code, "path_escapes_tree")

            target = pathlib.Path(root, "pkg/real.py")
            target.write_bytes(b"x")
            os.symlink(target, os.path.join(root, "pkg/link.py"))
            with self.assertRaises(Rejected) as sym:
                tree._inside(root, "pkg/link.py")
            self.assertEqual(sym.exception.code, "path_is_symlink")

            os.symlink(outside_dir, os.path.join(root, "linked_dir"))
            with self.assertRaises(Rejected) as dir_esc:
                tree._inside(root, "linked_dir/escape.py")
            self.assertEqual(dir_esc.exception.code, "path_escapes_tree")

    def test_apply_changes_and_sync_back_write_and_delete_safely(self):
        """Verify apply_changes and sync_back write updates and delete safely."""
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src")
            dst = os.path.join(d, "dst")
            os.makedirs(os.path.join(src, "pkg/sub"))
            os.makedirs(os.path.join(dst, "pkg"))
            pathlib.Path(src, "pkg/sub/new.py").write_bytes(b"new\n")
            pathlib.Path(dst, "pkg/old.py").write_bytes(b"old\n")

            tree.apply_changes(
                src, dst, ["pkg/sub/new.py"], ["pkg/old.py", "pkg/missing.py"]
            )
            self.assertEqual(
                pathlib.Path(dst, "pkg/sub/new.py").read_bytes(), b"new\n"
            )
            self.assertFalse(os.path.exists(os.path.join(dst, "pkg/old.py")))

            pathlib.Path(src, "pkg/sub/new.py").write_bytes(b"updated\n")
            pathlib.Path(dst, "pkg/drop_on_sync.py").write_bytes(b"bye\n")
            tree.sync_back(
                src,
                dst,
                ["pkg/sub/new.py"],
                ["pkg/drop_on_sync.py", "pkg/absent.py"],
            )
            self.assertEqual(
                pathlib.Path(dst, "pkg/sub/new.py").read_bytes(), b"updated\n"
            )
            self.assertFalse(os.path.exists(os.path.join(dst, "pkg/drop_on_sync.py")))

    def test_apply_changes_rejects_symlink_in_src_or_dst(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src")
            dst = os.path.join(d, "dst")
            os.makedirs(src)
            os.makedirs(dst)
            real = pathlib.Path(d, "real.txt")
            real.write_bytes(b"secret")

            os.symlink(real, os.path.join(src, "a.txt"))
            with self.assertRaises(OSError):
                tree.apply_changes(src, dst, ["a.txt"], [])

            pathlib.Path(src, "b.txt").write_bytes(b"data")
            os.symlink(real, os.path.join(dst, "b.txt"))
            with self.assertRaises(Rejected) as ctx:
                tree.apply_changes(src, dst, ["b.txt"], [])
            self.assertEqual(ctx.exception.code, "path_is_symlink")


class TreeDiffEdgeCasesTests(unittest.TestCase):
    """Verify lane.tree diff_trees and apply_changes edge cases."""

    def _init_base_repo(self, root: str) -> None:
        """Initialize the base sample git repository at root."""
        _init_repo(
            root,
            {
                "pkg/__init__.py": "",
                "tests/__init__.py": "",
                "pkg/m.py": "def double(x):\n    return x + x + 1\n",
            },
        )

    def _agent_copy(self, d: str) -> tuple[str, str]:
        """Initialize a base git repo and copy it into an agent directory."""
        root = os.path.join(d, "clone")
        agent = os.path.join(d, "agent")
        self._init_base_repo(root)
        tree.tree_copy(root, agent)
        return root, agent

    def test_refuses_symlinks_and_git_paths_from_the_agent(self):
        """Reject symlinks and .git paths created in the agent tree."""
        for plant in (
            lambda a: os.symlink("/etc/passwd", os.path.join(a, "pkg/link")),
            lambda a: os.makedirs(os.path.join(a, ".git/hooks")),
        ):
            with tempfile.TemporaryDirectory() as d:
                root, agent = self._agent_copy(d)
                plant(agent)
                with self.assertRaises(Rejected):
                    tree.diff_trees(agent, root)

    def test_refuses_writes_through_a_symlinked_directory(self):
        """Reject apply_changes writes through a symlinked destination directory."""
        with tempfile.TemporaryDirectory() as d:
            src, dst, outside = (os.path.join(d, x) for x in ("src", "dst", "outside"))
            for x in (src, dst, outside):
                os.makedirs(x)
            os.makedirs(os.path.join(src, "pkg"))
            pathlib.Path(src, "pkg/m.py").write_text("x", encoding="utf-8")
            os.symlink(outside, os.path.join(dst, "pkg"))
            with self.assertRaises(Rejected):
                tree.apply_changes(src, dst, ["pkg/m.py"], [])
            self.assertEqual(os.listdir(outside), [])

    def test_reports_deleted_files(self):
        """Report tracked files deleted from the agent copy."""
        with tempfile.TemporaryDirectory() as d:
            root, agent = self._agent_copy(d)
            os.unlink(os.path.join(agent, "pkg/m.py"))
            self.assertEqual(tree.diff_trees(agent, root), ([], ["pkg/m.py"]))

    def test_detects_same_size_edit_with_forged_mtime(self):
        """Detect same-size content edits even when mtime matches work tree."""
        with tempfile.TemporaryDirectory() as d:
            root, agent = self._agent_copy(d)
            work_file = os.path.join(root, "pkg/m.py")
            agent_file = os.path.join(agent, "pkg/m.py")
            orig = pathlib.Path(work_file).read_bytes()
            edited = orig.replace(b"+ 1", b"+ 2")
            self.assertEqual(len(orig), len(edited))
            pathlib.Path(agent_file).write_bytes(edited)
            st = os.stat(work_file)
            os.utime(agent_file, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertEqual(tree.diff_trees(agent, root), (["pkg/m.py"], []))

    def test_compares_multichunk_files_and_exact_chunk_multiples(self):
        """Compare empty, exact-chunk-multiple, and multi-chunk binary files."""
        chunk = tree._DIFF_CHUNK_SIZE
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "clone")
            agent = os.path.join(d, "agent")
            self._init_base_repo(root)
            pathlib.Path(root, "pkg/empty.bin").write_bytes(b"")
            pathlib.Path(root, "pkg/exact_64k.bin").write_bytes(b"a" * chunk)
            pathlib.Path(root, "pkg/exact_128k_diff.bin").write_bytes(
                b"b" * (2 * chunk)
            )
            pathlib.Path(root, "pkg/large_diff_start.bin").write_bytes(
                b"c" * (3 * chunk + 17)
            )
            pathlib.Path(root, "pkg/large_same.bin").write_bytes(
                b"d" * (3 * chunk + 17)
            )
            gitops.git(["add", "--all"], root)
            gitops.git(
                ["commit", "-q", "-m", "add binary fixtures"],
                root,
                ident=("Lane Test", "lane@example.com"),
            )
            tree.tree_copy(root, agent)

            pathlib.Path(agent, "pkg/exact_128k_diff.bin").write_bytes(
                b"b" * (2 * chunk - 1) + b"x"
            )
            pathlib.Path(agent, "pkg/large_diff_start.bin").write_bytes(
                b"z" + b"c" * (3 * chunk + 16)
            )
            self.assertEqual(
                tree.diff_trees(agent, root),
                (["pkg/exact_128k_diff.bin", "pkg/large_diff_start.bin"], []),
            )

    def test_size_mismatch_fast_path_skips_reading_bytes(self):
        """Skip byte-level comparison when file sizes differ or files are new."""
        with tempfile.TemporaryDirectory() as d:
            root, agent = self._agent_copy(d)
            pathlib.Path(agent, "pkg/m.py").write_text("short\n", encoding="utf-8")
            pathlib.Path(agent, "pkg/new.py").write_text("new\n", encoding="utf-8")
            with mock.patch.object(
                tree, "_files_equal", wraps=tree._files_equal
            ) as spy:
                changed, deleted = tree.diff_trees(agent, root)
            self.assertEqual((changed, deleted), (["pkg/m.py", "pkg/new.py"], []))
            # pkg/__init__.py and tests/__init__.py are 0 bytes, pkg/m.py differs in
            # size, and pkg/new.py is new: none of them require byte comparison.
            spy.assert_not_called()

    def test_marks_file_changed_when_work_has_directory_at_same_path(self):
        """Mark path changed and nested files deleted when directory becomes a file."""
        with tempfile.TemporaryDirectory() as d:
            root, agent = self._agent_copy(d)
            shutil.rmtree(os.path.join(agent, "pkg"))
            pathlib.Path(agent, "pkg").write_text(
                "now a regular file\n", encoding="utf-8"
            )
            self.assertEqual(
                tree.diff_trees(agent, root),
                (["pkg"], ["pkg/__init__.py", "pkg/m.py"]),
            )

    def test_refuses_hard_links_special_files_and_symlinked_dirs(self):
        """Reject hard links, symlinked directories, FIFOs, and .git files."""
        plants = (
            lambda a: os.link(
                os.path.join(a, "pkg/m.py"), os.path.join(a, "pkg/hard.py")
            ),
            lambda a: os.symlink(
                os.path.join(a, "pkg"), os.path.join(a, "pkg_link")
            ),
            lambda a: os.mkfifo(os.path.join(a, "pkg/pipe")),
            lambda a: pathlib.Path(a, "pkg/.git").write_text(
                "gitdir: /tmp", encoding="utf-8"
            ),
        )
        for plant in plants:
            with tempfile.TemporaryDirectory() as d:
                root, agent = self._agent_copy(d)
                plant(agent)
                with self.assertRaises(Rejected):
                    tree.diff_trees(agent, root)

    def test_skips_regular_pyc_but_rejects_linked_pyc(self):
        """Ignore regular bytecode files while rejecting symlinked/hardlinked ones."""
        with tempfile.TemporaryDirectory() as d:
            root, agent = self._agent_copy(d)
            pathlib.Path(agent, "pkg/m.pyc").write_bytes(b"\x00\x01")
            pathlib.Path(agent, "pkg/m.pyo").write_bytes(b"\x00\x02")
            self.assertEqual(tree.diff_trees(agent, root), ([], []))

        for plant in (
            lambda a: os.symlink(
                os.path.join(a, "pkg/m.py"), os.path.join(a, "pkg/evil.pyc")
            ),
            lambda a: os.link(
                os.path.join(a, "pkg/m.py"), os.path.join(a, "pkg/evil.pyo")
            ),
        ):
            with tempfile.TemporaryDirectory() as d:
                root, agent = self._agent_copy(d)
                plant(agent)
                with self.assertRaises(Rejected):
                    tree.diff_trees(agent, root)

    def test_lstats_each_agent_file_once(self):
        """Verify diff_trees calls os.lstat once per agent file."""
        with tempfile.TemporaryDirectory() as d:
            root, agent = self._agent_copy(d)
            real_lstat = os.lstat
            counts = {}

            def counting_lstat(path, *args, **kwargs):
                """Count os.lstat invocations per path."""
                counts[path] = counts.get(path, 0) + 1
                return real_lstat(path, *args, **kwargs)

            with mock.patch.object(tree.os, "lstat", side_effect=counting_lstat):
                self.assertEqual(tree.diff_trees(agent, root), ([], []))

            for rel in ("pkg/__init__.py", "pkg/m.py", "tests/__init__.py"):
                self.assertEqual(counts.get(os.path.join(agent, rel)), 1, rel)


class SandboxBoundaryTests(unittest.TestCase):
    """Verify legacy lane.tree re-exports are retired from lane.sandbox."""

    def test_sandbox_does_not_expose_retired_tree_symbols(self):
        """Retired lane.tree symbols are absent on lane.sandbox."""
        retired = (
            "_SNAP_DIR_MODE",
            "_DIFF_CHUNK_SIZE",
            "tree_copy",
            "_files_equal",
            "_check_agent_dirs",
            "_check_agent_file",
            "diff_trees",
            "_read_nofollow",
            "snapshot",
            "_inside",
            "apply_changes",
            "sync_back",
        )
        for name in retired:
            with self.subTest(symbol=name):
                self.assertFalse(hasattr(sandbox, name))

    def test_patching_tree_helpers_intercepts_sandbox_prove_red_green(self):
        """Direct patching on lane.tree intercepts lane.sandbox.prove_red_green."""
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
            cfg = types.SimpleNamespace(
                sandbox=sbx,
                agent_user="",
                check_cmd="python3 -m unittest",
            )
            sep = "-" * 70
            responses = iter(
                [
                    types.SimpleNamespace(
                        returncode=1,
                        stdout="",
                        stderr=f"{sep}\nRan 1 test in 0.001s\n\nFAILED (failures=1)\n",
                    ),
                    types.SimpleNamespace(
                        returncode=0,
                        stdout="",
                        stderr=f"{sep}\nRan 1 test in 0.001s\n\nOK\n",
                    ),
                ]
            )

            def fake_runner(_cfg, _cmd, _cwd, _timeout, *, offline=False):
                """Return scripted red then green unittest check results."""
                self.assertTrue(offline)
                return next(responses)

            with (
                mock.patch.object(
                    tree, "tree_copy", wraps=tree.tree_copy
                ) as copy_mock,
                mock.patch.object(
                    tree, "apply_changes", wraps=tree.apply_changes
                ) as apply_mock,
            ):
                sandbox.prove_red_green(
                    cfg,
                    work,
                    snap,
                    ["pkg/a.py", "tests/test_a.py"],
                    [],
                    ["tests/test_a.py"],
                    30,
                    runner=fake_runner,
                )

            self.assertEqual(copy_mock.call_count, 2)
            self.assertEqual(apply_mock.call_count, 2)
            self.assertEqual(copy_mock.call_args_list[0].args[0], work)
            self.assertEqual(copy_mock.call_args_list[1].args[0], work)
            self.assertEqual(
                apply_mock.call_args_list[0].args[2:], (["tests/test_a.py"], [])
            )
            self.assertEqual(
                apply_mock.call_args_list[1].args[2:],
                (["pkg/a.py", "tests/test_a.py"], []),
            )


class CheckAgentFileHelpersTests(unittest.TestCase):
    """Verify _validate_agent_file and _is_agent_file_changed helpers directly."""

    def test_validate_agent_file_accepts_regular_file(self):
        """Return os.stat_result for a regular single-link file."""
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d, "mod.py")
            path.write_text("value = 1\n", encoding="utf-8")

            st = tree._validate_agent_file(str(path), "pkg/mod.py", "mod.py")

            self.assertIsInstance(st, os.stat_result)
            self.assertTrue(stat.S_ISREG(st.st_mode))
            self.assertEqual(st.st_size, len(b"value = 1\n"))
            self.assertEqual(st.st_nlink, 1)

    def test_validate_agent_file_rejects_git_symlink_hardlink_and_fifo(self):
        """Reject .git, symlink, hardlink, and non-regular paths with exact codes."""
        with tempfile.TemporaryDirectory() as d:
            regular = pathlib.Path(d, "base.py")
            regular.write_text("x = 1\n", encoding="utf-8")

            git_file = pathlib.Path(d, ".git")
            git_file.write_text("gitdir: /srv/repo", encoding="utf-8")
            with self.assertRaises(Rejected) as git_ctx:
                tree._validate_agent_file(str(git_file), "pkg/.git", ".git")
            self.assertEqual(git_ctx.exception.code, "agent_created_git_path")
            self.assertEqual(
                str(git_ctx.exception),
                "the agent created a .git path: pkg/.git",
            )

            symlink = pathlib.Path(d, "sym.py")
            os.symlink(regular, symlink)
            with self.assertRaises(Rejected) as sym_ctx:
                tree._validate_agent_file(str(symlink), "pkg/sym.py", "sym.py")
            self.assertEqual(sym_ctx.exception.code, "agent_created_symlink")
            self.assertEqual(
                str(sym_ctx.exception),
                "the agent created a symlink: pkg/sym.py",
            )

            hardlink = pathlib.Path(d, "hard.py")
            os.link(regular, hardlink)
            with self.assertRaises(Rejected) as hard_ctx:
                tree._validate_agent_file(str(hardlink), "pkg/hard.py", "hard.py")
            self.assertEqual(hard_ctx.exception.code, "agent_special_file")
            self.assertEqual(
                str(hard_ctx.exception),
                "the agent left a special, linked or foreign file: pkg/hard.py",
            )

            fifo = pathlib.Path(d, "pipe")
            os.mkfifo(fifo)
            with self.assertRaises(Rejected) as fifo_ctx:
                tree._validate_agent_file(str(fifo), "pkg/pipe", "pipe")
            self.assertEqual(fifo_ctx.exception.code, "agent_special_file")
            self.assertEqual(
                str(fifo_ctx.exception),
                "the agent left a special, linked or foreign file: pkg/pipe",
            )

    def test_is_agent_file_changed_for_new_and_non_regular_work_paths(self):
        """Report changed without calling eq_fn when work path is missing or a dir."""
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            os.makedirs(os.path.join(work, "pkg/dir_entry"))
            os.makedirs(os.path.join(agent, "pkg"))

            new_file = pathlib.Path(agent, "pkg/new.py")
            new_file.write_text("new = 1\n", encoding="utf-8")
            replaced_dir = pathlib.Path(agent, "pkg/dir_entry")
            replaced_dir.write_text("now a file\n", encoding="utf-8")

            eq_calls = []

            def spy_eq(work_path, agent_path):
                """Record equality checks."""
                eq_calls.append((work_path, agent_path))
                return True

            self.assertTrue(
                tree._is_agent_file_changed(
                    str(new_file),
                    os.lstat(new_file),
                    work,
                    "pkg/new.py",
                    spy_eq,
                )
            )
            self.assertTrue(
                tree._is_agent_file_changed(
                    str(replaced_dir),
                    os.lstat(replaced_dir),
                    work,
                    "pkg/dir_entry",
                    spy_eq,
                )
            )
            self.assertEqual(eq_calls, [])

    def test_is_agent_file_changed_by_size_content_and_empty_fast_path(self):
        """Compare size, content via eq_fn, and skip eq_fn for empty or resized."""
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            agent = os.path.join(d, "agent")
            os.makedirs(os.path.join(work, "pkg"))
            os.makedirs(os.path.join(agent, "pkg"))

            fixtures = {
                "pkg/same.py": ("abcd", "abcd"),
                "pkg/diff_size.py": ("a", "abcd"),
                "pkg/diff_content.py": ("abcd", "abce"),
                "pkg/empty.py": ("", ""),
            }
            for rel, (work_text, agent_text) in fixtures.items():
                pathlib.Path(work, rel).write_text(work_text, encoding="utf-8")
                pathlib.Path(agent, rel).write_text(agent_text, encoding="utf-8")

            eq_calls = []

            def spy_eq(work_path, agent_path):
                """Record and delegate file byte equality checks."""
                eq_calls.append((work_path, agent_path))
                return tree._files_equal(work_path, agent_path)

            same_path = os.path.join(agent, "pkg/same.py")
            self.assertFalse(
                tree._is_agent_file_changed(
                    same_path,
                    os.lstat(same_path),
                    work,
                    "pkg/same.py",
                    spy_eq,
                )
            )

            diff_size_path = os.path.join(agent, "pkg/diff_size.py")
            self.assertTrue(
                tree._is_agent_file_changed(
                    diff_size_path,
                    os.lstat(diff_size_path),
                    work,
                    "pkg/diff_size.py",
                    spy_eq,
                )
            )

            diff_content_path = os.path.join(agent, "pkg/diff_content.py")
            self.assertTrue(
                tree._is_agent_file_changed(
                    diff_content_path,
                    os.lstat(diff_content_path),
                    work,
                    "pkg/diff_content.py",
                    spy_eq,
                )
            )

            empty_path = os.path.join(agent, "pkg/empty.py")
            self.assertFalse(
                tree._is_agent_file_changed(
                    empty_path,
                    os.lstat(empty_path),
                    work,
                    "pkg/empty.py",
                    spy_eq,
                )
            )

            self.assertEqual(
                eq_calls,
                [
                    (os.path.join(work, "pkg/same.py"), same_path),
                    (os.path.join(work, "pkg/diff_content.py"), diff_content_path),
                ],
            )


class StageChangedFileTests(unittest.TestCase):
    """Verify _stage_changed_file containment checks and symlink-safe staging."""

    def test_stage_changed_file_copies_nested_regular_file_and_creates_parents(self):
        """Create missing parent dirs in snap and write exact bytes for nested files."""
        with tempfile.TemporaryDirectory() as d:
            agent = os.path.join(d, "agent")
            snap = os.path.join(d, "snap")
            os.makedirs(os.path.join(agent, "pkg/sub/deep"))
            os.makedirs(snap)
            payload = b"\x00header\nline2\xff\n"
            pathlib.Path(agent, "pkg/sub/deep/mod.bin").write_bytes(payload)

            tree._stage_changed_file(
                agent, os.path.realpath(agent), snap, "pkg/sub/deep/mod.bin"
            )

            staged = pathlib.Path(snap, "pkg/sub/deep/mod.bin")
            self.assertTrue(staged.is_file())
            self.assertEqual(staged.read_bytes(), payload)

    def test_stage_changed_file_rejects_paths_resolving_outside_real_agent(self):
        """Reject traversal and external symlinks without creating destination files."""
        with tempfile.TemporaryDirectory() as d:
            agent = os.path.join(d, "agent")
            snap = os.path.join(d, "staging", "snap")
            os.makedirs(os.path.join(agent, "pkg"))
            os.makedirs(snap)
            outside = pathlib.Path(d, "outside.bin")
            outside.write_bytes(b"outside-data\n")
            os.symlink(outside, os.path.join(agent, "pkg/escape.bin"))
            real_agent = os.path.realpath(agent)

            for rel in ("../outside.bin", "pkg/escape.bin"):
                with self.subTest(rel=rel):
                    with self.assertRaises(Rejected) as ctx:
                        tree._stage_changed_file(agent, real_agent, snap, rel)
                    self.assertEqual(ctx.exception.code, "path_outside_agent_copy")
                    self.assertEqual(
                        str(ctx.exception),
                        "a changed file resolves outside the agent copy: " + rel,
                    )
                    self.assertFalse(pathlib.Path(snap, rel).exists())
                    self.assertEqual(os.listdir(snap), [])

    def test_stage_changed_file_rejects_in_tree_symlink_via_read_nofollow(self):
        """Reject symlinks targeting inside real_agent with ELOOP and no staged file."""
        with tempfile.TemporaryDirectory() as d:
            agent = os.path.join(d, "agent")
            snap = os.path.join(d, "snap")
            os.makedirs(os.path.join(agent, "pkg"))
            os.makedirs(snap)
            target = pathlib.Path(agent, "pkg/target.bin")
            target.write_bytes(b"target-bytes\n")
            os.symlink(target, os.path.join(agent, "pkg/link.bin"))

            with self.assertRaises(OSError) as ctx:
                tree._stage_changed_file(
                    agent, os.path.realpath(agent), snap, "pkg/link.bin"
                )
            self.assertEqual(ctx.exception.errno, errno.ELOOP)
            self.assertFalse(pathlib.Path(snap, "pkg/link.bin").exists())


if __name__ == "__main__":
    unittest.main()
