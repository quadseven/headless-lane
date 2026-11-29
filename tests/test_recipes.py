import unittest

from kitchen import recipes


class Scale(unittest.TestCase):
    def test_doubles(self):
        self.assertEqual(recipes.scale({"cranberries_g": 340}, 4, 8), {"cranberries_g": 680})
