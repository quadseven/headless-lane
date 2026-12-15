"""GitHub issue trust-gate GraphQL query construction, parsing, and evaluation.

Helpers with no third-party or transport imports extracted from ``lane.github``
so trust-gate query building, response validation, and edit/retitle/label
evaluation can be tested and maintained independently of HTTP transport and App
authentication.
"""

from .errors import GitHubAPIError, GitHubRequestError
from .sanitize import hidden_markup as _default_hidden_markup

BATCH_SIZE = 10

TRUST_FIELDS = (
    "lastEditedAt title body bodyText "
    "timelineItems(itemTypes:[LABELED_EVENT,RENAMED_TITLE_EVENT],last:50){nodes{"
    "... on LabeledEvent{createdAt label{name} actor{login}} "
    "... on RenamedTitleEvent{createdAt}}}"
)


def validate_issue_numbers(numbers) -> list[int]:
    """Validate positive integer issue numbers and deduplicate preserving order."""
    validated: list[int] = []
    seen: set[int] = set()
    for number in numbers:
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            raise GitHubRequestError(
                f"invalid issue number: {number!r}",
                code="invalid_issue_number",
            )
        if number not in seen:
            seen.add(number)
            validated.append(number)
    return validated


def build_single_query(*, fields: str = TRUST_FIELDS) -> str:
    """Build the GraphQL query for a single issue trust view."""
    return (
        "query($o:String!,$n:String!,$i:Int!)"
        f"{{repository(owner:$o,name:$n){{issue(number:$i){{{fields}}}}}}}"
    )


def build_batch_query(
    chunk: list[int],
    *,
    fields: str = TRUST_FIELDS,
) -> tuple[str, list[tuple[str, int]]]:
    """Build an aliased GraphQL query and (alias, number) pairs for one chunk."""
    validated = validate_issue_numbers(chunk)
    aliases = [(f"i{idx}", num) for idx, num in enumerate(validated)]
    selection = " ".join(
        f"{alias}: issue(number: {num}){{{fields}}}" for alias, num in aliases
    )
    query = (
        "query($o:String!,$n:String!)"
        f"{{repository(owner:$o,name:$n){{{selection}}}}}"
    )
    return query, aliases


def build_batch_queries(
    numbers,
    *,
    batch_size: int = BATCH_SIZE,
    fields: str = TRUST_FIELDS,
) -> list[tuple[str, list[tuple[str, int]]]]:
    """Validate, deduplicate, and chunk issue numbers into batched GraphQL queries."""
    validated = validate_issue_numbers(numbers)
    if not validated:
        return []
    return [
        build_batch_query(validated[offset : offset + batch_size], fields=fields)
        for offset in range(0, len(validated), batch_size)
    ]


def graphql_repository(data) -> dict:
    """Extract data.repository from a GraphQL response, surfacing errors if absent."""
    payload = data if isinstance(data, dict) else {}
    gql_data = payload.get("data")
    repo = gql_data.get("repository") if isinstance(gql_data, dict) else None
    if isinstance(repo, dict):
        return repo
    if payload.get("errors"):
        raise GitHubAPIError(
            f"GitHub POST /graphql -> errors: {str(payload['errors'])[:300]}",
            code="github_api_error",
        )
    return {}


def edited_after(issue: dict, nodes: list[dict], labelled_at: str) -> str | None:
    """Fail closed: an edit or rename at or after the label time voids it."""
    if issue.get("lastEditedAt") and issue["lastEditedAt"] >= labelled_at:
        return "edited after it was labelled"
    if any("label" not in e and e.get("createdAt", "") >= labelled_at for e in nodes):
        return "retitled after it was labelled"
    return None


def evaluate_trust(
    issue,
    label: str,
    labeller_reason,
    *,
    hidden_markup=_default_hidden_markup,
    edited_after_fn=edited_after,
) -> tuple[str | None, dict[str, str] | None]:
    """Evaluate a single issue trust view and return ``(reason, visible)``.

    Enforces short-circuit precedence: unreadable issue, missing label event,
    hidden markup in raw body, edit/retitle at or after labelling, and labeller
    permission check. Returns ``(None, {"title": ..., "body": ...})`` when all
    checks pass, or ``(reason, None)`` on the first rejection.
    """
    if not issue:
        return "issue not readable", None
    nodes = [e for e in issue["timelineItems"]["nodes"] if e]
    labelled = [e for e in nodes if (e.get("label") or {}).get("name") == label]
    if not labelled:
        return "no label event", None
    last = labelled[-1]
    reason = (
        hidden_markup(issue.get("body") or "")
        or edited_after_fn(issue, nodes, last["createdAt"])
        or labeller_reason(last)
    )
    if reason is not None:
        return reason, None
    visible = {
        "title": issue.get("title", ""),
        "body": issue.get("bodyText", ""),
    }
    return None, visible
