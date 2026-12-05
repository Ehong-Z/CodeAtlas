import unittest

from app.tui.banner import WORDMARK, banner_fragments
from app.tui.text import cell_width


class BannerTests(unittest.TestCase):
    def test_banner_fits_beside_wide_compass_and_keeps_btop_shading(self):
        self.assertEqual(len(WORDMARK), 6)
        self.assertLessEqual(max(map(cell_width, WORDMARK)), 71)
        for row, text in enumerate(WORDMARK):
            fragments = banner_fragments(text, row)
            self.assertEqual(''.join(value for _, value in fragments), text)
            shades = {style for style, value in fragments if value.strip()}
            self.assertEqual(len(shades), 2 if '█' in text else 1)
        self.assertNotEqual(banner_fragments('╚', 0), banner_fragments('╚', 5))
