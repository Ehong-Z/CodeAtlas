"""Precompute a shallow 3D compass; Asciimatics Clock/Cog math adapted under Apache-2.0.

Source revisions and modifications are recorded in app/tui/assets/THIRD_PARTY_NOTICES.txt.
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
            while (
                column < len(row)
                and row[column] is not None
                and row[column][1] == color
            ):
                text.append(row[column][0])
                column += 1
            result.append(
                {"x": start, "y": row_index, "text": "".join(text), "color": color}
            )
    return result


def _put(grid, column, row, character, color):
    column, row = round(column), round(row)
    if 0 <= row < len(grid) and 0 <= column < len(grid[row]):
        grid[row][column] = character, color


def _point(angle, radius):
    return math.sin(angle) * radius, -math.cos(angle) * radius, 0


def _project(point, center, radius, phase):
    yaw = 0
    tilt = math.radians(38)
    horizontal, vertical, depth = point
    view_x = horizontal * math.cos(yaw) + depth * math.sin(yaw)
    view_z = -horizontal * math.sin(yaw) + depth * math.cos(yaw)
    view_y = vertical * math.cos(tilt) - view_z * math.sin(tilt)
    return center[0] + radius * view_x, center[1] + radius * view_y / 2


def _contour(grid, center, radius, phase, *, depth=0, front_only=False):
    spans = {}
    for sample in range(720):
        angle = sample * math.tau / 720
        horizontal, vertical = math.cos(angle), math.sin(angle)
        column, row = map(
            round, _project((horizontal, vertical, depth), center, radius, phase)
        )
        low, high = spans.get(row, (column, column))
        spans[row] = min(low, column), max(high, column)
    rows = sorted(spans)
    points = [(spans[row][0], row) for row in rows]
    points += [(spans[row][1], row) for row in reversed(rows)]
    for (column, row), glyph in _stroke(points + points[:1]).items():
        if front_only and row <= center[1]:
            continue
        color = "metal_3" if depth else "metal_5" if row < center[1] else "metal_8"
        _put(grid, column, row, glyph, color)


def _stroke(points):
    connections = {}
    column, row = map(round, points[0])
    for start, finish in zip(points, points[1:]):
        dx, dy = finish[0] - start[0], finish[1] - start[1]
        steps = max(1, math.ceil(max(abs(dx), abs(dy))))
        for step in range(1, steps + 1):
            target = (
                round(start[0] + dx * step / steps),
                round(start[1] + dy * step / steps),
            )
            while (column, row) != target:
                next_column = (
                    column + (1 if target[0] > column else -1)
                    if column != target[0]
                    else column
                )
                next_row = row if column != target[0] else target[1]
                forward, backward = (
                    (1, 4)
                    if next_column > column
                    else (4, 1)
                    if next_column < column
                    else (2, 8)
                    if next_row > row
                    else (8, 2)
                )
                connections[column, row] = connections.get((column, row), 0) | forward
                connections[next_column, next_row] = (
                    connections.get((next_column, next_row), 0) | backward
                )
                column, row = next_column, next_row
    glyphs = {
        1: "─",
        4: "─",
        5: "─",
        2: "│",
        8: "│",
        10: "│",
        3: "╭",
        6: "╮",
        9: "╰",
        12: "╯",
        7: "┬",
        11: "├",
        13: "┴",
        14: "┤",
        15: "┼",
    }
    return {point: glyphs[mask] for point, mask in connections.items()}


def _needle(grid, center, radius, phase):
    tip = _project(_point(phase, 0.82), center, radius, phase)
    tail = _project(_point(phase + math.pi, 0.58), center, radius, phase)
    for endpoint, bright in ((tail, False), (tip, True)):
        color = "metal_11" if bright else "metal_4"
        for point, glyph in _stroke([center, endpoint]).items():
            _put(grid, *point, glyph, color)
    _put(grid, *tip, "↑╱→╲↓╱←╲"[round(phase / (math.pi / 4)) % 8], "metal_11")
    _put(grid, *center, "+", "north")


def make_compass(cols, rows, frame_count=80):
    """One seamless clockwise turn inside a fixed, shallow line case."""
    if cols < 18 or rows < 9:
        raise ValueError("The compass needs at least 18x9 cells")
    if frame_count < 1:
        raise ValueError("frame_count must be positive")
    center = cols // 2, rows // 2
    radius = min((cols - 7) / 2, (rows // 2 - 3) * 2 / math.cos(math.radians(38)))
    frames = []
    for frame in range(frame_count):
        phase = frame * math.tau / frame_count
        grid = [[None] * cols for _ in range(rows)]
        _contour(
            grid,
            (center[0], center[1] + 1),
            radius,
            phase,
            depth=-0.06,
            front_only=True,
        )
        _contour(grid, center, radius, phase)
        _needle(grid, center, radius, phase)
        for label, point in (
            ("N", (center[0], 0)),
            ("S", (center[0], rows - 1)),
            ("W", (0, center[1])),
            ("E", (cols - 1, center[1])),
        ):
            _put(grid, *point, label, "north" if label == "N" else "muted")
        frames.append(_runs(grid))
    return {
        "cols": cols,
        "rows": rows,
        "center": list(center),
        "static": [],
        "frames": frames,
    }
