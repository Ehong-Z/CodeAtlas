"""A fixed silver compass case around a rotating eight-point wind rose.

The two terminal sizes have their own rim and rose proportions. Sixteen flat
facets catch a fixed upper-left light as the rose turns beneath a shallow tilt.
"""
from __future__ import annotations

import math


def _runs(grid):
    result = []
    for row_index, row in enumerate(grid):
        column = 0
        while column < len(row):
            if row[column] is None:
                column += 1
                continue
            start, color = column, row[column][1]
            text = []
            while column < len(row) and row[column] is not None and row[column][1] == color:
                text.append(row[column][0])
                column += 1
            result.append({"x": start, "y": row_index, "text": "".join(text), "color": color})
    return result


def _put(grid, column, row, character, color):
    column, row = round(column), round(row)
    if 0 <= row < len(grid) and 0 <= column < len(grid[row]):
        grid[row][column] = (character, color)


def _rim(grid, center_x, top, widths):
    middle = (len(widths) - 1) / 2
    for index, width in enumerate(widths):
        row = top + index
        left, right = center_x - width, center_x + width
        color = "metal_7" if index < middle else "metal_6"
        if index in (0, len(widths) - 1):
            for column in range(left + 1, right):
                _put(grid, column, row, "-" if index == 0 else "_", color)
            _put(grid, left, row, "." if index == 0 else "'", color)
            _put(grid, right, row, "." if index == 0 else "'", color)
            continue
        neighbor = widths[index - 1] if index < middle else widths[index + 1]
        span = width - neighbor
        if span <= 1:
            _put(grid, left, row, "/" if span and index < middle else "\\" if span else "|", color)
            _put(grid, right, row, "\\" if span and index < middle else "/" if span else "|", color)
            continue
        for offset in range(span):
            character = "-"
            if offset == 0:
                character = "." if index < middle else "'"
            if offset == span - 1:
                character = "'" if index < middle else "."
            _put(grid, left + offset, row, character, color)
            _put(grid, right - offset, row, character, color)


def _case(cols, rows):
    center_x, center_y = cols // 2, rows // 2
    grid = [[None] * cols for _ in range(rows)]
    if (cols, rows) == (36, 17):
        widths = [7, 11, 13, 14, 15, 15, 15, 15, 15, 15, 15, 14, 13, 11, 7]
        top, rose_x, rose_y = 1, 10, 5
        ticks = [(18, 1, "|"), (18, 15, "|"), (4, 8, "-"), (32, 8, "-"),
                 (7, 4, "\\"), (29, 4, "/"), (7, 12, "/"), (29, 12, "\\")]
    elif (cols, rows) == (24, 12):
        widths = [4, 7, 9, 10, 10, 10, 10, 9, 7, 4]
        top, rose_x, rose_y = 1, 7, 3
        ticks = [(12, 1, "|"), (12, 10, "|"), (3, 6, "-"), (21, 6, "-"),
                 (5, 3, "\\"), (19, 3, "/"), (5, 8, "/"), (19, 8, "\\")]
    else:
        top = 1
        radius_x, radius_y = (cols - 6) / 2, (rows - 3) / 2
        widths = [round(radius_x * math.sqrt(max(0, 1 - ((index - radius_y) / (radius_y + .5)) ** 2)))
                  for index in range(rows - 2)]
        rose_x, rose_y = max(3, radius_x - 5), max(1, radius_y - 3)
        ticks = [(center_x, 2, "|"), (center_x, rows - 3, "|"),
                 (3, center_y, "-"), (cols - 3, center_y, "-"),
                 (5, 3, "\\"), (cols - 5, 3, "/"),
                 (5, rows - 4, "/"), (cols - 5, rows - 4, "\\")]
    _rim(grid, center_x, top, widths)
    for column, row, character in ticks:
        _put(grid, column, row, character, "metal_7")
    for label, column, row in (("N", center_x, 0), ("S", center_x, rows - 1),
                                ("W", 0, center_y), ("E", cols - 1, center_y)):
        _put(grid, column, row, label, "north" if label == "N" else "muted")
    return grid, rose_x, rose_y


def _point(angle, radius):
    return math.sin(angle) * radius, -math.cos(angle) * radius


def _project(point, center_x, center_y, radius_x, radius_y):
    return center_x + point[0] * radius_x, center_y + point[1] * radius_y * math.cos(math.radians(12))


def _shade(tip, valley):
    height = .16
    normal_x = height * (valley[1] - tip[1])
    normal_y = height * (tip[0] - valley[0])
    normal_z = tip[0] * valley[1] - tip[1] * valley[0]
    if normal_z < 0:
        normal_x, normal_y, normal_z = -normal_x, -normal_y, -normal_z
    tilt = math.radians(12)
    tilted_y = normal_y * math.cos(tilt) - normal_z * math.sin(tilt)
    tilted_z = normal_y * math.sin(tilt) + normal_z * math.cos(tilt)
    magnitude = math.sqrt(normal_x ** 2 + tilted_y ** 2 + tilted_z ** 2)
    illumination = max(0, (-.52 * normal_x - .63 * tilted_y + .58 * tilted_z) / magnitude)
    shades = ["metal_3", "metal_4", "metal_5", "metal_8", "metal_9", "metal_10"]
    return shades[min(len(shades) - 1, round((.18 + illumination * .82) * (len(shades) - 1)))]


