import json
import unittest
import unittest.mock

from lane import prbody

VALID_PLAN = {
    "why": "Keep brace scanning to a single pass.",
    "summary": ["Collapse duplicate JSON decode loop into one pass."],
    "acceptance": [
        "Single pass returns the last plan dict.",
        "Fallback returns the last non-plan dict.",
        "All unit tests pass.",
    ],
    "size": "s",
    "out_of_scope": "Other modules under lane/.",
}

PLAN = {
    "why": "A 13 lb turkey needs 4 days, not 3.",
    "summary": ["thaw_days rounds up"],
    "acceptance": ["13 lb gives 4", "12 lb still gives 3", "checks pass"],
    "size": "XS",
    "out_of_scope": "Roasting times.",
}


class LastJsonObjectTests(unittest.TestCase):
    """Tests for extracting the final JSON object from agent output."""

    def test_flat_plan_object(self):
        text = json.dumps(VALID_PLAN)
        self.assertEqual(prbody.last_json_object(text), VALID_PLAN)

    def test_plan_with_only_why_or_only_summary(self):
        """Accept plan objects containing only why or only summary."""
        only_why = {"why": "Needed for clarity", "meta": {"nested": True}}
        self.assertEqual(prbody.last_json_object(json.dumps(only_why)), only_why)

        only_summary = {"summary": ["Did the thing"], "meta": {"nested": True}}
        self.assertEqual(
            prbody.last_json_object(json.dumps(only_summary)),
            only_summary,
        )

    def test_plan_with_nested_dicts_returns_outer_plan(self):
        nested_plan = {
            "why": "Fix parser",
            "summary": ["Handle nested metadata"],
            "meta": {"a": {"b": 1}, "c": 2},
        }
        text = "Final result:\n" + json.dumps(nested_plan)
        self.assertEqual(prbody.last_json_object(text), nested_plan)

    def test_later_non_plan_dict_does_not_override_earlier_plan(self):
        plan = {"why": "Main reason", "summary": ["Change"]}
        trailing = {"status": "done", "count": 3}
        text = f"Plan: {json.dumps(plan)}\nStats: {json.dumps(trailing)}"
        self.assertEqual(prbody.last_json_object(text), plan)

    def test_later_plan_dict_overrides_earlier_plan(self):
        first = {"why": "Draft", "summary": ["Old"]}
        second = {"why": "Final", "summary": ["New"], "extra": {"k": "v"}}
        text = f"{json.dumps(first)}\nRevised:\n{json.dumps(second)}"
        self.assertEqual(prbody.last_json_object(text), second)

    def test_only_non_plan_dicts_returns_last_dict(self):
        first = {"a": 1}
        second = {"b": 2}
        text = f"{json.dumps(first)} then {json.dumps(second)}"
        self.assertEqual(prbody.last_json_object(text), second)

    def test_empty_dict_returned_when_only_empty_dict_present(self):
        self.assertEqual(prbody.last_json_object("result: {}"), {})

    def test_leading_trailing_prose_and_malformed_braces(self):
        plan = {"why": "Handle prose", "summary": ["Skip bad braces"]}
        text = (
            "Leading {not json} and {broken: 1 text\n"
            "```json\n"
            f"{json.dumps(plan)}\n"
            "```\n"
            "Trailing { also invalid and {still: broken"
        )
        self.assertEqual(prbody.last_json_object(text), plan)

    def test_no_json_or_empty_string_returns_none(self):
        for text in ("", "   ", "plain prose without braces", "{unclosed", "{{{"):
            with self.subTest(text=text):
                self.assertIsNone(prbody.last_json_object(text))

    def test_non_dict_json_returns_none(self):
        for text in ('[1, 2, 3]', '"just a string"', "42", "true", "null"):
            with self.subTest(text=text):
                self.assertIsNone(prbody.last_json_object(text))

    def test_decodes_each_opening_brace_in_a_single_pass(self):
        """Ensure JSON decoding visits each opening brace once."""
        nested_plan = {
            "why": "Single pass",
            "summary": ["Avoid rescanning"],
            "meta": {"inner": {"leaf": 1}},
        }
        text = "prefix {bad " + json.dumps(nested_plan) + " {also bad"
        expected_braces = text.count("{")

        orig_raw_decode = json.JSONDecoder.raw_decode
        call_count = 0

        def counting_raw_decode(self, s, idx=0):
            """Count raw_decode invocations while delegating to stdlib."""
            nonlocal call_count
            call_count += 1
            return orig_raw_decode(self, s, idx)

        with unittest.mock.patch.object(
            json.JSONDecoder, "raw_decode", counting_raw_decode
        ):
            result = prbody.last_json_object(text)

        self.assertEqual(result, nested_plan)
        self.assertEqual(call_count, expected_braces)


