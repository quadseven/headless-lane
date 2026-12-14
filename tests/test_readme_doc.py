"""Regression tests keeping README.md in sync with the repository."""

import ast
import json
import pathlib
import re
import unittest

from lane import config as lane_config

ROOT = pathlib.Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
APP_MANIFEST = ROOT / "deploy" / "app-manifest.json"
CONFIG_SOURCE = ROOT / "lane" / "config.py"
SERVER_SOURCE = ROOT / "lane" / "server.py"
CONFIG_SOURCES = (CONFIG_SOURCE, SERVER_SOURCE)
REQUIRED_CONFIG_ENV = {
    "LANE_REPO": "owner/repo",
    "LANE_APP_ID": "1",
    "LANE_INSTALLATION_ID": "1",
}

ENV_VAR_RE = re.compile(r"\bLANE_[A-Z0-9_]+\b")
FENCED_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
REPO_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/?$")
HTTP_ENDPOINT_BULLET_RE = re.compile(r"^- `((?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) /\S*)`:(.*)")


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


def extract_markdown_section(markdown: str, heading: str) -> str:
    """Return the body lines of a level-2 markdown section matching heading."""
    in_section = False
    lines = []
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped == heading:
            in_section = True
            continue
        if in_section and stripped.startswith("## "):
            break
        if in_section:
            lines.append(line)
    return "\n".join(lines)


def extract_config_table_vars(markdown: str) -> list[str]:
    """Return all LANE_* variable names listed in README.md's Configuration table, preserving duplicates."""
    section = extract_markdown_section(markdown, "## Configuration")
    vars_found: list[str] = []
    for line in section.splitlines():
        stripped = line.strip()
        if not (stripped.startswith("|") and stripped.endswith("|")):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not cells:
            continue
        var_match = INLINE_CODE_RE.fullmatch(cells[0])
        if var_match and ENV_VAR_RE.fullmatch(var_match.group(1)):
            vars_found.append(var_match.group(1))
    return vars_found


def extract_config_table_defaults(markdown: str) -> dict[str, str]:
    """Return a mapping of optional LANE_* env vars to their documented defaults in README.md."""
    section = extract_markdown_section(markdown, "## Configuration")
    defaults: dict[str, str] = {}
    for line in section.splitlines():
        stripped = line.strip()
        if not (stripped.startswith("|") and stripped.endswith("|")):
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


def _is_self_path(node: ast.AST) -> bool:
    """Return True if an AST node represents the attribute access self.path."""
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
        and node.attr == "path"
    )


def extract_server_routes(source: str) -> set[str]:
    """Return HTTP routes (e.g. 'GET /healthz') handled by do_<METHOD> in lane/server.py."""
    tree = ast.parse(source)
    routes: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or not node.name.startswith("do_"):
            continue
        method = node.name.removeprefix("do_")
        for subnode in ast.walk(node):
            if not isinstance(subnode, ast.Compare) or len(subnode.ops) != 1 or len(subnode.comparators) != 1:
                continue
            if not isinstance(subnode.ops[0], (ast.Eq, ast.NotEq)):
                continue
            left, right = subnode.left, subnode.comparators[0]
            if _is_self_path(left) and isinstance(right, ast.Constant) and isinstance(right.value, str):
                path = right.value
            elif _is_self_path(right) and isinstance(left, ast.Constant) and isinstance(left.value, str):
                path = left.value
            else:
                continue
            if path.startswith("/"):
                routes.add(f"{method} {path}")
    return routes


def extract_documented_http_endpoints(markdown: str) -> dict[str, str]:
    """Return a mapping of documented 'METHOD /path' endpoints to their descriptions in README.md."""
    section = extract_markdown_section(markdown, "## HTTP endpoints")
    endpoints: dict[str, str] = {}
    current_endpoint = None
    current_lines: list[str] = []
    for line in section.splitlines():
        match = HTTP_ENDPOINT_BULLET_RE.match(line)
        if match:
            if current_endpoint is not None:
                endpoints[current_endpoint] = " ".join(current_lines).strip()
            current_endpoint = match.group(1)
            current_lines = [match.group(2).strip()]
        elif current_endpoint is not None:
            if line.strip() == "":
                endpoints[current_endpoint] = " ".join(current_lines).strip()
                current_endpoint = None
                current_lines = []
            else:
                current_lines.append(line.strip())
    if current_endpoint is not None:
        endpoints[current_endpoint] = " ".join(current_lines).strip()
    return endpoints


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

    def test_config_table_has_no_duplicate_vars(self):
        """Assert README.md's Configuration table does not list any LANE_* variable more than once."""
        vars_found = extract_config_table_vars(README.read_text(encoding="utf-8"))
        self.assertTrue(vars_found, "expected LANE_* rows in README.md Configuration table")
        duplicates = sorted({var for var in vars_found if vars_found.count(var) > 1})
        self.assertEqual(
            duplicates,
            [],
            f"duplicate LANE_* rows in README.md Configuration table: {duplicates}",
        )

    def test_http_endpoints_match_server(self):
        """Assert every HTTP route in lane/server.py is documented accurately in README.md."""
        server_routes = extract_server_routes(SERVER_SOURCE.read_text(encoding="utf-8"))
        self.assertTrue(server_routes, "expected HTTP routes in lane/server.py")
        documented = extract_documented_http_endpoints(README.read_text(encoding="utf-8"))
        self.assertEqual(
            set(documented),
            server_routes,
            "README.md HTTP endpoints section does not match routes in lane/server.py",
        )
        healthz_doc = documented["GET /healthz"]
        self.assertNotIn(
            '"last"',
            healthz_doc,
            "README.md GET /healthz documentation must not claim removed field 'last'",
        )
        self.assertIn('"ok"', healthz_doc)
        self.assertIn('"busy"', healthz_doc)


if __name__ == "__main__":
    unittest.main()
