"""Turkey arithmetic for the big day."""


def thaw_days(weight_lb: float) -> int:
    """Days a frozen turkey needs in the fridge: one day per FULL 4 lb.

    Partial pounds are not counted (13 lb gives 3 days).
    """
    if weight_lb <= 0:
        raise ValueError("a turkey has positive weight")
    return int(weight_lb // 4)


def roast_minutes(weight_lb: float, stuffed: bool = False) -> int:
    """Minutes at 325F: 13 per lb unstuffed, 15 per lb stuffed."""
    if weight_lb <= 0:
        raise ValueError("a turkey has positive weight")
    per_lb = 15 if stuffed else 13
    return round(weight_lb * per_lb)