def _fill_facet(grid, origin, tip, valley, color):
    denominator = ((tip[1] - valley[1]) * (origin[0] - valley[0])
                   + (valley[0] - tip[0]) * (origin[1] - valley[1]))
    if abs(denominator) < 1e-9:
        return
    for row in range(max(0, math.floor(min(origin[1], tip[1], valley[1]))),
                     min(len(grid), math.ceil(max(origin[1], tip[1], valley[1])) + 1)):
        for column in range(max(0, math.floor(min(origin[0], tip[0], valley[0]))),
                            min(len(grid[row]), math.ceil(max(origin[0], tip[0], valley[0])) + 1)):
            first = ((tip[1] - valley[1]) * (column - valley[0])
                     + (valley[0] - tip[0]) * (row - valley[1])) / denominator
            second = ((valley[1] - origin[1]) * (column - valley[0])
                      + (origin[0] - valley[0]) * (row - valley[1])) / denominator
            if first >= 0 and second >= 0 and first + second <= 1:
                _put(grid, column, row, "=" if color in {"metal_9", "metal_10"} else ":", color)


def _line(grid, start, finish, color, preserve_facets=False):
    delta_x, delta_y = finish[0] - start[0], finish[1] - start[1]
    character = "-" if abs(delta_y) < .45 else "|" if abs(delta_x) < .65 else "\\" if delta_x * delta_y > 0 else "/"
    steps = max(1, math.ceil(max(abs(delta_x), abs(delta_y))))
    for step in range(steps + 1):
        fraction = step / steps
        column, row = round(start[0] + delta_x * fraction), round(start[1] + delta_y * fraction)
        if preserve_facets and grid[row][column] is not None and grid[row][column][0] in "=:":
            continue
        _put(grid, column, row, character, color)


def _rose(grid, center_x, center_y, radius_x, radius_y, angle):
    origin = center_x, center_y
    facets, tips = [], []
    for spike in (0, 2, 4, 6, 1, 3, 5, 7):
        direction = angle + spike * math.pi / 4
        radius = 1 if spike == 0 else .8 if spike % 2 == 0 else .48
        tip = _point(direction, radius)
        projected_tip = _project(tip, center_x, center_y, radius_x, radius_y)
        tips.append((spike, direction, projected_tip))
        for side in (-1, 1):
            valley = _point(direction + side * math.pi / 2, .22 if spike % 2 == 0 else .105)
            projected_valley = _project(valley, center_x, center_y, radius_x, radius_y)
            color = _shade(tip, valley)
            facets.append((projected_tip, projected_valley, color))
            _fill_facet(grid, origin, projected_tip, projected_valley, color)
    for tip, valley, color in facets:
        _line(grid, valley, tip, color, preserve_facets=True)
    for spike, direction, tip in tips:
        horizontal, vertical = math.sin(direction), -math.cos(direction)
        character = ("^" if vertical < 0 else "v") if abs(vertical) > .92 else (
            ">" if horizontal > 0 else "<") if abs(horizontal) > .92 else "\\" if horizontal * vertical > 0 else "/"
        _put(grid, tip[0], tip[1], character, "metal_10" if spike == 0 else "metal_8")
    _put(grid, center_x, center_y, "+", "north")


def make_compass(cols, rows, frame_count=80):
    """Return complete ASCII frames for one clockwise loop, north at frame zero."""
    if cols < 18 or rows < 9:
        raise ValueError("The compass needs at least 18x9 cells")
    if frame_count < 1:
        raise ValueError("frame_count must be positive")
    center_x, center_y = cols // 2, rows // 2
    fixed, radius_x, radius_y = _case(cols, rows)
    frames = []
    for frame in range(frame_count):
        grid = [row[:] for row in fixed]
        _rose(grid, center_x, center_y, radius_x, radius_y, frame * math.tau / frame_count)
        frames.append(_runs(grid))
    return {"cols": cols, "rows": rows, "center": [center_x, center_y], "static": [], "frames": frames}


if __name__ == "__main__":
    for cols, rows in ((36, 17), (24, 12)):
        compass = make_compass(cols, rows)
        for frame in (0, 10, 20):
            print(f"\n{cols}x{rows} / {frame * 4.5:g} degrees")
            grid = [[" "] * cols for _ in range(rows)]
            for item in compass["frames"][frame]:
                grid[item["y"]][item["x"]:item["x"] + len(item["text"])] = item["text"]
            print("\n".join("".join(row) for row in grid))
