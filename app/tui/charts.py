"""Small text charts. Missing observations stay missing."""
from collections import Counter
import math


def sparkline(values, width=32):
    values = values[-max(1, width):]
    finite = [v for v in values if isinstance(v, (float, int)) and math.isfinite(v)]
    if not finite:
        return "No samples"
    low, high = min(finite), max(finite)
    ramp = "._:-=+*#%@"
    return "".join(" " if v is None else ramp[round((v - low) / (high - low) * 9)] if high != low else "=" for v in values)


def line_chart(values, width=52, height=7):
    values = values[-max(1, width):]
    finite = [v for v in values if isinstance(v, (float, int)) and math.isfinite(v)]
    if not finite:
        return "No samples"
    maximum = max(finite) or 1
    grid = [[" " for _ in values] for _ in range(height)]
    for x, value in enumerate(values):
        if value is not None:
            y = height - 1 - min(height - 1, round(value / maximum * (height - 1)))
            grid[y][x] = "*"
    return f"{maximum:.1f}\n" + "\n".join("|" + "".join(row) for row in grid) + "\n+" + "-" * len(values)


def donut(used, maximum):
    if not isinstance(used, (int, float)) or not isinstance(maximum, (int, float)) or maximum <= 0:
        return "No budget records"
    ratio = min(1., max(0., used / maximum))
    rows = []
    for y in range(-3, 4):
        row = []
        for x in range(-7, 8):
            radius = math.hypot(x / 2, y)
            angle = (math.atan2(x / 2, -y) % (2 * math.pi)) / (2 * math.pi)
            row.append("#" if angle < ratio else "." if 2 < radius <= 3.5 else " ") if 2 < radius <= 3.5 else row.append(" ")
        rows.append("".join(row))
    rows[3] = rows[3][:5] + f"{ratio:4.0%}" + rows[3][9:]
    return "\n".join(rows) + f"\nBudget used {used:g} / {maximum:g}"


def histogram(values, width=32):
    if not values:
        return "No samples"
    buckets = [("<100ms", 0, 100), ("100ms–1s", 100, 1000), ("1–5s", 1000, 5000), ("5–30s", 5000, 30000), (">=30s", 30000, float("inf"))]
    counts = [sum(low <= value < high for value in values) for _, low, high in buckets]
    peak = max(counts) or 1
    return "\n".join(f"{label:>9} {'#' * round(count / peak * width)} {count}" for (label, _, _), count in zip(buckets, counts))


def heatmap(events, *, days=56, now=None):
    from datetime import date, datetime, timedelta
    now = (now or datetime.now().astimezone()).date()
    counts: Counter[date] = Counter()
    for event in events:
        try:
            counts[datetime.fromisoformat(event["timestamp"]).astimezone().date()] += 1
        except (ValueError, KeyError, TypeError):
            continue
    ramp = ".:+*#"
    rows = []
    for weekday in range(7):
        row = []
        for week in range(days // 7):
            day = now - timedelta(days=days - 1 - (week * 7 + weekday))
            count = counts.get(day)
            row.append("?" if count is None else ramp[min(4, count)])
        rows.append(" ".join(row))
    return "Local task activity (local timezone)\n" + "\n".join(rows) + "\n? Unknown; recorded tasks only; no activity does not imply zero"
