import unittest

from kitchen import recipes


class Scale(unittest.TestCase):
    def test_doubles(self):
        self.assertEqual(recipes.scale({"cranberries_g": 340}, 4, 8), {"cranberries_g": 680})

    def test_zero_or_negative_source_servings_raise_value_error(self):
        for servings in (0, -2):
            with self.subTest(from_servings=servings):
                with self.assertRaises(ValueError) as error:
                    recipes.scale({"cranberries_g": 340}, servings, 8)
                self.assertIn(str(servings), str(error.exception))

    def test_negative_target_servings_raise_value_error(self):
        with self.assertRaises(ValueError) as error:
            recipes.scale({"cranberries_g": 340}, 4, -2)
        self.assertIn("-2", str(error.exception))

    def test_zero_target_servings_produce_zero_quantities(self):
        self.assertEqual(recipes.scale({"cranberries_g": 340}, 4, 0), {"cranberries_g": 0})
