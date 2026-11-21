"""Bounded, precomputed ASCII compass frames; no image or graphics dependency.

``compass_frame(36, 17, elapsed)`` selects the wide asset; 24x12 is the narrow
asset. Larger areas are centered, smaller areas are center-cropped. Every line
has exactly ``width`` printable ASCII cells and there are exactly ``height``
lines. The fixed axle is a ``+``; cardinal labels never rotate. ``animate=False``
always returns frame zero, whose needle points north. Animation is an 80-frame,
eight-second loop at 10 fps; elapsed time is measured by the caller's clock.
"""
from __future__ import annotations

from functools import lru_cache
from importlib.resources import files
import json
import math

FPS = 10
FRAME_COUNT = 80
LOOP_SECONDS = 8.0


@lru_cache(maxsize=1)
def _assets() -> dict:
    return json.loads(files(__package__).joinpath("assets/compass.json").read_text(encoding="ascii"))


def compass_frame(width: int, height: int, elapsed: float = 0.0, animate: bool = True) -> str:
    """Return the north/static or current animation frame fitted to an area."""
    if width < 0 or height < 0:
        raise ValueError("compass dimensions must be non-negative")
    if width == 0 or height == 0:
        return ""
    key = "wide" if width >= 36 and height >= 17 else "narrow"
    source = _assets()[key]
    phase = 0 if not animate or not math.isfinite(elapsed) else int(max(0.0, elapsed) * FPS) % FRAME_COUNT
    lines = source["frames"][phase]
    source_width, source_height = source["width"], source["height"]
    # Keep the axle at the area's integer center even after cropping or padding.
    offset_x, offset_y = width // 2 - source_width // 2, height // 2 - source_height // 2
    fitted = []
    for row in range(height):
        source_y = row - offset_y
        if not 0 <= source_y < source_height:
            fitted.append(" " * width)
            continue
        text = " " * max(0, offset_x) + lines[source_y][max(0, -offset_x):]
        fitted.append(text[:width].ljust(width))
    return "\n".join(fitted)


def _compass_frame_fragments(width: int, height: int, elapsed: float = 0.0,
        animate: bool = True) -> list[list[tuple[str, str]]]:
    """Return styled lines with the same character positions as the plain frame."""
    plain = compass_frame(width, height, elapsed, animate)
    if not plain:
        return []
    assets = _assets()
    source = assets["wide" if width >= 36 and height >= 17 else "narrow"]
    styled_frames = source.get("styled_frames")
    if not styled_frames:
        return [[("", line)] for line in plain.split("\n")]
    phase = 0 if not animate or not math.isfinite(elapsed) else int(max(0.0, elapsed) * FPS) % FRAME_COUNT
    offset_x, offset_y = width // 2 - source["width"] // 2, height // 2 - source["height"] // 2
    colors = assets.get("colors", {})
    styles = [[""] * width for _ in range(height)]
    for run in styled_frames[phase]:
        row = run["y"] + offset_y
        if not 0 <= row < height:
            continue
        color = run["color"]
        style = colors.get(color, color if color.startswith("#") else "")
        start = max(0, run["x"] + offset_x)
        stop = min(width, run["x"] + offset_x + len(run["text"]))
        for column in range(start, stop):
            styles[row][column] = style
    fitted = []
    for line, line_styles in zip(plain.split("\n"), styles):
        fragments: list[tuple[str, str]] = []
        for char, style in zip(line, line_styles):
            if fragments and fragments[-1][0] == style:
                fragments[-1] = (style, fragments[-1][1] + char)
            else:
                fragments.append((style, char))
        fitted.append(fragments)
    return fitted
