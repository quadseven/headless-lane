import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
CONFIG_SOURCES = (ROOT / "lane" / "config.py", ROOT / "lane" / "server.py")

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
        if entry.is_file() and entry.suffix in (".sh", ".py") and entry.name != "__init__.py":
            expected.add(entry.relative_to(ROOT).as_posix())
    return expected


class ReadmeDoc(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
