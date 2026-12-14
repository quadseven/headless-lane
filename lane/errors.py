"""Shared exception types for the headless-lane worker runtime."""


class Rejected(Exception):
    """The work does not meet the bar; the PR is not opened."""

    def __init__(self, message: str, code: str = "rejected") -> None:
        super().__init__(message)
        self.code = code
