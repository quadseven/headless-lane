"""Regression tests keeping README.md in sync with the repository."""

import json
import pathlib
import re
import unittest

from lane import config as lane_config

ROOT = pathlib.Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
APP_MANIFEST = ROOT / "deploy" / "app-manifest.json"
CONFIG_SOURCE = ROOT / "lane" / "config.py"
CONFIG_SOURCES = (CONFIG_SOURCE, ROOT / "lane" / "server.py")
REQUIRED_CONFIG_ENV = {
    "LANE_REPO": "owner/repo",
    "LANE_APP_ID": "1",
    "LANE_INSTALLATION_ID": "1",
}

ENV_VAR_RE = re.compile(r"\bLANE_[A-Z0-9_]+\b")
FENCED_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
REPO_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/?$")


def extract_repo_paths(markdown: str) -> set[str]:
    """Return backticked repository-relative file/directory paths from markdown."""
    without_fences = FENCED_BLOCK_RE.sub("", markdown)
    paths = set()
    for span in INLINE_CODE_RE.findall(without_fences):
        if "/" not in span:
            continue
        if not REPO_PATH_RE.fullmatch(span):
            continue
        parts = span.rstrip("/").split("/")
        if any(part in ("", ".", "..") for part in parts):
            continue
        paths.add(span)
    return paths


def expected_documented_paths() -> set[str]:
    """Return key repository paths derived from the tree that README.md must reference."""
    expected = {source.relative_to(ROOT).as_posix() for source in CONFIG_SOURCES}
    for entry in ROOT.iterdir():
        if entry.is_dir() and not entry.name.startswith(".") and entry.name != "tests":
            expected.add(f"{entry.name}/")
    deploy_dir = ROOT / "deploy"
    for entry in deploy_dir.iterdir():
        if entry.is_file() and entry.suffix in (".sh", ".py", ".json") and entry.name != "__init__.py":
            expected.add(entry.relative_to(ROOT).as_posix())
    return expected


def extract_config_table_defaults(markdown: str) -> dict[str, str]:
    """Return a mapping of optional LANE_* env vars to their documented defaults in README.md."""
    in_config = False
    defaults: dict[str, str] = {}
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped == "## Configuration":
            in_config = True
            continue
        if in_config and stripped.startswith("## "):
            break
        if not in_config or not (stripped.startswith("|") and stripped.endswith("|")):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) < 3 or cells[1].lower() != "no":
            continue
        var_match = INLINE_CODE_RE.fullmatch(cells[0])
        if not var_match or not ENV_VAR_RE.fullmatch(var_match.group(1)):
            continue
        default_match = INLINE_CODE_RE.search(cells[2])
        if not default_match:
            continue
        default_val = default_match.group(1)
        defaults[var_match.group(1)] = "" if default_val == '""' else default_val
    return defaults


class ReadmeDoc(unittest.TestCase):
    """Verify README.md stays in sync with config, deploy manifest, and repo paths."""

    def test_all_lane_env_vars_are_documented(self):
        """Assert every LANE_* variable read by lane/config.py and lane/server.py is in README.md."""
        readme = README.read_text(encoding="utf-8")
        referenced = set()
        for source in CONFIG_SOURCES:
            referenced.update(ENV_VAR_RE.findall(source.read_text(encoding="utf-8")))
        self.assertTrue(referenced, "expected LANE_* env vars in lane/config.py and lane/server.py")
        missing = sorted(var for var in referenced if f"`{var}`" not in readme)
        self.assertEqual(missing, [], f"undocumented LANE_* env vars in README.md: {missing}")

    def test_extract_repo_paths_filters_non_paths(self):
        """Assert extract_repo_paths ignores labels, illegal filename characters, traversal, and non-repo spans."""
        sample = (
            "Ignore `lane:`, `lane:sprite`, `lane/foo:`, `owner/repo:v1`, "
            "`a/b*c`, `a/b?c`, `a/b|c`, `../outside/file`, `a//b`, `./lane/config.py`, "
            "`/var/lib/headless-lane/app.pem`, `~/.claude/.credentials.json`, "
            "`https://example.com/a/b`, and `<owner>/<name>`.\n"
            "```sh\n`ignored/in/fence.sh`\n```\n"
            "Keep `deploy/setup.sh`, `kitchen/`, and `.github/workflows/tick.yml`.\n"
        )
        self.assertEqual(
            extract_repo_paths(sample),
            {"deploy/setup.sh", "kitchen/", ".github/workflows/tick.yml"},
        )

    def test_backticked_repo_paths_exist(self):
        """Assert README.md references all key repo paths from the tree and every backticked repo path exists."""
        readme = README.read_text(encoding="utf-8")
        paths = extract_repo_paths(readme)
        expected = expected_documented_paths()
        missing = sorted(expected - paths)
        self.assertEqual(missing, [], f"README.md is missing documented repo paths: {missing}")
        for rel in sorted(paths):
            with self.subTest(path=rel):
                target = (ROOT / rel).resolve()
                self.assertTrue(target.is_relative_to(ROOT), f"README.md path escapes repo root: {rel}")
                self.assertTrue(target.exists(), f"README.md references missing path: {rel}")
                if rel.endswith("/"):
                    self.assertTrue(target.is_dir(), f"README.md directory path is not a dir: {rel}")

    def test_app_manifest_is_valid_and_permissions_are_documented(self):
        """Assert deploy/app-manifest.json is valid JSON and all default_permissions are in README.md."""
        self.assertTrue(APP_MANIFEST.is_file(), "deploy/app-manifest.json must exist")
        manifest = json.loads(APP_MANIFEST.read_text(encoding="utf-8"))
        self.assertIsInstance(manifest, dict, "deploy/app-manifest.json must contain a JSON object")
        permissions = manifest.get("default_permissions")
        self.assertIsInstance(permissions, dict, "default_permissions must be a JSON object")
        self.assertTrue(permissions, "default_permissions must not be empty")
        readme = README.read_text(encoding="utf-8")
        missing = [
            f"{key}: {value}"
            for key, value in sorted(permissions.items())
            if f"`{key}: {value}`" not in readme
        ]
        self.assertEqual(
            missing,
            [],
            f"README.md is missing deploy/app-manifest.json permissions: {missing}",
        )

    def test_config_defaults_match_readme(self):
        """Assert optional LANE_* defaults in README.md match lane.config.load()."""
        cfg = lane_config.load(REQUIRED_CONFIG_ENV)
        documented_defaults = extract_config_table_defaults(README.read_text(encoding="utf-8"))
        config_vars = set(ENV_VAR_RE.findall(CONFIG_SOURCE.read_text(encoding="utf-8")))
        optional_vars = sorted(config_vars - set(REQUIRED_CONFIG_ENV))
        self.assertTrue(optional_vars, "expected optional LANE_* vars in lane/config.py")
        for var in optional_vars:
            with self.subTest(var=var):
                self.assertIn(
                    var,
                    documented_defaults,
                    f"README.md Configuration table is missing optional default for {var}",
                )
                field_name = var.removeprefix("LANE_").lower()
                actual_default = str(getattr(cfg, field_name))
                self.assertEqual(
                    documented_defaults[var],
                    actual_default,
                    f"README.md default for {var} does not match lane/config.py",
                )


if __name__ == "__main__":
    unittest.main()
