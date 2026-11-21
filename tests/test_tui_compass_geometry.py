import importlib.util
from pathlib import Path
import unittest


GEOMETRY_PATH = Path(__file__).resolve().parents[1] / "docs/design/terminal-ui/compass_geometry.py"
SPEC = importlib.util.spec_from_file_location("compass_geometry", GEOMETRY_PATH)
GEOMETRY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GEOMETRY)


def frame_cells(frame):
    return {(run["x"] + offset, run["y"]): (character, run["color"])
            for run in frame for offset, character in enumerate(run["text"])}


class CompassGeometryTests(unittest.TestCase):
    def test_rose_has_eight_tips_and_a_longer_north_spike(self):
        for width, height, horizontal, vertical in ((36, 17, 10, 5), (24, 12, 7, 3)):
            compass = GEOMETRY.make_compass(width, height)
            center_x, center_y = compass["center"]
            cells = frame_cells(compass["frames"][0])
            self.assertEqual(cells[center_x, center_y - vertical][0], "^")
            self.assertEqual(cells[center_x, center_y + round(vertical * .8)][0], "v")
            self.assertEqual(cells[center_x + round(horizontal * .8), center_y][0], ">")
            self.assertEqual(cells[center_x - round(horizontal * .8), center_y][0], "<")
            for sign_x in (-1, 1):
                for sign_y in (-1, 1):
                    point = (center_x + sign_x * round(horizontal * .48 / 2 ** .5),
                             center_y + sign_y * round(vertical * .48 / 2 ** .5))
                    self.assertIn(point, cells)
                    self.assertIn(cells[point][0], "/\\")
            self.assertNotIn((center_x, center_y + vertical), cells)

    def test_case_ticks_cardinals_and_axle_are_fixed_for_160_angles(self):
        for width, height in ((36, 17), (24, 12)):
            compass = GEOMETRY.make_compass(width, height, 160)
            center = width // 2, height // 2
            first = frame_cells(compass["frames"][0])
            fixed = {point: value for point, value in first.items()
                     if value[1] in {"metal_6", "metal_7", "muted", "north"}}
            self.assertGreater(len(fixed), 30)
            self.assertEqual(compass["center"], list(center))
            self.assertEqual(compass["static"], [])
            for frame in compass["frames"]:
                cells = frame_cells(frame)
                self.assertEqual(cells[center][0], "+")
                for point, value in fixed.items():
                    self.assertEqual(cells[point], value)
                for label in "NESW":
                    self.assertEqual(sum(character == label for character, _ in cells.values()), 1)
                self.assertTrue(all(0 <= point[0] < width and 0 <= point[1] < height
                                    and 32 <= ord(value[0]) <= 126
                                    for point, value in cells.items()))

    def test_primary_spike_turns_clockwise_through_all_four_directions(self):
        for width, height, horizontal, vertical in ((36, 17, 10, 5), (24, 12, 7, 3)):
            compass = GEOMETRY.make_compass(width, height)
            center_x, center_y = compass["center"]
            directions = ((0, (center_x, center_y - vertical), "^"),
                          (20, (center_x + horizontal, center_y), ">"),
                          (40, (center_x, center_y + vertical), "v"),
                          (60, (center_x - horizontal, center_y), "<"))
            for frame, point, character in directions:
                cells = frame_cells(compass["frames"][frame])
                self.assertEqual(cells[point][0], character)
                self.assertNotIn(cells[point][1], {"metal_6", "metal_7"})

    def test_all_eight_ticks_and_the_thin_rim_remain_visible(self):
        for width, height, ticks in (
                (36, 17, ((18, 1), (18, 15), (4, 8), (32, 8),
                          (7, 4), (29, 4), (7, 12), (29, 12))),
                (24, 12, ((12, 1), (12, 10), (3, 6), (21, 6),
                          (5, 3), (19, 3), (5, 8), (19, 8)))):
            compass = GEOMETRY.make_compass(width, height, 160)
            initial = frame_cells(compass["frames"][0])
            case = {point: value for point, value in initial.items()
                    if value[1] in {"metal_6", "metal_7"}}
            for frame in compass["frames"]:
                cells = frame_cells(frame)
                self.assertTrue(all(cells[point] == initial[point] for point in ticks))
                self.assertEqual({point: value for point, value in cells.items()
                                  if value[1] in {"metal_6", "metal_7"}}, case)
                self.assertEqual(sum(character == "+" for character, _ in cells.values()), 1)

    def test_flat_facets_keep_a_fixed_upper_left_light(self):
        left = GEOMETRY._shade((0, -1), (-.22, 0))
        right = GEOMETRY._shade((0, -1), (.22, 0))
        rotated_left = GEOMETRY._shade((0, 1), (.22, 0))
        self.assertGreater(int(left.removeprefix("metal_")), int(right.removeprefix("metal_")))
        self.assertNotEqual(left, rotated_left)
        for width, height in ((36, 17), (24, 12)):
            cells = frame_cells(GEOMETRY.make_compass(width, height)["frames"][0])
            self.assertTrue(any(character == "=" for character, _ in cells.values()))
            self.assertTrue(any(character == ":" for character, _ in cells.values()))


if __name__ == "__main__":
    unittest.main()
