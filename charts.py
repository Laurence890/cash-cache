"""Spending chart geometry (SRS 11.3.3, 12.1.4, 12.4.1).

Builds an SVG line chart per request and puts it straight into the page, so no
image file is shared between users (it used to be static/spending.png, which
any visitor could fetch and two users could overwrite). The template draws the
SVG; each month is a focusable node the browser can inspect (hover/keyboard),
and static/chart.js adds the crosshair and tooltip.
"""
import math

WIDTH, HEIGHT = 720, 300
PAD_LEFT, PAD_RIGHT, PAD_TOP, PAD_BOTTOM = 64, 24, 20, 40


def nice_ceiling(value):
    """A round axis maximum at or above value (1, 2, 2.5, 5 x 10^n)."""
    if value <= 0:
        return 100
    magnitude = 10 ** math.floor(math.log10(value))
    for step in (1, 2, 2.5, 5, 10):
        if value <= step * magnitude:
            return step * magnitude
    return 10 * magnitude


def money(value):
    return f"${value:,.2f}"


def tick_label(value, top):
    if value == 0:
        return "$0"
    if top >= 10_000:
        return f"${value / 1000:,.0f}K" if value % 1000 == 0 else f"${value / 1000:,.1f}K"
    return f"${value:,.0f}"


def spending_chart(labels, values):
    """Everything the template needs to draw the chart, or None with no data."""
    if not labels:
        return None
    top = nice_ceiling(max(values) * 1.05 if max(values) > 0 else 0)
    plot_w = WIDTH - PAD_LEFT - PAD_RIGHT
    plot_h = HEIGHT - PAD_TOP - PAD_BOTTOM
    baseline = PAD_TOP + plot_h
    step = plot_w / (len(labels) - 1) if len(labels) > 1 else 0

    points = []
    for i, (label, value) in enumerate(zip(labels, values)):
        x = PAD_LEFT + (i * step if len(labels) > 1 else plot_w / 2)
        y = baseline - (value / top) * plot_h
        change = None
        if i > 0 and values[i - 1] > 0:
            change = round((value - values[i - 1]) / values[i - 1] * 100)
        points.append({"x": round(x, 1), "y": round(y, 1), "label": label,
                       "value": value, "display": money(value), "change": change})

    ticks = []
    for i in range(5):
        v = top * i / 4
        ticks.append({"y": round(baseline - (v / top) * plot_h, 1), "label": tick_label(v, top)})

    line = " ".join(f"{'M' if i == 0 else 'L'}{p['x']},{p['y']}" for i, p in enumerate(points))
    area = f"{line} L{points[-1]['x']},{baseline} L{points[0]['x']},{baseline} Z"
    return {
        "width": WIDTH, "height": HEIGHT, "left": PAD_LEFT, "right": WIDTH - PAD_RIGHT,
        "top": PAD_TOP, "baseline": baseline, "points": points, "ticks": ticks,
        "line": line, "area": area, "last": points[-1],
        "hit_width": max(step, 24) if len(points) > 1 else plot_w,
    }
