import unittest

from app.calculator import add


class AdditionTests(unittest.TestCase):
    def test_positive_integers_are_added(self):
        self.assertEqual(add(2, 3), 5)

    def test_negative_integers_are_added(self):
        self.assertEqual(add(-2, -3), -5)

    def test_zero_on_the_left_preserves_the_other_operand(self):
        self.assertEqual(add(0, 7), 7)

    def test_zero_on_the_right_preserves_the_other_operand(self):
        self.assertEqual(add(7, 0), 7)


if __name__ == "__main__":
    unittest.main()
