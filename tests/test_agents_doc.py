"""Regression tests keeping AGENTS.md in sync with the repository."""

import unittest

from lane import config as lane_config
from lane.checks import FORBIDDEN_PREFIXES
from tests.test_readme_doc import ROOT, extract_repo_paths

AGENTS = ROOT / "AGENTS.md"
BEGIN_MARKER = "<!-- BEGIN fleet-rules"
END_MARKER = "<!-- END fleet-rules -->"
PITFALLS_HEADING = "## Pitfalls"


def _repo_section(text: str) -> str:
    """Return the portion of AGENTS.md below the managed fleet-rules block."""
    _, sep, after = text.partition(END_MARKER)
    if not sep:
        return ""
    return after


def _expected_layout_paths() -> set[str]:
    """Return repo-relative paths for all lane/ Python modules and deploy/ scripts and config files."""
    expected: set[str] = set()
    for directory, suffixes in (
        (ROOT / "lane", (".py",)),
        (ROOT / "deploy", (".sh", ".py", ".json")),
    ):
        for entry in directory.rglob("*"):
            if not entry.is_file() or entry.name == "__init__.py":
                continue
            if entry.suffix not in suffixes:
                continue
            rel = entry.relative_to(ROOT)
            if any(part.startswith(".") for part in rel.parts):
                continue
            expected.add(rel.as_posix())
    return expected


class AgentsDoc(unittest.TestCase):
    """Verify AGENTS.md preserves managed markers and documents accurate repo facts."""

    def test_managed_block_and_pitfalls_present(self):
        """Assert AGENTS.md exists and preserves the fleet-rules markers and Pitfalls heading."""
        self.assertTrue(AGENTS.is_file(), "AGENTS.md must exist at the repo root")
        text = AGENTS.read_text(encoding="utf-8")
        begin_idx = text.find(BEGIN_MARKER)
        end_idx = text.find(END_MARKER)
        self.assertNotEqual(begin_idx, -1, f"AGENTS.md is missing {BEGIN_MARKER!r}")
        self.assertNotEqual(end_idx, -1, f"AGENTS.md is missing {END_MARKER!r}")
        self.assertLess(begin_idx, end_idx, "fleet-rules BEGIN marker must precede END marker")
        section_lines = _repo_section(text).splitlines()
        self.assertIn(
            PITFALLS_HEADING,
            section_lines,
            f"AGENTS.md is missing {PITFALLS_HEADING!r} below the fleet-rules block",
        )

    def test_backticked_repo_paths_exist(self):
        """Assert every backticked repository-relative path in AGENTS.md exists under ROOT."""
        text = AGENTS.read_text(encoding="utf-8")
        paths = extract_repo_paths(text)
        self.assertTrue(paths, "AGENTS.md should document repository-relative paths")
        for rel in sorted(paths):
            with self.subTest(path=rel):
                target = (ROOT / rel).resolve()
                self.assertTrue(
                    target.is_relative_to(ROOT),
                    f"AGENTS.md path escapes repo root: {rel}",
                )
                self.assertTrue(target.exists(), f"AGENTS.md references missing path: {rel}")
                if rel.endswith("/"):
                    self.assertTrue(
                        target.is_dir(), f"AGENTS.md directory path is not a dir: {rel}"
                    )
                else:
                    self.assertFalse(
                        target.is_dir(),
                        f"AGENTS.md directory path must end with '/': {rel}",
                    )

    def test_documented_check_cmd_matches_config_default(self):
        """Assert AGENTS.md documents the default LANE_CHECK_CMD from lane/config.py."""
        cfg = lane_config.load(
            {
                "LANE_REPO": "owner/repo",
                "LANE_APP_ID": "1",
                "LANE_INSTALLATION_ID": "1",
            }
        )
        section = _repo_section(AGENTS.read_text(encoding="utf-8"))
        self.assertIn(
            f"`{cfg.check_cmd}`",
            section,
            f"AGENTS.md must document default LANE_CHECK_CMD: {cfg.check_cmd}",
        )

    def test_documented_forbidden_prefixes_match_checks(self):
        """Assert AGENTS.md documents every prefix in lane/checks.py."""
        self.assertTrue(
            FORBIDDEN_PREFIXES,
            "expected non-empty FORBIDDEN_PREFIXES in lane/checks.py",
        )
        section = _repo_section(AGENTS.read_text(encoding="utf-8"))
        missing = [prefix for prefix in FORBIDDEN_PREFIXES if f"`{prefix}`" not in section]
        self.assertEqual(
            missing,
            [],
            f"AGENTS.md is missing documented FORBIDDEN_PREFIXES: {missing}",
        )

    def test_lane_and_deploy_files_are_documented(self):
        """Assert every non-__init__.py lane/ module and deploy/ file is documented below fleet-rules."""
        expected = _expected_layout_paths()
        self.assertTrue(expected, "expected lane/ and deploy/ files to check against AGENTS.md")
        documented = extract_repo_paths(_repo_section(AGENTS.read_text(encoding="utf-8")))
        missing = sorted(expected - documented)
        self.assertEqual(
            missing,
            [],
            f"AGENTS.md is missing documented lane/ or deploy/ paths: {missing}",
        )


if __name__ == "__main__":
    unittest.main()
