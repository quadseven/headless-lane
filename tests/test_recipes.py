import unittest

from kitchen import recipes


class Scale(unittest.TestCase):
    def test_doubles(self):
        self.assertEqual(recipes.scale({"cranberries_g": 340}, 4, 8), {"cranberries_g": 680})

    def test_zero_source_servings_raise_value_error_with_the_bad_value(self):
        with self.assertRaisesRegex(ValueError, "0"):
            recipes.scale({"cranberries_g": 340}, 0, 8)

    def test_negative_source_servings_raise_value_error(self):
        with self.assertRaisesRegex(ValueError, "-4"):
            recipes.scale({"cranberries_g": 340}, -4, 8)

    def test_negative_target_servings_raise_value_error(self):
        with self.assertRaisesRegex(ValueError, "-8"):
            recipes.scale({"cranberries_g": 340}, 4, -8)

    def test_zero_target_servings_are_valid(self):
        self.assertEqual(
            recipes.scale({"cranberries_g": 340}, 4, 0),
            {"cranberries_g": 0},
        )
