"""Offline unit tests for deploy/setup.sh using SETUP_ROOT and PATH stubs."""

import os
import pathlib
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SETUP_SCRIPT = REPO_ROOT / "deploy" / "setup.sh"


def _write_executable(path: pathlib.Path, content: str) -> None:
    """Write a POSIX shell stub executable with mode 0755."""
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _file_mode(path: pathlib.Path) -> int:
    """Return the permission bits of path (e.g. 0o600)."""
    return stat.S_IMODE(path.stat().st_mode)


class DeploySetupTests(unittest.TestCase):
    """Offline tests for host hardening and idempotency in deploy/setup.sh."""

    def _prepare_fixture(
        self,
        fixture_dir: pathlib.Path,
        *,
        include_pem: bool = True,
        include_login_primary: bool = True,
        include_login_extra: bool = True,
        fail_sudo_for: tuple[str, ...] = (),
        agent_user: str = "lane-agent",
    ) -> dict[str, object]:
        """Create a SETUP_ROOT tree, fake agent home, and PATH stub executables."""
        setup_root = fixture_dir / "root"
        stub_bin = fixture_dir / "bin"
        agent_home = fixture_dir / "agent-home"
        log_path = fixture_dir / "stub-calls.log"
        users_db = fixture_dir / "users.db"

        stub_bin.mkdir(parents=True, exist_ok=True)
        (agent_home / ".claude").mkdir(parents=True, exist_ok=True)
        users_db.write_text("", encoding="utf-8")

        pem_marker = "PEM-MARKER-VALUE-0011223344556677"
        tick_marker = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718"
        login_primary_marker = (
            '{"claudeAiOauth":{"accessToken":"fixture-primary-value-99887766"}}'
        )
        login_extra_marker = '{"fixtureState":"fixture-extra-value-55443322"}'

        state_dir = setup_root / "var" / "lib" / "headless-lane"
        if include_pem:
            state_dir.mkdir(parents=True, exist_ok=True)
            pem_path = state_dir / "app.pem"
            pem_path.write_text(pem_marker + "\n", encoding="utf-8")
            pem_path.chmod(0o644)

        if include_login_primary:
            (agent_home / ".claude" / ".credentials.json").write_text(
                login_primary_marker + "\n", encoding="utf-8"
            )
        if include_login_extra:
            (agent_home / ".claude.json").write_text(
                login_extra_marker + "\n", encoding="utf-8"
            )

        _write_executable(
            stub_bin / "id",
            f"""#!/bin/sh
echo "id $*" >> "{log_path}"
grep -qx "$1" "{users_db}" 2>/dev/null
""",
        )
        _write_executable(
            stub_bin / "useradd",
            f"""#!/bin/sh
echo "useradd $*" >> "{log_path}"
last=""
for arg in "$@"; do last="$arg"; done
echo "$last" >> "{users_db}"
""",
        )
        _write_executable(
            stub_bin / "crontab",
            f"""#!/bin/sh
echo "crontab $*" >> "{log_path}"
exit 0
""",
        )
        _write_executable(
            stub_bin / "getent",
            f"""#!/bin/sh
echo "getent $*" >> "{log_path}"
if [ "$1" = "passwd" ]; then
  printf '%s:x:1001:1001::%s:/bin/bash\\n' "$2" "{agent_home}"
  exit 0
fi
exit 1
""",
        )

        fail_cases = "\n".join(
            f'  *"{suffix}") exit 1 ;;' for suffix in fail_sudo_for
        )
        _write_executable(
            stub_bin / "sudo",
            f"""#!/bin/sh
echo "sudo $*" >> "{log_path}"
while [ "$#" -gt 0 ]; do
  if [ "$1" = "--" ]; then
    shift
    break
  fi
  shift
done
target="$1"
case "$target" in
{fail_cases}
esac
cat -- "$target"
""",
        )
        _write_executable(
            stub_bin / "openssl",
            f"""#!/bin/sh
echo "openssl $*" >> "{log_path}"
printf '%s\\n' "{tick_marker}"
""",
        )

        base_path = os.environ.get("PATH", "/usr/bin:/bin")
        env = {
            "PATH": f"{stub_bin}{os.pathsep}{base_path}",
            "SETUP_ROOT": str(setup_root),
            "LANE_REPO": "example-owner/example-repo",
            "LANE_APP_ID": "12345",
            "LANE_INSTALLATION_ID": "67890",
            "LANE_REPORT_URL": "https://example.com/hook",
            "LANE_AGENT_USER": agent_user,
            "LANE_MAX_MINUTES": "20",
        }
        return {
            "setup_root": setup_root,
            "env": env,
            "log_path": log_path,
            "markers": (
                pem_marker,
                tick_marker,
                "fixture-primary-value-99887766",
                "fixture-extra-value-55443322",
            ),
            "tick_marker": tick_marker,
        }

    def _run_setup(self, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        """Run deploy/setup.sh under a predictable 022 umask."""
        return subprocess.run(
            ["/bin/sh", "-c", f'umask 022; exec sh "{SETUP_SCRIPT}"'],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_install_permissions_umask_deny_files_and_no_sensitive_output(self):
        """Enforce modes, umask 077, deny files, env layout, and quiet output."""
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self._prepare_fixture(pathlib.Path(tmp))
            result = self._run_setup(fixture["env"])
            self.assertEqual(result.returncode, 0, msg=result.stderr)

            root = fixture["setup_root"]
            state = root / "var" / "lib" / "headless-lane"
            sandbox = root / "var" / "lib" / "headless-lane-sandbox"
            app = root / "opt" / "headless-lane"
            etc = root / "etc"

            for restricted_dir in (
                state,
                state / "work",
                state / "agent-login",
                state / "agent-login" / ".claude",
            ):
                with self.subTest(directory=str(restricted_dir)):
                    self.assertEqual(_file_mode(restricted_dir), 0o700)

            self.assertEqual(_file_mode(sandbox), 0o755)
            self.assertEqual(_file_mode(app), 0o755)

            for private_file in (
                state / "app.pem",
                state / "tick-secret",
                state / "agent-login" / ".claude" / ".credentials.json",
                state / "agent-login" / ".claude.json",
                etc / "headless-lane.env",
            ):
                with self.subTest(file=str(private_file)):
                    self.assertEqual(_file_mode(private_file), 0o600)

            run_sh = app / "run.sh"
            self.assertEqual(_file_mode(run_sh), 0o755)
            self.assertTrue((app / "lane" / "tick.py").is_file())
            self.assertTrue((app / "deploy" / "seed.py").is_file())

            for deny_name in ("cron.deny", "at.deny"):
                lines = (etc / deny_name).read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines, ["lane-agent"])

            env_text = (etc / "headless-lane.env").read_text(encoding="utf-8")
            self.assertIn("LANE_REPO=example-owner/example-repo\n", env_text)
            self.assertIn("LANE_APP_ID=12345\n", env_text)
            self.assertIn("LANE_INSTALLATION_ID=67890\n", env_text)
            self.assertIn("LANE_REPORT_URL=https://example.com/hook\n", env_text)
            self.assertIn("LANE_AGENT_USER=lane-agent\n", env_text)
            self.assertIn(f"LANE_WORKDIR={state}/work\n", env_text)
            self.assertIn(f"LANE_SANDBOX={sandbox}\n", env_text)
            self.assertIn("LANE_MAX_MINUTES=20\n", env_text)

            combined_output = result.stdout + result.stderr
            self.assertIn(
                "installed for example-owner/example-repo as agent user lane-agent",
                result.stdout,
            )
            for marker in fixture["markers"]:
                self.assertNotIn(marker, combined_output)

    def test_idempotent_rerun_preserves_state_and_deduplicates_deny_files(self):
        """Re-running setup.sh preserves existing files and avoids duplicate entries."""
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self._prepare_fixture(pathlib.Path(tmp))
            first = self._run_setup(fixture["env"])
            self.assertEqual(first.returncode, 0, msg=first.stderr)

            root = fixture["setup_root"]
            state = root / "var" / "lib" / "headless-lane"
            etc = root / "etc"
            tick_file = state / "tick-secret"
            original_tick = tick_file.read_text(encoding="utf-8")

            fixture["log_path"].write_text("", encoding="utf-8")

            second = self._run_setup(fixture["env"])
            self.assertEqual(second.returncode, 0, msg=second.stderr)

            self.assertEqual(tick_file.read_text(encoding="utf-8"), original_tick)
            for deny_name in ("cron.deny", "at.deny"):
                lines = (etc / deny_name).read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines, ["lane-agent"])

            rerun_log = fixture["log_path"].read_text(encoding="utf-8")
            self.assertNotIn("useradd ", rerun_log)
            self.assertNotIn("openssl ", rerun_log)
            self.assertNotIn("sudo ", rerun_log)
            self.assertIn("crontab -r -u lane-agent", rerun_log)

    def test_cleans_up_dot_new_when_sudo_fails_for_optional_login_file(self):
        """Remove .claude.json.new when sudo fails on optional .claude.json."""
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self._prepare_fixture(
                pathlib.Path(tmp),
                fail_sudo_for=(".claude.json",),
            )
            result = self._run_setup(fixture["env"])
            self.assertEqual(result.returncode, 0, msg=result.stderr)

            login_dir = (
                fixture["setup_root"]
                / "var"
                / "lib"
                / "headless-lane"
                / "agent-login"
            )
            self.assertTrue((login_dir / ".claude" / ".credentials.json").is_file())
            self.assertFalse((login_dir / ".claude.json").exists())
            self.assertFalse((login_dir / ".claude.json.new").exists())

    def test_cleans_up_dot_new_and_fails_when_sudo_fails_for_required_login(self):
        """Remove .credentials.json.new and exit non-zero when required login fails."""
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self._prepare_fixture(
                pathlib.Path(tmp),
                fail_sudo_for=(".claude/.credentials.json",),
            )
            result = self._run_setup(fixture["env"])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("log the agent user in to Claude first", result.stderr)

            login_dir = (
                fixture["setup_root"]
                / "var"
                / "lib"
                / "headless-lane"
                / "agent-login"
            )
            self.assertFalse((login_dir / ".claude" / ".credentials.json").exists())
            self.assertFalse((login_dir / ".claude" / ".credentials.json.new").exists())

    def test_fails_fast_on_missing_required_env_vars_or_app_pem(self):
        """Exit non-zero immediately when required env vars or app.pem are missing."""
        for missing_var in ("LANE_REPO", "LANE_APP_ID", "LANE_INSTALLATION_ID"):
            with (
                self.subTest(missing_var=missing_var),
                tempfile.TemporaryDirectory() as tmp,
            ):
                fixture = self._prepare_fixture(pathlib.Path(tmp))
                env = dict(fixture["env"])
                del env[missing_var]
                result = self._run_setup(env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(missing_var, result.stderr)

        with self.subTest(missing="app.pem"), tempfile.TemporaryDirectory() as tmp:
            fixture = self._prepare_fixture(pathlib.Path(tmp), include_pem=False)
            result = self._run_setup(fixture["env"])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("put the App key at", result.stderr)

    def test_unset_setup_root_resolves_to_exact_production_paths(self):
        """Verify path expressions resolve identically when SETUP_ROOT is unset."""
        eval_script = """
set -eu
SETUP_ROOT="${SETUP_ROOT:-}"
STATE="$SETUP_ROOT/var/lib/headless-lane"
SANDBOX="$SETUP_ROOT/var/lib/headless-lane-sandbox"
APP="$SETUP_ROOT/opt/headless-lane"
ETC="$SETUP_ROOT/etc"
printf '%s\\n' \\
  "$STATE" "$SANDBOX" "$APP" \\
  "$ETC/cron.deny" "$ETC/at.deny" "$ETC/headless-lane.env"
"""
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        result = subprocess.run(
            ["/bin/sh", "-c", eval_script],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "/var/lib/headless-lane",
                "/var/lib/headless-lane-sandbox",
                "/opt/headless-lane",
                "/etc/cron.deny",
                "/etc/at.deny",
                "/etc/headless-lane.env",
            ],
        )

        script_text = SETUP_SCRIPT.read_text(encoding="utf-8")
        for expected_line in (
            'SETUP_ROOT="${SETUP_ROOT:-}"',
            'STATE="$SETUP_ROOT/var/lib/headless-lane"',
            'SANDBOX="$SETUP_ROOT/var/lib/headless-lane-sandbox"',
            'APP="$SETUP_ROOT/opt/headless-lane"',
            'ETC="$SETUP_ROOT/etc"',
        ):
            self.assertIn(expected_line, script_text)


if __name__ == "__main__":
    unittest.main()
