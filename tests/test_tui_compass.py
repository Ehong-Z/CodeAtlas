import copy
import math
import unittest
from unittest.mock import patch
from prompt_toolkit.utils import get_cwidth

from app.tui import compass
from app.tui.compass import compass_frame


def styled_assets(*, static_frames=False):
    assets = copy.deepcopy(compass._assets())
    assets["version"] = 2
    assets["colors"] = {"rim": "#787878", "label": "#aaaaaa", "needle": "#eeeeee", "turned": "#d0d0d0"}
    for name in ("wide", "narrow"):
        source = assets[name]
        if static_frames:
            source["frames"] = [source["frames"][0]] * 80
        source["styled_frames"] = []
        for index, rows in enumerate(source["frames"]):
            runs = [{"x": 0, "y": row, "text": text, "color": "rim"} for row, text in enumerate(rows)]
            runs.extend({"x": column, "y": row, "text": char, "color": "label"}
                for row, text in enumerate(rows) for column, char in enumerate(text) if char in "NWSE")
            runs.append({"x": source["width"] // 2, "y": source["height"] // 2, "text": "+",
                "color": "needle" if index == 0 else "turned"})
            source["styled_frames"].append(runs)
    return assets


class CompassTests(unittest.TestCase):
    def test_styled_fragments_match_plain_frames_through_crop_and_padding(self):
        assets = styled_assets()
        with patch.object(compass, "_assets", return_value=assets):
            for width, height in ((28, 14), (20, 10), (36, 20), (30, 15), (7, 5), (1, 1)):
                for elapsed in (0, .15, 2, 7.9):
                    with self.subTest(width=width, height=height, elapsed=elapsed):
                        fragments = compass._compass_frame_fragments(width, height, elapsed)
                        self.assertEqual("\n".join("".join(text for _, text in row) for row in fragments),
                            compass_frame(width, height, elapsed))
                        cells = [[style for style, text in row for _ in text] for row in fragments]
                        self.assertTrue(all(len(row) == width for row in cells))
                        self.assertEqual(cells[height // 2][width // 2], "#eeeeee" if elapsed == 0 else "#d0d0d0")
                        if (width, height) == (36, 20):
                            self.assertTrue(all(not style for style in cells[0]))
                            self.assertEqual(cells[height // 2][:4], [""] * 4)

    def test_styled_fragments_preserve_static_and_legacy_behavior(self):
        assets = styled_assets()
        with patch.object(compass, "_assets", return_value=assets):
            north = compass._compass_frame_fragments(44, 20)
            for elapsed, animate in ((3, False), (math.nan, True), (-1, True), (8, True)):
                self.assertEqual(compass._compass_frame_fragments(44, 20, elapsed, animate), north)
            self.assertEqual(compass._compass_frame_fragments(0, 8), [])
            self.assertEqual(compass._compass_frame_fragments(20, 0), [])
            with self.assertRaises(ValueError):
                compass._compass_frame_fragments(-1, 8)
            for name in ("wide", "narrow"):
                del assets[name]["styled_frames"]
            fragments = compass._compass_frame_fragments(44, 20)
            self.assertEqual(fragments, [[("", row)] for row in compass_frame(44, 20).splitlines()])

    def test_all_frames_fit_and_cardinals_and_axle_stay_fixed(self):
        for width, height in ((28, 14), (20, 10)):
            first = compass_frame(width, height).splitlines()
            anchors = {(x, y): c for y, row in enumerate(first) for x, c in enumerate(row) if c in "NWSE"}
            self.assertEqual(set(anchors.values()), set("NWSE"))
            for index in range(80):
                rows = compass_frame(width, height, index / 10).splitlines()
                self.assertEqual(len(rows), height)
                self.assertTrue(all(len(row) == width and all(get_cwidth(char) == 1 for char in row) for row in rows))
                self.assertEqual(rows[height // 2][width // 2], "+")
                for (x, y), label in anchors.items():
                    self.assertEqual(rows[y][x], label)

    def test_loop_motion_and_static_north(self):
        north = compass_frame(44, 20)
        self.assertNotEqual(north, compass_frame(44, 20, 2))
        self.assertEqual(north, compass_frame(44, 20, 8))
        self.assertEqual(north, compass_frame(44, 20, 3, animate=False))
        self.assertEqual(north, compass_frame(44, 20, math.nan))
        self.assertEqual(north, compass_frame(44, 20, -1))

    def test_fit_crop_and_empty(self):
        for width, height in ((52, 26), (30, 15), (7, 5), (1, 1)):
            rows = compass_frame(width, height).splitlines()
            self.assertEqual(len(rows), height)
            self.assertTrue(all(len(row) == width for row in rows))
            self.assertEqual(rows[height // 2][width // 2], "+")
        self.assertEqual(compass_frame(0, 8), "")
        self.assertEqual(compass_frame(20, 0), "")
        with self.assertRaises(ValueError):
            compass_frame(-1, 8)
