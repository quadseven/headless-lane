"""Shared exception types for the headless-lane worker runtime."""


class Rejected(Exception):
    """The work does not meet the bar; the PR is not opened."""

    def __init__(self, message: str, code: str = "rejected") -> None:
        super().__init__(message)
        self.code = code


class GitHubRequestError(ValueError):
    """A GitHub call violated URL or path safety rules."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class GitHubAPIError(RuntimeError):
    """The GitHub API returned an HTTP error."""

    def __init__(self, message: str, code: str = "github_api_error") -> None:
        super().__init__(message)
        self.code = code
