import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
CONFIG_SOURCES = (ROOT / "lane" / "config.py", ROOT / "lane" / "server.py")

ENV_VAR_RE = re.compile(r"\bLANE_[A-Z0-9_]+\b")
FENCED_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")


def extract_repo_paths(markdown: str) -> set[str]:
    """Return backticked repository-relative file/directory paths from markdown."""
    without_fences = FENCED_BLOCK_RE.sub("", markdown)
    paths = set()
    for span in INLINE_CODE_RE.findall(without_fences):
        if "/" not in span:
            continue
        if any(ch.isspace() for ch in span):
            continue
        if span.startswith(("/", "~/", "http://", "https://")):
            continue
        if "<" in span or ">" in span or "://" in span:
            continue
        paths.add(span)
    return paths


class ReadmeDoc(unittest.TestCase):
    def test_all_lane_env_vars_are_documented(self):
        readme = README.read_text(encoding="utf-8")
        referenced = set()
        for source in CONFIG_SOURCES:
            referenced.update(ENV_VAR_RE.findall(source.read_text(encoding="utf-8")))
        self.assertTrue(referenced, "expected LANE_* env vars in lane/config.py and lane/server.py")
        missing = sorted(var for var in referenced if f"`{var}`" not in readme)
        self.assertEqual(missing, [], f"undocumented LANE_* env vars in README.md: {missing}")

    def test_backticked_repo_paths_exist(self):
        readme = README.read_text(encoding="utf-8")
        paths = extract_repo_paths(readme)
        for expected in ("deploy/setup.sh", "deploy/seed.py", "kitchen/"):
            self.assertIn(expected, paths)
        for rel in sorted(paths):
            with self.subTest(path=rel):
                target = ROOT / rel
                self.assertTrue(target.exists(), f"README.md references missing path: {rel}")
                if rel.endswith("/"):
                    self.assertTrue(target.is_dir(), f"README.md directory path is not a dir: {rel}")


if __name__ == "__main__":
    unittest.main()
