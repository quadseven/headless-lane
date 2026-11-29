"""Pie arithmetic for dessert planning."""


def pie_slices(guests: int, slices_per_pie: int = 8) -> int:
    """Whole pies to bake so every guest gets two slices."""
    if guests < 0:
        raise ValueError("guests cannot be negative")
    slices = guests * 2
    return -(-slices // slices_per_pie)