class NeutralTests(unittest.TestCase):
    """Tests for neutralising issue and pull request references."""

    def test_strips_github_issue_and_pull_urls(self):
        """Strip GitHub issue and pull request URLs regardless of case."""
        cases = (
            (
                "see https://github.com/o/r/issues/12 for context",
                "see (link removed) for context",
            ),
            (
                "see http://github.com/o/r/pull/34#discussion_r1 now",
                "see (link removed) now",
            ),
            ("HTTPS://GITHUB.COM/org/repo/ISSUES/99", "(link removed)"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(prbody.neutral(raw), expected)

    def test_rewrites_gh_shorthand(self):
        """Rewrite GH-N shorthand into neutral issue text."""
        self.assertEqual(
            prbody.neutral("tracks GH-42 and gh-7"),
            "tracks issue 42 and issue 7",
        )

    def test_rewrites_hash_and_owner_repo_references(self):
        cases = (
            ("follow-up to #15", "follow-up to issue 15"),
            ("see owner/repo#23 and my.org/my-repo#4", "see issue 23 and issue 4"),
            ("  padded #8  ", "padded issue 8"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(prbody.neutral(raw), expected)


class ValidatePlanTests(unittest.TestCase):
    """Direct unit tests for normalizing and validating PR plan dicts."""

    def test_normalizes_and_neutralizes_valid_plan(self):
        """Normalize whitespace, uppercase size, filter blanks, and neutralize refs."""
        raw_plan = {
            "why": "  Follow up on #12 and https://github.com/o/r/issues/5  ",
            "summary": [
                "",
                "   ",
                "  Update GH-9 handling  ",
                "  Keep owner/repo#3 intact  ",
            ],
            "acceptance": [
                "  ",
                " Handles #1 ",
                "",
                " Handles GH-2 ",
                " Passes checks ",
            ],
            "size": "  s  ",
            "out_of_scope": "  Unrelated #99 changes  ",
        }
        result = prbody._validate_plan(raw_plan)
        self.assertEqual(
            result,
            (
                "Follow up on issue 12 and (link removed)",
                ["Update issue 9 handling", "Keep issue 3 intact"],
                ["Handles issue 1", "Handles issue 2", "Passes checks"],
                "S",
                "Unrelated issue 99 changes",
            ),
        )

    def test_rejects_missing_or_invalid_fields(self):
        """Raise InvalidPlan with invalid_pr_plan for each invalid plan field."""
        bad_cases = (
            ("missing why", dict(VALID_PLAN, why="   "), "no why"),
            ("empty summary", dict(VALID_PLAN, summary=["", "  "]), "no summary"),
            (
                "too few acceptance after blank filtering",
                dict(VALID_PLAN, acceptance=["one", "   ", "two", ""]),
                "fewer than 3 acceptance criteria",
            ),
            (
                "invalid size",
                dict(VALID_PLAN, size="XL"),
                "size not one of XS/S/M/L",
            ),
            (
                "missing out_of_scope",
                dict(VALID_PLAN, out_of_scope="  "),
                "no out of scope",
            ),
        )
        for label, plan, expected_msg in bad_cases:
            with self.subTest(label=label):
                with self.assertRaises(prbody.InvalidPlan) as ctx:
                    prbody._validate_plan(plan)
                self.assertEqual(ctx.exception.code, "invalid_pr_plan")
                self.assertIn(expected_msg, str(ctx.exception))

    def test_collects_all_validation_problems_in_order(self):
        """Report all missing fields in order for an empty plan dict."""
        with self.assertRaises(prbody.InvalidPlan) as ctx:
            prbody._validate_plan({})
        self.assertEqual(ctx.exception.code, "invalid_pr_plan")
        self.assertEqual(
            str(ctx.exception),
            "PR plan rejected: no why, no summary, fewer than 3 acceptance criteria,"
            " size not one of XS/S/M/L, no out of scope",
        )


class RenderTests(unittest.TestCase):
    """Tests for validating and rendering pull request plan bodies."""

    def test_renders_valid_plan(self):
        """Render a valid plan with all required fleet sections."""
        body = prbody.render(42, VALID_PLAN)
        self.assertIn("## Why\n\nKeep brace scanning to a single pass.", body)
        self.assertIn(
            "## Summary\n\n- Collapse duplicate JSON decode loop into one pass.",
            body,
        )
        self.assertIn("## Acceptance criteria", body)
        self.assertEqual(body.count("- [ ] "), 3)
        self.assertIn("Size: S", body)
        self.assertIn("## Out of scope\n\nOther modules under lane/.", body)
        self.assertIn("Refs #42", body)

    def test_missing_or_invalid_fields_raise_invalid_pr_plan(self):
        """Reject missing or invalid plan fields with invalid_pr_plan."""
        bad_cases = (
            ("missing why", dict(VALID_PLAN, why="   "), "no why"),
            ("empty summary", dict(VALID_PLAN, summary=["", "  "]), "no summary"),
            (
                "too few acceptance",
                dict(VALID_PLAN, acceptance=["one", "two"]),
                "fewer than 3 acceptance criteria",
            ),
            ("invalid size", dict(VALID_PLAN, size="XL"), "size not one of XS/S/M/L"),
            (
                "missing out_of_scope",
                dict(VALID_PLAN, out_of_scope=""),
                "no out of scope",
            ),
        )
        for label, plan, expected_msg in bad_cases:
            with self.subTest(label=label):
                with self.assertRaises(prbody.InvalidPlan) as ctx:
                    prbody.render(42, plan)
                self.assertEqual(ctx.exception.code, "invalid_pr_plan")
                self.assertIn(expected_msg, str(ctx.exception))

    def test_closing_keyword_raises_pr_plan_closing_keyword(self):
        plan_with_closing_url = dict(VALID_PLAN, why="Fixes https://example.com/issues/42")
        with self.assertRaises(prbody.InvalidPlan) as ctx:
            prbody.render(42, plan_with_closing_url)
        self.assertEqual(ctx.exception.code, "pr_plan_closing_keyword")
        self.assertIn("closing keyword", str(ctx.exception))


class PullRequestBody(unittest.TestCase):
    """End-to-end tests for fleet PR body formatting and plan extraction."""

    def test_renders_the_fleet_format(self):
        """Render fleet headings, checkboxes, size, and Refs line."""
        body = prbody.render(7, PLAN)
        for heading in (
            "## Why",
            "## Summary",
            "## Acceptance criteria",
            "## Out of scope",
        ):
            self.assertIn(heading, body)
        self.assertEqual(body.count("- [ ] "), 3)
        self.assertIn("Size: XS", body)
        self.assertIn("Refs #7", body)

    def test_rejects_too_few_criteria(self):
        """Raise ValueError when fewer than three acceptance criteria are given."""
        with self.assertRaises(ValueError):
            prbody.render(7, dict(PLAN, acceptance=["one", "two"]))

    def test_neutralises_issue_references_in_agent_prose(self):
        """Neutralise closing keywords and issue references in agent prose."""
        for why in (
            "This closes #7 for good.",
            "Fixes: owner/repo#7",
            "see https://github.com/o/r/issues/7",
            "Closes HTTPS://GITHUB.COM/o/r/issues/7",
            "resolves GH-7",
        ):
            body = prbody.render(7, dict(PLAN, why=why))
            self.assertIsNone(prbody.CLOSING.search(body), why)
            self.assertEqual(body.count("#7"), 1)  # only the Refs line

    def test_finds_the_plan_at_the_end_of_the_agent_message(self):
        """Extract the fenced JSON plan block from the end of agent output."""
        text = (
            "Done. Tests went red then green.\n\n```json\n"
            + json.dumps(PLAN)
            + "\n```"
        )
        self.assertEqual(prbody.last_json_object(text), PLAN)


if __name__ == "__main__":
    unittest.main()
