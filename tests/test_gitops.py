"""Unit tests for lane.gitops git wrapper helpers."""

import base64
import os
import pathlib
import subprocess
import tempfile
import unittest
import unittest.mock

from lane import gitops, tick


def _config_pairs_from_env(env: dict[str, str]) -> list[tuple[str, str]]:
    """Extract (key, value) pairs encoded via GIT_CONFIG_* env vars."""
    count = int(env["GIT_CONFIG_COUNT"])
    return [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(count)
    ]


class GitWrapperTests(unittest.TestCase):
    """Verify env scrubbing, auth header injection, identity, and error handling."""

    def test_scrubs_git_env_and_sets_safe_defaults(self):
        base_env = {
            "PATH": "/usr/bin:/bin",
            "KEEP_ME": "present",
            "GIT_DIR": "/bad/git/dir",
            "GIT_WORK_TREE": "/bad/worktree",
            "GIT_SSH_COMMAND": "evil-ssh",
            "GIT_CONFIG_PARAMETERS": "'core.hooksPath=/evil'",
            "GIT_ASKPASS": "/bin/true",
        }
        fake_res = subprocess.CompletedProcess(
            ["git", "status"], returncode=0, stdout="clean\n", stderr=""
        )
        with (
            tempfile.TemporaryDirectory() as cwd,
            unittest.mock.patch.dict(os.environ, base_env, clear=True),
            unittest.mock.patch("subprocess.run", return_value=fake_res) as mock_run,
        ):
            out = gitops.git(["status"], cwd)

        self.assertEqual(out, "clean\n")
        mock_run.assert_called_once()
        cmd = mock_run.call_args.args[0]
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(cmd, ["git", "status"])
        self.assertEqual(kwargs["cwd"], cwd)
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])

        passed_env = kwargs["env"]
        self.assertEqual(passed_env["KEEP_ME"], "present")
        for leaked in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_SSH_COMMAND",
            "GIT_CONFIG_PARAMETERS",
            "GIT_ASKPASS",
        ):
            self.assertNotIn(leaked, passed_env)

        self.assertEqual(passed_env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(
            _config_pairs_from_env(passed_env),
            [
                ("core.hooksPath", "/dev/null"),
                ("core.fsmonitor", "false"),
            ],
        )

    def test_encodes_token_in_env_only_never_in_argv(self):
        sample_cred = "ghs_example_value_12345"
        fake_res = subprocess.CompletedProcess(
            ["git", "fetch"], returncode=0, stdout="", stderr=""
        )
        with (
            tempfile.TemporaryDirectory() as cwd,
            unittest.mock.patch("subprocess.run", return_value=fake_res) as mock_run,
        ):
            gitops.git(["fetch", "origin"], cwd, token=sample_cred)

        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd, ["git", "fetch", "origin"])
        self.assertFalse(any(sample_cred in arg for arg in cmd))

        pairs = _config_pairs_from_env(mock_run.call_args.kwargs["env"])
        expected_b64 = base64.b64encode(
            f"x-access-token:{sample_cred}".encode()
        ).decode()
        self.assertIn(
            (
                "http.https://github.com/.extraHeader",
                f"Authorization: Basic {expected_b64}",
            ),
            pairs,
        )

    def test_sets_user_identity_when_ident_is_provided(self):
        fake_res = subprocess.CompletedProcess(
            ["git", "commit"], returncode=0, stdout="", stderr=""
        )
        with (
            tempfile.TemporaryDirectory() as cwd,
            unittest.mock.patch("subprocess.run", return_value=fake_res) as mock_run,
        ):
            gitops.git(
                ["commit", "-m", "msg"],
                cwd,
                ident=("headless-lane[bot]", "bot@example.com"),
            )

        pairs = _config_pairs_from_env(mock_run.call_args.kwargs["env"])
        self.assertEqual(
            pairs,
            [
                ("core.hooksPath", "/dev/null"),
                ("core.fsmonitor", "false"),
                ("user.name", "headless-lane[bot]"),
                ("user.email", "bot@example.com"),
            ],
        )

    def test_raises_git_command_error_with_truncated_stderr_when_check_true(self):
        long_err = "E" * 450
        fake_res = subprocess.CompletedProcess(
            ["git", "push"], returncode=128, stdout="", stderr=f"  {long_err}  \n"
        )
        with (
            tempfile.TemporaryDirectory() as cwd,
            unittest.mock.patch("subprocess.run", return_value=fake_res),
            self.assertRaises(gitops.GitCommandError) as ctx,
        ):
            gitops.git(["push", "origin"], cwd, check=True)

        self.assertIsInstance(ctx.exception, RuntimeError)
        self.assertEqual(ctx.exception.code, "git_error")
        self.assertEqual(str(ctx.exception), f"git push failed: {'E' * 300}")

    def test_returns_stdout_on_nonzero_exit_when_check_false(self):
        fake_res = subprocess.CompletedProcess(
            ["git", "diff"], returncode=1, stdout="diff output\n", stderr="err"
        )
        with (
            tempfile.TemporaryDirectory() as cwd,
            unittest.mock.patch("subprocess.run", return_value=fake_res),
        ):
            out = gitops.git(["diff", "--quiet"], cwd, check=False)

        self.assertEqual(out, "diff output\n")


