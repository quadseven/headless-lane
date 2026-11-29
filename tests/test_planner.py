import unittest

from kitchen.__main__ import main, plan


class Planner(unittest.TestCase):
    def test_plans_a_12_lb_turkey_for_eight(self):
        self.assertEqual(plan(12, 8).splitlines(), [
            "thaw: 3 day(s) in the fridge",
            "roast: 156 minutes at 325F",
            "gravy: stock_cups 4, flour_tbsp 6, butter_tbsp 6",
        ])

    def test_usage_without_two_arguments(self):
        self.assertEqual(main(["12"]), 2)


if __name__ == "__main__":
    unittest.main()
