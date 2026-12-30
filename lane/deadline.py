"""Monotonic wall-clock deadline helpers shared across lane modules."""

import time

from .errors import Rejected


def make_deadline(seconds: float) -> float:
    """Return a monotonic deadline ``seconds`` from now."""
    return time.monotonic() + seconds


def remaining(deadline: float) -> float:
    """Return non-negative monotonic seconds remaining until ``deadline``."""
    return max(0.0, deadline - time.monotonic())


def require_budget(
    deadline: float | None,
    cap: float | None = None,
    operation: str = "operation",
) -> float:
    """Return bounded remaining seconds until ``deadline``, or raise timeout.

    When ``deadline`` is ``None``, returns ``cap`` (or ``0.0`` if both are
    ``None``). When ``deadline`` has expired, raises ``Rejected`` with
    ``code="timeout"``.
    """
    if deadline is None:
        return 0.0 if cap is None else cap
    left = remaining(deadline)
    if left <= 0:
        raise Rejected(
            f"wall-clock budget expired before {operation}",
            code="timeout",
        )
    return left if cap is None else min(cap, left)
