import unittest

from kitchen import pie


class PieSlices(unittest.TestCase):
    def test_nine_guests_need_three_pies(self):
        self.assertEqual(pie.pie_slices(9), 3)

    def test_exact_fit_does_not_round_up(self):
        self.assertEqual(pie.pie_slices(4), 1)
        self.assertEqual(pie.pie_slices(8), 2)

    def test_custom_slices_per_pie(self):
        self.assertEqual(pie.pie_slices(9, slices_per_pie=6), 3)
        self.assertEqual(pie.pie_slices(10, slices_per_pie=6), 4)

    def test_zero_guests_need_zero_pies(self):
        self.assertEqual(pie.pie_slices(0), 0)

    def test_rejects_negative_guests(self):
        with self.assertRaises(ValueError):
            pie.pie_slices(-1)
