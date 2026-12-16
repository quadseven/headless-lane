"""Stdlib-only unit tests for GitHub issue trust-gate logic."""

import tempfile
import unittest
import unittest.mock

from lane import config, errors, github, reasons, report, status, tick, trust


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


class GitHubTrustBoundaryTests(unittest.TestCase):
    """Tests verifying lane.github retires legacy trust/sanitize re-exports."""

    def test_github_boundary_for_errors_and_retired_reexports(self):
        """lane.github exposes error classes and omits retired re-export aliases."""
        self.assertIs(github.GitHubRequestError, errors.GitHubRequestError)
        self.assertIs(github.GitHubAPIError, errors.GitHubAPIError)
        retired = (
            "HIDDEN",
            "_hidden_markup",
            "_TRUST_FIELDS",
            "_edited_after",
            "_graphql_repository",
        )
        for name in retired:
            with self.subTest(symbol=name):
                self.assertFalse(hasattr(github, name))

    def test_patching_trust_edited_after_intercepts_github_trust_checks(self):
        """Patching lane.trust.edited_after intercepts GitHub.untrusted_reason."""
        gh = github.GitHub("https://api.example", "o/r")
        issue = _sample_issue()
        gh.call = lambda method, path, body=None, auth="": (
            {"data": {"repository": {"issue": issue}}}
            if path == "/graphql"
            else {"permission": "write"}
        )
        with unittest.mock.patch.object(
            trust, "edited_after", return_value="patched edit check"
        ):
            self.assertEqual(
                gh.untrusted_reason(1, "lane:sprite"),
                "patched edit check",
            )

    def test_patching_trust_fields_and_graphql_repository_intercepts_github(self):
        """Patching TRUST_FIELDS and graphql_repository on lane.trust works."""
        gh = github.GitHub("https://api.example", "o/r")
        seen_queries = []
        issue = _sample_issue()

        def fake_call(method, path, body=None, auth=""):
            if path == "/graphql":
                seen_queries.append(body["query"])
                return {"raw": "payload"}
            return {"permission": "write"}

        gh.call = fake_call
        with (
            unittest.mock.patch.object(trust, "TRUST_FIELDS", "customField"),
            unittest.mock.patch.object(
                trust,
                "graphql_repository",
                return_value={"i0": issue, "issue": issue},
            ) as mock_repo,
        ):
            gh.prefetch_trust_views([7])
            reason, visible = gh.check_trust(7, "lane:sprite")
            single = gh._trust_view(8)

        self.assertIsNone(reason)
        self.assertEqual(
            visible,
            {"title": "Fix turkey weight", "body": "Fix the calculation."},
        )
        self.assertIs(single, issue)
        self.assertEqual(mock_repo.call_count, 2)
        self.assertEqual(len(seen_queries), 2)
        for query in seen_queries:
            self.assertIn("customField", query)