class ChangedFilesTests(unittest.TestCase):
    """Verify NUL-separated porcelain v1 status parsing."""

    def test_parses_modified_untracked_deleted_renamed_copied_and_spaces(self):
        porcelain = (
            " M modified.py\0"
            "M  staged mod.py\0"
            "?? new file with spaces.txt\0"
            " D deleted_worktree.py\0"
            "D  deleted_index.py\0"
            "R  new name.py\0old name.py\0"
            " R wt_dest.py\0wt_src.py\0"
            "C  copied dest.py\0copied src.py\0"
            " C wt_copy_dest.py\0wt_copy_src.py\0"
            "xx\0"
            "\0"
        )
        with (
            tempfile.TemporaryDirectory() as cwd,
            unittest.mock.patch.object(gitops, "git", return_value=porcelain) as spy,
        ):
            files = gitops.changed_files(cwd)

        spy.assert_called_once_with(
            ["status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd
        )
        self.assertEqual(
            files,
            [
                "modified.py",
                "staged mod.py",
                "new file with spaces.txt",
                "deleted_worktree.py",
                "deleted_index.py",
                "new name.py",
                "old name.py",
                "wt_dest.py",
                "wt_src.py",
                "copied dest.py",
                "copied src.py",
                "wt_copy_dest.py",
                "wt_copy_src.py",
            ],
        )

    def test_changed_files_against_real_git_repo(self):
        with tempfile.TemporaryDirectory() as cwd:
            ident = ("lane-test", "lane-test@example.com")
            gitops.git(["init", "-q"], cwd)
            pathlib.Path(cwd, "a.txt").write_text("alpha\n", encoding="utf-8")
            pathlib.Path(cwd, "b.txt").write_text("beta\n", encoding="utf-8")
            pathlib.Path(cwd, "c.txt").write_text("gamma\n", encoding="utf-8")
            gitops.git(["add", "--all"], cwd)
            gitops.git(["commit", "-qm", "init"], cwd, ident=ident)

            pathlib.Path(cwd, "a.txt").write_text("alpha2\n", encoding="utf-8")
            pathlib.Path(cwd, "b.txt").unlink()
            pathlib.Path(cwd, "new file.txt").write_text("new\n", encoding="utf-8")
            gitops.git(["mv", "c.txt", "c renamed.txt"], cwd)

            self.assertEqual(
                sorted(gitops.changed_files(cwd)),
                ["a.txt", "b.txt", "c renamed.txt", "c.txt", "new file.txt"],
            )


class BackwardsCompatibilityTests(unittest.TestCase):
    """Verify lane.tick continues to re-export gitops symbols unchanged."""

    def test_tick_reexports_gitops_symbols(self):
        self.assertIs(tick.GitCommandError, gitops.GitCommandError)
        self.assertIs(tick.git, gitops.git)
        self.assertIs(tick.changed_files, gitops.changed_files)


if __name__ == "__main__":
    unittest.main()
