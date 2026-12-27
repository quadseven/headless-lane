import unittest

from kitchen import turkey


class ThawDays(unittest.TestCase):
    def test_whole_multiples_of_four(self):
        self.assertEqual(turkey.thaw_days(12), 3)
        self.assertEqual(turkey.thaw_days(16), 4)

    def test_partial_four_pounds_rounds_up(self):
        # Source: issue #2: thaw_days(13) returns 4 (one day per 4 lb, rounded up);
        # the rule gives 1 lb a day and 12.5 lb a fourth day.
        self.assertEqual(turkey.thaw_days(13), 4)
        self.assertEqual(turkey.thaw_days(1), 1)
        self.assertEqual(turkey.thaw_days(12.5), 4)

    def test_rejects_weightless_turkey(self):
        with self.assertRaises(ValueError):
            turkey.thaw_days(0)


class RoastMinutes(unittest.TestCase):
    def test_unstuffed(self):
        self.assertEqual(turkey.roast_minutes(12), 156)

    def test_stuffed(self):
        self.assertEqual(turkey.roast_minutes(12, stuffed=True), 180)
