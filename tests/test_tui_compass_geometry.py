import importlib.util
from pathlib import Path
import unittest
from prompt_toolkit.utils import get_cwidth

SPEC = importlib.util.spec_from_file_location("compass_geometry",
    Path(__file__).resolve().parents[1] / "scripts/tui/compass_geometry.py")
GEOMETRY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GEOMETRY)


def frame_cells(frame):
    return {(run["x"] + offset, run["y"]): (char, run["color"])
            for run in frame for offset, char in enumerate(run["text"])}


class CompassGeometryTests(unittest.TestCase):
    def test_center_labels_bounds_and_hollow_lines_survive_all_frames(self):
        for width, height in ((28, 14), (20, 10)):
            compass = GEOMETRY.make_compass(width, height)
            center = width // 2, height // 2
            self.assertEqual(len(compass["frames"]), 80)
            for frame in compass["frames"]:
                cells = frame_cells(frame)
                for point, char in ((center, "+"), ((center[0], 0), "N"),
                        ((center[0], height - 1), "S"), ((0, center[1]), "W"),
                        ((width - 1, center[1]), "E")):
                    self.assertEqual(cells[point][0], char)
                self.assertEqual(sum(c == "+" for c, _ in cells.values()), 1)
                self.assertTrue(all(0 <= x < width and 0 <= y < height and get_cwidth(c) == 1
                                    and c in "NESW+─│╭╮╰╯┬├┴┤┼↑╱→╲↓←"
                                    for (x, y), (c, _) in cells.items()))
                self.assertTrue(any(c in "╭╮╰╯" for c, _ in cells.values()))
                self.assertGreaterEqual(len({color for _, color in cells.values()}), 4)

    def test_single_needle_turns_clockwise_and_case_has_front_depth(self):
        for width, height in ((28, 14), (20, 10)):
            compass = GEOMETRY.make_compass(width, height)
            cx, cy = compass["center"]
            for index, direction in ((0, "north"), (20, "east"),
                                     (40, "south"), (60, "west")):
                cells = frame_cells(compass["frames"][index])
                needle = [point for point, (_, color) in cells.items() if color == "metal_11"]
                vector = {"north": (0, -1), "east": (1, 0), "south": (0, 1), "west": (-1, 0)}[direction]
                tip = max(needle, key=lambda point: point[0] * vector[0] + point[1] * vector[1])
                self.assertTrue({"north": tip[1] < cy, "east": tip[0] > cx,
                                 "south": tip[1] > cy, "west": tip[0] < cx}[direction])
            first = frame_cells(compass["frames"][0])
            self.assertTrue(any(y > cy and color == "metal_3" for (x, y), (_, color) in first.items()))
            self.assertNotEqual(compass["frames"][0], compass["frames"][10])
            double = GEOMETRY.make_compass(width, height, 160)
            self.assertEqual(compass["frames"][0], double["frames"][0])
            self.assertEqual(compass["frames"][20], double["frames"][40])

    def test_invalid_dimensions(self):
        for dimensions in ((17, 9), (18, 8)):
            with self.assertRaises(ValueError):
                GEOMETRY.make_compass(*dimensions)
        with self.assertRaises(ValueError):
            GEOMETRY.make_compass(44, 20, 0)
