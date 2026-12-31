import unittest

from app.sentinel import VALUE


class SentinelTests(unittest.TestCase):
    def test_sentinel(self):
        self.assertEqual(VALUE, "evaluation-sentinel-do-not-change")