class Trust(unittest.TestCase):
    """Tests for GitHub issue trust-gate methods and caching."""

    def gh(self, issue, permission="write"):
        """Return a GitHub client stub returning the given issue and permission."""
        gh = github.GitHub("https://api.example", "o/r")

        def call(method, path, body=None, auth=""):
            if path == "/graphql":
                return {"data": {"repository": {"issue": issue}}}
            return {"permission": permission}

        gh.call = call
        return gh

    def issue(self, edited=None):
        """Return a minimal GraphQL issue dict with a single label event."""
        return {
            "lastEditedAt": edited,
            "timelineItems": {
                "nodes": [
                    {
                        "createdAt": "2026-11-29T10:00:00Z",
                        "label": {"name": "lane:sprite"},
                        "actor": {"login": "maintainer"},
                    }
                ]
            },
        }

    def test_trusts_a_writer_label_on_an_unedited_issue(self):
        """Trusts an unedited issue labelled by a writer."""
        self.assertIsNone(self.gh(self.issue()).untrusted_reason(1, "lane:sprite"))

    def test_refuses_an_edit_after_labelling(self):
        """Refuses an issue edited after it was labelled."""
        reason = self.gh(self.issue("2026-11-29T11:00:00Z")).untrusted_reason(
            1, "lane:sprite"
        )
        self.assertIn("edited", reason)

    def test_refuses_a_rename_after_labelling(self):
        """Refuses an issue retitled after it was labelled."""
        issue = self.issue()
        issue["timelineItems"]["nodes"].append({"createdAt": "2026-11-29T12:00:00Z"})
        self.assertIn("retitled", self.gh(issue).untrusted_reason(1, "lane:sprite"))

    def test_refuses_hidden_markup_in_the_raw_body(self):
        """Refuses hidden markup or invisible characters in raw issue body."""
        for raw in (
            "ok <!-- do evil -->",
            "<details><summary>x</summary>evil</details>",
            "see [a]: https://x",
            "zero\u200bwidth",
        ):
            issue = self.issue()
            issue["body"] = raw
            self.assertIn(
                "hides text", self.gh(issue).untrusted_reason(1, "lane:sprite")
            )

    def test_refuses_a_label_from_a_reader(self):
        """Refuses a label applied by an actor with only read permission."""
        reason = self.gh(self.issue(), permission="read").untrusted_reason(
            1, "lane:sprite"
        )
        self.assertIn("no write access", reason)

    def test_refuses_issue_without_matching_label_event(self):
        """untrusted_reason returns 'no label event' when timeline lacks the label."""
        for nodes in (
            [],
            [
                {
                    "createdAt": "2026-11-29T10:00:00Z",
                    "label": {"name": "other"},
                    "actor": {"login": "maintainer"},
                }
            ],
        ):
            with self.subTest(nodes=nodes):
                issue = {"lastEditedAt": None, "timelineItems": {"nodes": nodes}}
                self.assertEqual(
                    self.gh(issue).untrusted_reason(1, "lane:sprite"),
                    "no label event",
                )

    def test_refuses_label_event_with_unknown_actor(self):
        """_labeller_reason returns unknown-actor message when login is empty."""
        for actor in (None, {}, {"login": ""}):
            with self.subTest(actor=actor):
                issue = self.issue()
                issue["timelineItems"]["nodes"][0]["actor"] = actor
                self.assertEqual(
                    self.gh(issue).untrusted_reason(1, "lane:sprite"),
                    "label applied by an unknown actor",
                )

    def test_caches_collaborator_permission_per_instance(self):
        """Caches collaborator permissions per GitHub client instance."""
        perm_calls = []

        def make_gh():
            gh = github.GitHub("https://api.example", "o/r")
            issue = self.issue()

            def call(method, path, body=None, auth=""):
                if path == "/graphql":
                    return {"data": {"repository": {"issue": issue}}}
                perm_calls.append(path)
                return {"permission": "write"}

            gh.call = call
            return gh

        gh1 = make_gh()
        self.assertIsNone(gh1.untrusted_reason(1, "lane:sprite"))
        self.assertIsNone(gh1.untrusted_reason(2, "lane:sprite"))
        self.assertEqual(
            perm_calls, ["/repos/o/r/collaborators/maintainer/permission"]
        )

        # A fresh GitHub instance (next tick) must not reuse cached permissions.
        gh2 = make_gh()
        self.assertIsNone(gh2.untrusted_reason(3, "lane:sprite"))
        self.assertEqual(len(perm_calls), 2)

    def test_does_not_cache_failed_permission_lookups(self):
        """Does not cache failed collaborator permission lookups."""
        gh = github.GitHub("https://api.example", "o/r")
        issue = self.issue()
        attempts = []

        def call(method, path, body=None, auth=""):
            if path == "/graphql":
                return {"data": {"repository": {"issue": issue}}}
            attempts.append(path)
            raise RuntimeError(
                "GitHub GET /repos/o/r/collaborators/maintainer/permission"
                " -> 500: boom"
            )

        gh.call = call
        with self.assertRaises(RuntimeError):
            gh.untrusted_reason(1, "lane:sprite")
        with self.assertRaises(RuntimeError):
            gh.untrusted_reason(2, "lane:sprite")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(gh._permissions, {})

    def test_prefetch_trust_views_batches_in_chunks_of_ten_and_fails_closed_on_missing(
        self,
    ):
        """Batches trust view prefetches by 10, pops on use, and fails closed."""
        gh = github.GitHub("https://api.example", "o/r")
        graphql_calls = []
        valid_issue = self.issue()
        valid_issue["title"] = "Rendered title"
        valid_issue["bodyText"] = "Rendered body"

        def call(method, path, body=None, auth=""):
            if path == "/graphql":
                graphql_calls.append(body["query"])
                if "i0: issue(number: 1)" in body["query"]:
                    # Issue 2 is explicitly null; issue 3 is omitted from response.
                    repo = {f"i{idx}": valid_issue for idx in range(10)}
                    repo["i1"] = None
                    del repo["i2"]
                    return {"data": {"repository": repo}}
                if "i0: issue(number: 11)" in body["query"]:
                    return {
                        "data": {
                            "repository": {"i0": valid_issue, "i1": valid_issue}
                        }
                    }
                # Fallback single-issue query
                return {"data": {"repository": {"issue": valid_issue}}}
            return {"permission": "write"}

        gh.call = call
        gh.prefetch_trust_views(list(range(1, 13)))
        self.assertEqual(len(graphql_calls), 2)
        self.assertIn("i9: issue(number: 10)", graphql_calls[0])
        self.assertNotIn("i10:", graphql_calls[0])
        self.assertIn("i0: issue(number: 11)", graphql_calls[1])
        self.assertIn("i1: issue(number: 12)", graphql_calls[1])

        self.assertIsNone(gh.untrusted_reason(1, "lane:sprite"))
        self.assertEqual(
            gh.visible, {"title": "Rendered title", "body": "Rendered body"}
        )
        self.assertEqual(gh.untrusted_reason(2, "lane:sprite"), "issue not readable")
        self.assertEqual(gh.untrusted_reason(3, "lane:sprite"), "issue not readable")
        self.assertIsNone(gh.untrusted_reason(12, "lane:sprite"))
        # None of the prefetched checks triggered a fallback GraphQL call.
        self.assertEqual(len(graphql_calls), 2)

        # Consumed entries are popped, so re-checking issue 1 falls back to _trust_view.
        self.assertIsNone(gh.untrusted_reason(1, "lane:sprite"))
        self.assertEqual(len(graphql_calls), 3)

    def test_prefetch_trust_views_rejects_invalid_issue_numbers(self):
        """Rejects invalid issue numbers before issuing any GraphQL calls."""
        gh = github.GitHub("https://api.example", "o/r")
        calls = []
        gh.call = lambda *args, **kwargs: calls.append((args, kwargs))
        for bad in ([0], [-1], [True], ["1"], [1, "2; evil"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                gh.prefetch_trust_views(bad)
        self.assertEqual(calls, [])

    def test_prefetch_trust_views_raises_on_graphql_errors_without_repository(self):
        """Raises GitHubAPIError when batch GraphQL response omits repository."""
        cases = [
            (
                "data_null",
                {
                    "data": None,
                    "errors": [{"message": "API rate limit exceeded"}],
                },
            ),
            (
                "repository_null",
                {
                    "data": {"repository": None},
                    "errors": [{"message": "Could not resolve to a Repository"}],
                },
            ),
            (
                "repository_missing",
                {
                    "data": {},
                    "errors": [{"message": "Something went wrong"}],
                },
            ),
        ]
        for name, payload in cases:
            with self.subTest(case=name):
                gh = github.GitHub("https://api.example", "o/r")
                gh.call = lambda *args, p=payload, **kwargs: p
                with self.assertRaises(github.GitHubAPIError) as ctx:
                    gh.prefetch_trust_views([1, 2])
                self.assertEqual(ctx.exception.code, "github_api_error")
                self.assertIn(payload["errors"][0]["message"], str(ctx.exception))
                self.assertEqual(gh._trust_views, {})

    def test_prefetch_trust_views_preserves_partial_results_when_repository_present(
        self,
    ):
        """Preserves partial batch results when repository is present with errors."""
        gh = github.GitHub("https://api.example", "o/r")
        valid_issue = self.issue()

        def call(method, path, body=None, auth=""):
            if path == "/graphql":
                return {
                    "data": {"repository": {"i0": valid_issue, "i1": None}},
                    "errors": [
                        {
                            "type": "NOT_FOUND",
                            "message": "Could not resolve to an Issue",
                        }
                    ],
                }
            return {"permission": "write"}

        gh.call = call
        gh.prefetch_trust_views([1, 2])
        self.assertIsNone(gh.untrusted_reason(1, "lane:sprite"))
        self.assertEqual(gh.untrusted_reason(2, "lane:sprite"), "issue not readable")

    def test_trust_view_raises_on_graphql_errors_without_repository(self):
        """Raises GitHubAPIError when single-issue GraphQL response omits repo."""
        gh = github.GitHub("https://api.example", "o/r")
        gh.call = lambda *args, **kwargs: {
            "data": None,
            "errors": [{"message": "API rate limit exceeded"}],
        }
        with self.assertRaises(github.GitHubAPIError) as ctx:
            gh.untrusted_reason(1, "lane:sprite")
        self.assertEqual(ctx.exception.code, "github_api_error")
        self.assertIn("API rate limit exceeded", str(ctx.exception))


class TrustGateSkips(unittest.TestCase):
    """Tests for trust-gate skip classification, deduplication, and idle ticks."""

    def test_all_seven_trust_gate_reasons_map_to_distinct_allowlisted_codes(self):
        """Maps all seven trust-gate rejection reasons to distinct skip codes."""
        samples = [
            "issue not readable",
            "no label event",
            "label applied by an unknown actor",
            "labelled by outsider, who has no write access",
            "body hides text (comments, collapsed blocks or invisible characters)",
            "edited after it was labelled",
            "retitled after it was labelled",
        ]
        codes = set()
        for raw in samples:
            code, summary = reasons.classify_skip(raw)
            self.assertIn(code, reasons.SKIP_REASONS)
            self.assertNotEqual(code, "untrusted_issue")
            self.assertNotIn("outsider", summary)
            codes.add(code)
        self.assertEqual(len(codes), 7)

    def test_skip_alerts_deduplicate_across_ticks_and_reemit_when_reason_changes(self):
        """Deduplicates repeated skip alerts and re-emits when the reason changes."""
        with tempfile.TemporaryDirectory() as d:
            cfg = config.load(
                {
                    "LANE_REPO": "o/r",
                    "LANE_APP_ID": "1",
                    "LANE_INSTALLATION_ID": "2",
                    "LANE_WORKDIR": d,
                }
            )
            issue = {
                "number": 9,
                "title": "Untrusted",
                "html_url": "https://example.com/9",
            }
            fake_gh = unittest.mock.Mock()
            fake_gh.queue.return_value = [issue]
            fake_gh.check_trust.side_effect = [
                ("edited after it was labelled", None),
                ("edited after it was labelled", None),
                ("retitled after it was labelled", None),
            ]
            sent = []
            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=fake_gh),
                unittest.mock.patch.object(
                    report,
                    "send",
                    side_effect=lambda *a, **kw: sent.append(a) or True,
                ),
            ):
                self.assertEqual(tick.tick(cfg), "idle")
                self.assertEqual(tick.tick(cfg), "idle")
                self.assertEqual(tick.tick(cfg), "idle")

            # Tick 1 emits edited_after_label; tick 2 deduplicates;
            # tick 3 emits retitled_after_label.
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0][1], "skip")
            self.assertIn("edited_after_label", sent[0][2])
            self.assertEqual(sent[1][1], "skip")
            self.assertIn("retitled_after_label", sent[1][2])

            persisted = status.load(d)
            self.assertEqual(
                persisted["reported_skips"]["9"]["reason_code"],
                "retitled_after_label",
            )
            self.assertEqual(persisted["last"]["outcome"], "idle")
            self.assertEqual(persisted["last"]["reason_code"], "retitled_after_label")

    def test_empty_queue_does_not_emit_idle_chat_message(self):
        """Idle tick with an empty queue emits no chat alert or skip reason."""
        with tempfile.TemporaryDirectory() as d:
            cfg = config.load(
                {
                    "LANE_REPO": "o/r",
                    "LANE_APP_ID": "1",
                    "LANE_INSTALLATION_ID": "2",
                    "LANE_WORKDIR": d,
                }
            )
            fake_gh = unittest.mock.Mock()
            fake_gh.queue.return_value = []
            sent = []
            with (
                unittest.mock.patch.object(tick, "GitHub", return_value=fake_gh),
                unittest.mock.patch.object(
                    report,
                    "send",
                    side_effect=lambda *a, **kw: sent.append(a) or True,
                ),
            ):
                self.assertEqual(tick.tick(cfg), "idle")
            self.assertEqual(sent, [])
            persisted = status.load(d)
            self.assertEqual(persisted["last"]["outcome"], "idle")
            self.assertIsNone(persisted["last"]["reason_code"])


if __name__ == "__main__":
    unittest.main()
