"""Focused unit tests for lane.reasons allowlists and classifiers."""

import ast
import io
import os
import pathlib
import re
import subprocess
import tempfile
import unittest
import unittest.mock
import urllib.error

from lane import config, prbody, reasons, report, status, tick
from lane.errors import Rejected
from lane.github import GitHub

_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_PLAN = {
    "why": "A 13 lb turkey needs 4 days, not 3.",
    "summary": ["thaw_days rounds up"],
    "acceptance": ["13 lb gives 4", "12 lb still gives 3", "checks pass"],
    "size": "XS",
    "out_of_scope": "Roasting times.",
}

_ALLOWED_RAISE_DEFAULTS = {
    "Rejected": None,
    "GitCommandError": "git_error",
    "GitHubRequestError": None,
    "GitHubAPIError": "github_api_error",
    "InvalidPlan": None,
}


def _raise_call_name(func: ast.expr) -> str:
    """Return the unqualified name of a raise call target, or empty string."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _resolve_raise_code(
    node: ast.Raise, name: str, module_name: str
) -> tuple[str | None, str | None]:
    """Extract and validate the reason code for an allowlisted raise call."""
    kw = {k.arg: k.value for k in node.exc.keywords if k.arg is not None}
    if "code" in kw:
        code_node = kw["code"]
        is_str_const = isinstance(code_node, ast.Constant) and isinstance(
            code_node.value, str
        )
        if not is_str_const:
            return None, f"non-constant code at {module_name}:{node.lineno}"
        code = code_node.value
    elif _ALLOWED_RAISE_DEFAULTS[name] is not None:
        code = _ALLOWED_RAISE_DEFAULTS[name]
    else:
        return None, f"missing explicit code at {module_name}:{node.lineno}"
    if code not in reasons.FAILURE_REASONS:
        return None, f"unlisted code {code} at {module_name}:{node.lineno}"
    return code, None


def _func_param_names(func: ast.FunctionDef) -> set[str]:
    """Return all parameter names declared on a function definition."""
    args = func.args
    params = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    return {param.arg for param in params}


def _forwarded_code_param(
    node: ast.Raise, enclosing_func: dict[ast.AST, ast.FunctionDef]
) -> tuple[str, str] | None:
    """Return (helper_name, param_name) when raise forwards an enclosing code param."""
    func = enclosing_func.get(node)
    if func is None or not isinstance(node.exc, ast.Call):
        return None
    kw = {k.arg: k.value for k in node.exc.keywords if k.arg is not None}
    code_node = kw.get("code")
    if isinstance(code_node, ast.Name) and code_node.id in _func_param_names(func):
        return func.name, code_node.id
    return None


def _validate_forwarded_helper_calls(
    tree: ast.Module, helper_name: str, param_name: str, module_name: str
) -> tuple[set[str], int, list[str]]:
    """Validate every call site of a module-level code-forwarding raise helper."""
    codes: set[str] = set()
    count = 0
    violations: list[str] = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        if not (isinstance(call.func, ast.Name) and call.func.id == helper_name):
            continue
        kw = {k.arg: k.value for k in call.keywords if k.arg is not None}
        if param_name not in kw:
            violations.append(
                f"missing explicit {param_name} at {module_name}:{call.lineno}"
            )
            continue
        code_node = kw[param_name]
        is_str_const = isinstance(code_node, ast.Constant) and isinstance(
            code_node.value, str
        )
        if not is_str_const:
            violations.append(
                f"non-constant {param_name} at {module_name}:{call.lineno}"
            )
            continue
        code = code_node.value
        if code not in reasons.FAILURE_REASONS:
            violations.append(f"unlisted code {code} at {module_name}:{call.lineno}")
            continue
        codes.add(code)
        count += 1
    if count == 0 and not violations:
        violations.append(
            f"uncalled code-forwarding helper {helper_name} at {module_name}"
        )
    return codes, count, violations


def _check_lane_raise_sites(module_name: str, source: str):
    """Audit every raise statement in a lane module against reasons.FAILURE_REASONS."""
    tree = ast.parse(source, filename=module_name)
    enclosing_func: dict[ast.AST, ast.FunctionDef] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef):
            for child in ast.walk(stmt):
                enclosing_func[child] = stmt
    found_codes = set()
    raise_count = 0
    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Raise) or node.exc is None:
            continue
        if not isinstance(node.exc, ast.Call):
            violations.append(f"non-call raise at {module_name}:{node.lineno}")
            continue
        name = _raise_call_name(node.exc.func)
        if module_name == "config.py" and name == "SystemExit":
            continue
        if name not in _ALLOWED_RAISE_DEFAULTS:
            label = name or "<unknown>"
            violations.append(f"unmapped raise {label} at {module_name}:{node.lineno}")
            continue
        forwarded = _forwarded_code_param(node, enclosing_func)
        if forwarded is not None:
            helper_name, param_name = forwarded
            h_codes, h_count, h_violations = _validate_forwarded_helper_calls(
                tree, helper_name, param_name, module_name
            )
            found_codes.update(h_codes)
            raise_count += h_count
            violations.extend(h_violations)
            continue
        raise_count += 1
        code, violation = _resolve_raise_code(node, name, module_name)
        if violation is not None:
            violations.append(violation)
            continue
        found_codes.add(code)
    return found_codes, raise_count, violations


class ReasonAllowlists(unittest.TestCase):
    def test_failure_reasons_invariants(self):
        self.assertIsInstance(reasons.FAILURE_REASONS, dict)
        self.assertTrue(reasons.FAILURE_REASONS)
        for required in ("timeout", "rejected", "internal_error"):
            self.assertIn(required, reasons.FAILURE_REASONS)
        for code, summary in reasons.FAILURE_REASONS.items():
            with self.subTest(code=code):
                self.assertIsInstance(code, str)
                self.assertRegex(code, _SNAKE_CASE_RE)
                self.assertIsInstance(summary, str)
                self.assertTrue(summary.strip())

    def test_skip_reasons_invariants(self):
        self.assertIsInstance(reasons.SKIP_REASONS, dict)
        self.assertTrue(reasons.SKIP_REASONS)
        self.assertIn("untrusted_issue", reasons.SKIP_REASONS)
        for code, summary in reasons.SKIP_REASONS.items():
            with self.subTest(code=code):
                self.assertIsInstance(code, str)
                self.assertRegex(code, _SNAKE_CASE_RE)
                self.assertIsInstance(summary, str)
                self.assertTrue(summary.strip())

    def test_skip_lookup_tables_reference_allowlisted_codes(self):
        for raw, code in reasons._EXACT_SKIP_REASONS.items():
            with self.subTest(raw=raw):
                self.assertIn(code, reasons.SKIP_REASONS)
        for prefix, _required, code in reasons._PREFIX_SKIP_REASONS:
            with self.subTest(prefix=prefix):
                self.assertIn(code, reasons.SKIP_REASONS)


class ClassifyError(unittest.TestCase):
    def test_timeout_expired_takes_precedence(self):
        err = subprocess.TimeoutExpired(["python3"], 5)
        self.assertEqual(
            reasons.classify_error(err),
            ("timeout", reasons.FAILURE_REASONS["timeout"]),
        )
        # Even if a TimeoutExpired instance has a .code attribute, timeout wins.
        err.code = "git_error"
        self.assertEqual(
            reasons.classify_error(err),
            ("timeout", reasons.FAILURE_REASONS["timeout"]),
        )

    def test_allowlisted_code_attribute_maps_directly(self):
        codes = (
            "missing_tests",
            "invalid_pr_plan",
            "github_api_error",
            "git_error",
        )
        for code in codes:
            with self.subTest(code=code):
                err = RuntimeError("raw stderr should never appear")
                err.code = code
                got_code, got_summary = reasons.classify_error(err)
                self.assertEqual(got_code, code)
                self.assertEqual(got_summary, reasons.FAILURE_REASONS[code])
                self.assertNotIn("raw stderr", got_summary)

    def test_rejected_without_allowlisted_code_maps_to_rejected(self):
        err = Rejected("sensitive detail")
        code, summary = reasons.classify_error(err)
        self.assertEqual(code, "rejected")
        self.assertEqual(summary, reasons.FAILURE_REASONS["rejected"])
        self.assertNotIn("sensitive detail", summary)

    def test_rejected_with_unknown_or_non_string_code_falls_back_to_rejected(self):
        for bad_code in ("not_allowlisted", 123, None):
            with self.subTest(bad_code=bad_code):
                err = Rejected("sensitive detail", code=bad_code)
                self.assertEqual(
                    reasons.classify_error(err),
                    ("rejected", reasons.FAILURE_REASONS["rejected"]),
                )

    def test_unexpected_errors_fall_back_to_internal_error(self):
        for err in (
            RuntimeError("secret output"),
            ValueError("bad input"),
            KeyError("missing"),
        ):
            with self.subTest(exc_type=type(err).__name__):
                code, summary = reasons.classify_error(err)
                self.assertEqual(code, "internal_error")
                self.assertEqual(summary, reasons.FAILURE_REASONS["internal_error"])
                self.assertNotIn("secret output", summary)

    def test_unlisted_or_non_string_code_on_generic_error_maps_to_internal_error(self):
        for bad_code in ("unknown_reason", 42, ["git_error"]):
            with self.subTest(bad_code=bad_code):
                err = RuntimeError("secret")
                err.code = bad_code
                self.assertEqual(
                    reasons.classify_error(err),
                    ("internal_error", reasons.FAILURE_REASONS["internal_error"]),
                )


class ClassifySkip(unittest.TestCase):
    def test_exact_skip_matches(self):
        for raw, expected_code in reasons._EXACT_SKIP_REASONS.items():
            with self.subTest(raw=raw):
                self.assertEqual(reasons._match_skip_code(raw), expected_code)
                self.assertEqual(
                    reasons.classify_skip(raw),
                    (expected_code, reasons.SKIP_REASONS[expected_code]),
                )

    def test_prefix_skip_matches(self):
        cases = (
            (
                "labelled by outside_user, who has no write access",
                "untrusted_labeller",
                "outside_user",
            ),
            (
                "body hides text (comments, collapsed blocks or invisible characters)",
                "hidden_markup",
                "collapsed",
            ),
        )
        for raw, expected_code, raw_fragment in cases:
            with self.subTest(raw=raw):
                code, summary = reasons.classify_skip(raw)
                self.assertEqual(code, expected_code)
                self.assertEqual(summary, reasons.SKIP_REASONS[expected_code])
                self.assertNotIn(raw_fragment, summary)

    def test_prefix_match_requires_required_substring(self):
        raw = "labelled by maintainer, who has write access"
        self.assertEqual(
            reasons.classify_skip(raw),
            ("untrusted_issue", reasons.SKIP_REASONS["untrusted_issue"]),
        )

    def test_unrecognized_and_empty_inputs_fall_back_to_untrusted_issue(self):
        inputs = (
            "",
            None,
            "completely unknown reason",
            "  edited after it was labelled",
        )
        for raw in inputs:
            with self.subTest(raw=raw):
                code, summary = reasons.classify_skip(raw)
                self.assertEqual(code, "untrusted_issue")
                self.assertEqual(summary, reasons.SKIP_REASONS["untrusted_issue"])
                self.assertNotIn("completely unknown", summary)


class StatusReasonsBoundary(unittest.TestCase):
    """Verify legacy lane.reasons re-exports are retired on lane.status."""

    def test_status_does_not_expose_retired_reason_reexports(self):
        """Retired reason symbols are absent on lane.status and live in lane.reasons."""
        retired = (
            "FAILURE_REASONS",
            "SKIP_REASONS",
            "_EXACT_SKIP_REASONS",
            "_PREFIX_SKIP_REASONS",
            "classify_error",
            "_match_skip_code",
            "classify_skip",
        )
        for name in retired:
            with self.subTest(symbol=name):
                self.assertFalse(hasattr(status, name))
                self.assertTrue(hasattr(reasons, name))


class ReasonCodes(unittest.TestCase):
    """Tests for allowlisted reason-code mapping across lane modules."""

    def test_every_raise_site_in_lane_modules_maps_to_allowlisted_code(self):
        """Every raise in lane modules maps to an allowlisted failure reason code."""
        root = pathlib.Path(__file__).resolve().parent.parent / "lane"
        modules = sorted(p for p in root.glob("*.py") if p.name != "__init__.py")
        discovered_names = {p.name for p in modules}
        self.assertTrue(modules)
        self.assertNotIn("__init__.py", discovered_names)
        expected_modules = {
            "checks.py",
            "config.py",
            "github.py",
            "gitops.py",
            "prbody.py",
            "status.py",
            "tick.py",
        }
        self.assertTrue(expected_modules.issubset(discovered_names))

        found_codes = set()
        raise_count = 0
        violations = []
        for path in modules:
            mod_codes, mod_count, mod_violations = _check_lane_raise_sites(
                path.name, path.read_text(encoding="utf-8")
            )
            found_codes.update(mod_codes)
            raise_count += mod_count
            violations.extend(mod_violations)

        self.assertEqual(violations, [])
        self.assertGreater(raise_count, 0)
        self.assertTrue(found_codes)
        self.assertTrue(found_codes.issubset(reasons.FAILURE_REASONS))

    def test_raise_site_checker_rejects_unmapped_raises_and_unknown_codes(self):
        """AST raise-site checker flags unmapped raises and unknown reason codes."""
        codes, count, violations = _check_lane_raise_sites(
            "config.py",
            'raise SystemExit("missing setting")\n',
        )
        self.assertEqual((codes, count, violations), (set(), 0, []))

        codes, count, violations = _check_lane_raise_sites(
            "status.py",
            "try:\n    pass\nexcept OSError:\n    raise\n",
        )
        self.assertEqual((codes, count, violations), (set(), 0, []))

        codes, count, violations = _check_lane_raise_sites(
            "tick.py",
            'raise Rejected("no tests", code="missing_tests")\n',
        )
        self.assertEqual((codes, count, violations), ({"missing_tests"}, 1, []))

        bad_cases = (
            ("unmapped_exception", "example.py", 'raise RuntimeError("boom")\n'),
            ("system_exit_outside_config", "example.py", 'raise SystemExit("bye")\n'),
            (
                "unknown_reason_code",
                "tick.py",
                'raise Rejected("bad", code="not_a_real_code")\n',
            ),
            ("missing_explicit_code", "tick.py", 'raise Rejected("bad")\n'),
            ("dynamic_code", "tick.py", 'raise Rejected("bad", code=dynamic_code)\n'),
            ("non_call_raise", "tick.py", "raise err\n"),
        )
        for case_name, mod_name, snippet in bad_cases:
            with self.subTest(case=case_name):
                _, _, case_violations = _check_lane_raise_sites(mod_name, snippet)
                self.assertTrue(case_violations, f"expected violation for {case_name}")

    def test_raise_site_checker_validates_code_forwarding_helpers(self):
        """Forwarding raise helpers pass only when all calls use valid codes."""
        valid_snippet = (
            "def _fail(msg, *, code):\n"
            "    raise Rejected(msg, code=code)\n"
            "def caller():\n"
            '    _fail("a", code="checks_failed")\n'
            '    _fail("b", code="green_check_invalid")\n'
        )
        codes, count, violations = _check_lane_raise_sites("checks.py", valid_snippet)
        self.assertEqual(
            (codes, count, violations),
            ({"checks_failed", "green_check_invalid"}, 2, []),
        )

        bad_helpers = (
            (
                "uncalled_helper",
                "def _fail(msg, *, code):\n    raise Rejected(msg, code=code)\n",
            ),
            (
                "missing_code_at_call",
                (
                    "def _fail(msg, *, code):\n"
                    "    raise Rejected(msg, code=code)\n"
                    "def caller():\n"
                    '    _fail("a")\n'
                ),
            ),
            (
                "dynamic_code_at_call",
                (
                    "def _fail(msg, *, code):\n"
                    "    raise Rejected(msg, code=code)\n"
                    "def caller(dyn):\n"
                    '    _fail("a", code=dyn)\n'
                ),
            ),
            (
                "unlisted_code_at_call",
                (
                    "def _fail(msg, *, code):\n"
                    "    raise Rejected(msg, code=code)\n"
                    "def caller():\n"
                    '    _fail("a", code="not_a_real_code")\n'
                ),
            ),
        )
        for case_name, snippet in bad_helpers:
            with self.subTest(case=case_name):
                _, _, case_violations = _check_lane_raise_sites("checks.py", snippet)
                self.assertTrue(case_violations, f"expected violation for {case_name}")

    def test_prbody_errors_classify_as_pr_plan_rejections_not_internal_error(self):
        """PR plan validation errors map to specific PR plan reason codes."""
        with self.assertRaises(ValueError) as ctx1:
            prbody.render(7, dict(_PLAN, acceptance=["one"]))
        code1, summary1 = reasons.classify_error(ctx1.exception)
        self.assertEqual(code1, "invalid_pr_plan")
        self.assertIn("PR plan", summary1)

        with (
            unittest.mock.patch.object(prbody, "neutral", side_effect=lambda s: str(s)),
            self.assertRaises(ValueError) as ctx2,
        ):
            prbody.render(7, dict(_PLAN, why="Closes #7"))
        code2, summary2 = reasons.classify_error(ctx2.exception)
        self.assertEqual(code2, "pr_plan_closing_keyword")
        self.assertIn("closing keyword", summary2)

    def test_github_and_git_and_timeout_errors_map_without_leaking_raw_output(self):
        """GitHub, git, timeout, and fallback errors map without leaking raw text."""
        raw_stderr = "fatal: SECRET_TOKEN_XYZ /private/path/foo.py"
        gh = GitHub("https://api.example", "o/r", "t")
        with self.assertRaises(ValueError) as bad_path:
            gh.call("GET", "repos/o/r")
        self.assertEqual(
            reasons.classify_error(bad_path.exception)[0], "invalid_github_path"
        )

        gh_http = GitHub("http://api.example", "o/r", "t")
        with self.assertRaises(ValueError) as bad_url:
            gh_http.call("GET", "/repos/o/r")
        self.assertEqual(
            reasons.classify_error(bad_url.exception)[0], "insecure_github_url"
        )

        http_err = urllib.error.HTTPError(
            "https://api.example/x", 500, "err", {}, io.BytesIO(raw_stderr.encode())
        )
        gh_fail = GitHub(
            "https://api.example",
            "o/r",
            "t",
            opener=unittest.mock.Mock(side_effect=http_err),
        )
        with self.assertRaises(RuntimeError) as api_err:
            gh_fail.call("GET", "/repos/o/r")
        code, summary = reasons.classify_error(api_err.exception)
        self.assertEqual(code, "github_api_error")
        self.assertNotIn("SECRET_TOKEN_XYZ", summary)

        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError) as git_err:
                tick.git(["status"], d)
            code, summary = reasons.classify_error(git_err.exception)
            self.assertEqual(code, "git_error")
            self.assertNotIn(d, summary)

        code, summary = reasons.classify_error(subprocess.TimeoutExpired(["cmd"], 10))
        self.assertEqual(code, "timeout")
        self.assertIn("wall-clock", summary)

        # Fallback for unexpected error never leaks message
        code, summary = reasons.classify_error(RuntimeError(raw_stderr))
        self.assertEqual(code, "internal_error")
        self.assertNotIn("SECRET_TOKEN_XYZ", summary)

    def test_tick_reports_prbody_rejection_without_raw_details(self):
        """Tick reports PR plan rejection code in chat, comment, and status only."""
        with tempfile.TemporaryDirectory() as d:
            cfg = config.load(
                {
                    "LANE_REPO": "o/r",
                    "LANE_APP_ID": "1",
                    "LANE_INSTALLATION_ID": "2",
                    "LANE_WORKDIR": d,
                    "LANE_SANDBOX": os.path.join(d, "sandbox"),
                }
            )
            issue = {
                "number": 11,
                "title": "Fix bug",
                "body": "desc",
                "html_url": "https://example.com/11",
            }
            fake_gh = unittest.mock.Mock()
            fake_gh.queue.return_value = [issue]
            fake_gh.check_trust.return_value = (
                None,
                {"title": "Fix bug", "body": "desc"},
            )
            fake_gh.call.return_value = issue

            err = prbody.InvalidPlan(
                "PR plan rejected: SECRET_AGENT_TEXT", code="invalid_pr_plan"
            )
            sent = []
            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=fake_gh),
                unittest.mock.patch.object(tick, "work_one", side_effect=err),
                unittest.mock.patch.object(
                    report, "send", side_effect=lambda *a, **kw: sent.append(a) or True
                ),
            ):
                result = tick.tick(cfg)

            self.assertEqual(result, "stopped")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][1], "error")
            self.assertIn("invalid_pr_plan", sent[0][2])
            self.assertNotIn("SECRET_AGENT_TEXT", sent[0][2])
            self.assertNotIn("internal error", sent[0][2])

            fake_gh.comment.assert_called_once()
            comment_body = fake_gh.comment.call_args.args[1]
            self.assertIn("invalid_pr_plan", comment_body)
            self.assertNotIn("SECRET_AGENT_TEXT", comment_body)
            self.assertNotIn("internal error", comment_body)

            persisted = status.load(d)
            self.assertFalse(persisted["busy"])
            self.assertEqual(persisted["last"]["outcome"], "stopped")
            self.assertEqual(persisted["last"]["issue_number"], 11)
            self.assertEqual(persisted["last"]["reason_code"], "invalid_pr_plan")


if __name__ == "__main__":
    unittest.main()
