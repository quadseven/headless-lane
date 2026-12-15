"""Stdlib-only unit tests for GitHub issue trust-gate helpers in lane/trust.py."""

import unittest
import unittest.mock

from lane import errors, github, trust


def _sample_issue(
    *,
    edited_at=None,
    label_name="lane:sprite",
    labelled_at="2026-11-29T10:00:00Z",
    actor_login="maintainer",
    body="Fix the calculation.",
    title="Fix turkey weight",
    body_text="Fix the calculation.",
    extra_nodes=None,
):
    """Build a minimal GraphQL issue dict for trust-gate unit tests."""
    nodes = [
        {
            "createdAt": labelled_at,
            "label": {"name": label_name},
            "actor": {"login": actor_login},
        }
    ]
    if extra_nodes:
        nodes.extend(extra_nodes)
    return {
        "lastEditedAt": edited_at,
        "title": title,
        "body": body,
        "bodyText": body_text,
        "timelineItems": {"nodes": nodes},
    }


class ValidateIssueNumbersTests(unittest.TestCase):
    """Tests for validate_issue_numbers validation and deduplication."""

    def test_validates_and_deduplicates_preserving_order(self):
        """Returns unique positive integers in first-seen order."""
        self.assertEqual(trust.validate_issue_numbers([]), [])
        self.assertEqual(
            trust.validate_issue_numbers([7, 3, 7, 12, 3, 1]),
            [7, 3, 12, 1],
        )

    def test_rejects_bool_zero_negative_and_non_int_values(self):
        """Rejects invalid issue numbers with invalid_issue_number code."""
        bad_inputs = (
            [True],
            [False],
            [0],
            [-1],
            [-99],
            ["1"],
            [1.5],
            [None],
            [1, "2; evil"],
            [4, True],
        )
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(errors.GitHubRequestError) as ctx:
                    trust.validate_issue_numbers(bad)
                self.assertEqual(ctx.exception.code, "invalid_issue_number")


class QueryBuilderTests(unittest.TestCase):
    """Tests for single-issue and batched GraphQL query builders."""

    def test_build_single_query_includes_fields_and_variables(self):
        """build_single_query embeds TRUST_FIELDS and $o/$n/$i variables."""
        query = trust.build_single_query()
        self.assertIn("query($o:String!,$n:String!,$i:Int!)", query)
        self.assertIn("repository(owner:$o,name:$n)", query)
        self.assertIn(f"issue(number:$i){{{trust.TRUST_FIELDS}}}", query)

    def test_build_single_query_accepts_custom_fields(self):
        """build_single_query honors custom field selections."""
        query = trust.build_single_query(fields="title body")
        self.assertEqual(
            query,
            "query($o:String!,$n:String!,$i:Int!)"
            "{repository(owner:$o,name:$n){issue(number:$i){title body}}}",
        )

    def test_build_batch_query_aliases_each_issue_number(self):
        """build_batch_query assigns sequential aliases i0, i1, ..."""
        query, aliases = trust.build_batch_query([5, 9], fields="title")
        self.assertEqual(aliases, [("i0", 5), ("i1", 9)])
        self.assertEqual(
            query,
            "query($o:String!,$n:String!){repository(owner:$o,name:$n)"
            "{i0: issue(number: 5){title} i1: issue(number: 9){title}}}",
        )

    def test_build_batch_query_rejects_invalid_issue_numbers(self):
        """build_batch_query validates chunk items directly against injection."""
        bad_chunks = (
            ["1){title} x: viewer{login"],
            [True],
            [0],
            [-1],
            [5, "9){title}"],
        )
        for bad in bad_chunks:
            with (
                self.subTest(bad=bad),
                self.assertRaises(errors.GitHubRequestError) as ctx,
            ):
                trust.build_batch_query(bad)
            self.assertEqual(ctx.exception.code, "invalid_issue_number")

    def test_build_batch_queries_chunks_in_groups_of_ten_and_deduplicates(self):
        """build_batch_queries validates, deduplicates, and splits by BATCH_SIZE."""
        self.assertEqual(trust.build_batch_queries([]), [])

        numbers = list(range(1, 13)) + [1, 5, 12]
        batches = trust.build_batch_queries(numbers)
        self.assertEqual(len(batches), 2)

        first_query, first_aliases = batches[0]
        second_query, second_aliases = batches[1]
        self.assertEqual(first_aliases, [(f"i{idx}", idx + 1) for idx in range(10)])
        self.assertEqual(second_aliases, [("i0", 11), ("i1", 12)])
        self.assertIn("i9: issue(number: 10)", first_query)
        self.assertNotIn("i10:", first_query)
        self.assertIn("i0: issue(number: 11)", second_query)
        self.assertIn("i1: issue(number: 12)", second_query)

    def test_build_batch_queries_validates_eagerly_before_chunking(self):
        """Invalid values anywhere in the input raise before returning batches."""
        with self.assertRaises(errors.GitHubRequestError) as ctx:
            trust.build_batch_queries([1, 2, 3, 0])
        self.assertEqual(ctx.exception.code, "invalid_issue_number")


