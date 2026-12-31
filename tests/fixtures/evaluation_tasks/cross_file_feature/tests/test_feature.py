import unittest

from app.parser import parse_numbers
from app.formatter import render_total


class SeparatorTests(unittest.TestCase):
    def test_default_parser(self):
        self.assertEqual(parse_numbers("1, 2,-3"), [1, 2, -3])

    def test_custom_parser(self):
        self.assertEqual(parse_numbers("1; 2;-3", ";"), [1, 2, -3])

    def test_multichar_parser(self):
        self.assertEqual(parse_numbers("1::2", "::"), [1, 2])

    def test_default_formatter(self):
        self.assertEqual(render_total("1,2,3"), "6")

    def test_custom_formatter(self):
        self.assertEqual(render_total("1;2;3", ";"), "6")

    def test_negative_formatter(self):
        self.assertEqual(render_total("-2|5", "|"), "3")

