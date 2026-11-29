"""Thanksgiving planner: python3 -m kitchen WEIGHT_LB GUESTS [--stuffed]"""

import sys

from kitchen.recipes import scale
from kitchen.turkey import roast_minutes, thaw_days

GRAVY_FOR_8 = {"stock_cups": 4, "flour_tbsp": 6, "butter_tbsp": 6}


def plan(weight_lb: float, guests: int, stuffed: bool = False) -> str:
    gravy = scale(GRAVY_FOR_8, 8, guests)
    lines = [
        f"thaw: {thaw_days(weight_lb)} day(s) in the fridge",
        f"roast: {roast_minutes(weight_lb, stuffed)} minutes at 325F",
        "gravy: " + ", ".join(f"{k} {v:g}" for k, v in gravy.items()),
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    stuffed = "--stuffed" in args
    args = [a for a in args if a != "--stuffed"]
    if len(args) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    print(plan(float(args[0]), int(args[1]), stuffed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