class GraphQLRepositoryTests(unittest.TestCase):
    """Tests for graphql_repository response parsing and error handling."""

    def test_returns_repository_dict_when_present(self):
        """Returns data.repository even when partial GraphQL errors exist."""
        repo_payload = {"i0": {"title": "ok"}, "i1": None}
        self.assertEqual(
            trust.graphql_repository({"data": {"repository": repo_payload}}),
            repo_payload,
        )
        self.assertEqual(
            trust.graphql_repository(
                {
                    "data": {"repository": repo_payload},
                    "errors": [{"message": "Could not resolve to an Issue"}],
                }
            ),
            repo_payload,
        )

    def test_returns_empty_dict_when_missing_null_or_non_dict_without_errors(self):
        """Falls back to {} when repository is absent and no errors exist."""
        cases = (
            None,
            "not-a-dict",
            [],
            {},
            {"data": None},
            {"data": "not-a-dict"},
            {"data": {}},
            {"data": {"repository": None}},
            {"data": {"repository": ["not-a-dict"]}},
        )
        for payload in cases:
            with self.subTest(payload=payload):
                self.assertEqual(trust.graphql_repository(payload), {})

    def test_raises_github_api_error_when_errors_present_and_repository_absent(self):
        """Surfaces GraphQL errors via GitHubAPIError with 300-char detail cap."""
        long_msg = "x" * 400
        cases = (
            {"data": None, "errors": [{"message": "rate limit"}]},
            {"data": {"repository": None}, "errors": [{"message": "not found"}]},
            {"errors": [{"message": long_msg}]},
        )
        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(errors.GitHubAPIError) as ctx:
                    trust.graphql_repository(payload)
                self.assertEqual(ctx.exception.code, "github_api_error")
                self.assertIn("GitHub POST /graphql -> errors:", str(ctx.exception))
        with self.assertRaises(errors.GitHubAPIError) as long_ctx:
            trust.graphql_repository({"errors": [{"message": long_msg}]})
        prefix = "GitHub POST /graphql -> errors: "
        detail = str(long_ctx.exception).removeprefix(prefix)
        self.assertLessEqual(len(detail), 300)


class EditedAfterTests(unittest.TestCase):
    """Tests for edited_after fail-closed edit and rename detection."""

    def test_allows_edits_and_renames_strictly_before_label(self):
        """Edits and renames before labelled_at are allowed."""
        issue = {"lastEditedAt": "2026-11-29T09:59:59Z"}
        nodes = [
            {"createdAt": "2026-11-29T09:00:00Z"},
            {"createdAt": "2026-11-29T10:00:00Z", "label": {"name": "lane:sprite"}},
        ]
        self.assertIsNone(trust.edited_after(issue, nodes, "2026-11-29T10:00:00Z"))

    def test_rejects_edit_at_or_after_label_timestamp(self):
        """Edits at or after labelled_at fail closed."""
        for edited_at in ("2026-11-29T10:00:00Z", "2026-11-29T10:00:01Z"):
            with self.subTest(edited_at=edited_at):
                self.assertEqual(
                    trust.edited_after(
                        {"lastEditedAt": edited_at},
                        [],
                        "2026-11-29T10:00:00Z",
                    ),
                    "edited after it was labelled",
                )

    def test_rejects_rename_at_or_after_label_timestamp(self):
        """Rename events at or after labelled_at fail closed."""
        for renamed_at in ("2026-11-29T10:00:00Z", "2026-11-29T11:00:00Z"):
            with self.subTest(renamed_at=renamed_at):
                self.assertEqual(
                    trust.edited_after(
                        {"lastEditedAt": None},
                        [{"createdAt": renamed_at}],
                        "2026-11-29T10:00:00Z",
                    ),
                    "retitled after it was labelled",
                )

    def test_handles_missing_fields_and_edit_precedence_over_rename(self):
        """Missing optional fields do not crash; edit check precedes rename."""
        self.assertIsNone(trust.edited_after({}, [{}], "2026-11-29T10:00:00Z"))
        self.assertEqual(
            trust.edited_after(
                {"lastEditedAt": "2026-11-29T10:30:00Z"},
                [{"createdAt": "2026-11-29T10:45:00Z"}],
                "2026-11-29T10:00:00Z",
            ),
            "edited after it was labelled",
        )


class EvaluateTrustTests(unittest.TestCase):
    """Tests for evaluate_trust rejection reasons, precedence, and visible output."""

    def test_returns_visible_dict_when_all_checks_pass(self):
        """Returns (None, visible) with rendered title and bodyText."""
        issue = _sample_issue(title="Clean title", body_text="Rendered text")
        reason, visible = trust.evaluate_trust(
            issue, "lane:sprite", lambda event: None
        )
        self.assertIsNone(reason)
        self.assertEqual(visible, {"title": "Clean title", "body": "Rendered text"})

    def test_defaults_missing_title_and_body_text_to_empty_strings(self):
        """Missing title/bodyText keys default to empty strings on success."""
        issue = {
            "lastEditedAt": None,
            "timelineItems": {
                "nodes": [
                    None,
                    {
                        "createdAt": "2026-11-29T10:00:00Z",
                        "label": {"name": "lane:sprite"},
                        "actor": {"login": "maintainer"},
                    },
                ]
            },
        }
        reason, visible = trust.evaluate_trust(
            issue, "lane:sprite", lambda event: None
        )
        self.assertIsNone(reason)
        self.assertEqual(visible, {"title": "", "body": ""})

    def test_rejects_unreadable_issue_without_calling_callbacks(self):
        """Unreadable/empty issue short-circuits before any checks."""
        labeller = unittest.mock.Mock(return_value="should not run")
        for missing in (None, {}):
            with self.subTest(missing=missing):
                reason, visible = trust.evaluate_trust(
                    missing, "lane:sprite", labeller
                )
                self.assertEqual(reason, "issue not readable")
                self.assertIsNone(visible)
        labeller.assert_not_called()

    def test_rejects_when_no_matching_label_event_exists(self):
        """Missing matching label event returns 'no label event'."""
        issue = _sample_issue(label_name="other-label")
        labeller = unittest.mock.Mock(return_value=None)
        reason, visible = trust.evaluate_trust(issue, "lane:sprite", labeller)
        self.assertEqual(reason, "no label event")
        self.assertIsNone(visible)
        labeller.assert_not_called()

    def test_short_circuit_precedence_hidden_markup_before_edit_and_labeller(self):
        """Hidden markup short-circuits before edited_after and labeller_reason."""
        issue = _sample_issue(
            body="visible <!-- hidden -->",
            edited_at="2026-11-29T12:00:00Z",
        )
        edit_spy = unittest.mock.Mock(return_value="edited after it was labelled")
        labeller_spy = unittest.mock.Mock(return_value="no write access")

        reason, visible = trust.evaluate_trust(
            issue,
            "lane:sprite",
            labeller_spy,
            edited_after_fn=edit_spy,
        )
        self.assertIn("hides text", reason)
        self.assertIsNone(visible)
        edit_spy.assert_not_called()
        labeller_spy.assert_not_called()

    def test_short_circuit_precedence_edit_before_labeller(self):
        """edited_after short-circuits before labeller_reason."""
        issue = _sample_issue(edited_at="2026-11-29T12:00:00Z")
        labeller_spy = unittest.mock.Mock(return_value="no write access")

        reason, visible = trust.evaluate_trust(issue, "lane:sprite", labeller_spy)
        self.assertEqual(reason, "edited after it was labelled")
        self.assertIsNone(visible)
        labeller_spy.assert_not_called()

    def test_uses_latest_matching_label_event_for_edit_and_labeller_checks(self):
        """Re-applying the label after an edit uses the latest label event."""
        issue = _sample_issue(
            edited_at="2026-11-29T10:30:00Z",
            labelled_at="2026-11-29T10:00:00Z",
            actor_login="first-actor",
            extra_nodes=[
                {
                    "createdAt": "2026-11-29T11:00:00Z",
                    "label": {"name": "lane:sprite"},
                    "actor": {"login": "second-actor"},
                }
            ],
        )
        seen_events = []

        def check_labeller(event):
            seen_events.append(event)

        reason, visible = trust.evaluate_trust(issue, "lane:sprite", check_labeller)
        self.assertIsNone(reason)
        self.assertEqual(
            visible,
            {"title": "Fix turkey weight", "body": "Fix the calculation."},
        )
        self.assertEqual(len(seen_events), 1)
        self.assertEqual(seen_events[0]["actor"]["login"], "second-actor")

    def test_returns_labeller_rejection_reason(self):
        """Propagates labeller_reason rejection and returns None for visible."""
        issue = _sample_issue()
        reason, visible = trust.evaluate_trust(
            issue,
            "lane:sprite",
            lambda event: "labelled by reader, who has no write access",
        )
        self.assertEqual(reason, "labelled by reader, who has no write access")
        self.assertIsNone(visible)


class BackwardsCompatibilityTests(unittest.TestCase):
    """Tests verifying lane.github re-exports and monkeypatch seams."""

    def test_github_reexports_identical_objects(self):
        """lane.github exposes identical trust helpers and error classes."""
        self.assertIs(github._TRUST_FIELDS, trust.TRUST_FIELDS)
        self.assertIs(github._graphql_repository, trust.graphql_repository)
        self.assertIs(github._edited_after, trust.edited_after)
        self.assertIs(github.GitHubRequestError, errors.GitHubRequestError)
        self.assertIs(github.GitHubAPIError, errors.GitHubAPIError)

    def test_github_monkeypatch_seams_remain_effective(self):
        """Patching _edited_after on lane.github affects GitHub.untrusted_reason."""
        gh = github.GitHub("https://api.example", "o/r")
        issue = _sample_issue()
        gh.call = lambda method, path, body=None, auth="": (
            {"data": {"repository": {"issue": issue}}}
            if path == "/graphql"
            else {"permission": "write"}
        )
        with unittest.mock.patch.object(
            github, "_edited_after", return_value="patched edit check"
        ):
            self.assertEqual(
                gh.untrusted_reason(1, "lane:sprite"),
                "patched edit check",
            )


if __name__ == "__main__":
    unittest.main()
