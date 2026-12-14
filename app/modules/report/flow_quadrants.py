"""Render a numeric scatter plot split at the two observed medians."""

from math import isfinite
from statistics import median

from reportlab.graphics.shapes import Circle, Drawing, Line, Rect, String
from reportlab.lib import colors
from reportlab.pdfbase.pdfmetrics import stringWidth

from app.core.exceptions import require
from app.modules.report.flow_axis import axis_tick_label, checked_axis
from app.modules.report.numeric_display import format_numeric_value

GRID = colors.HexColor("#CFDDE2")
RULE = colors.HexColor("#E48338")
INK = colors.HexColor("#425F71")
FONT = "NotoSansKR"


def _axis(
    values: list[float], start: float, end: float
) -> tuple[float, float, list[float], list[float]]:
    low, high = min(values), max(values)
    margin = (high - low) * 0.18 or max(abs(low) * 0.1, 1)
    low -= margin
    high += margin
    ticks = [low + (high - low) * i / 4 for i in range(5)]
    positions = [
        start + (value - low) * (end - start) / (high - low) for value in values
    ]
    return low, high, ticks, positions


def _place_numbers(drawing: Drawing, points: list[tuple[float, float, str]]) -> None:
    occupied = [(x - 4, y - 4, x + 4, y + 4) for x, y, _ in points]
    for x, y, label in points:
        width = stringWidth(label, FONT, 8)
        for shift in (0, 11, -11, 22, -22, 33, -33):
            left = x + 6
            baseline = y + shift - 3
            box = (left - 1, baseline - 2, left + width + 1, baseline + 8)
            if not (25 < box[1] and box[3] < drawing.height - 15):
                continue
            if any(
                box[0] < right and box[2] > start and box[1] < top and box[3] > bottom
                for start, bottom, right, top in occupied
            ):
                continue
            if shift:
                drawing.add(
                    Line(x, y, left, baseline + 3, strokeColor=INK, strokeWidth=0.4)
                )
            occupied.append(box)
            break
        drawing.add(
            String(left, baseline, label, fontName=FONT, fontSize=8, fillColor=INK)
        )


def draw_quadrants(block: dict, width: float, policy: dict) -> Drawing | None:
    points = [
        point
        for point in block["points"]
        if point["x"] is not None and point["ys"][0] is not None
    ]
    if not points:
        return None
    try:
        xs = [float(point["x"]) for point in points]
        ys = [float(point["ys"][0]) for point in points]
    except TypeError, ValueError:
        require(False, "INVALID_CONTENT", 422)
    require(all(isfinite(v) for v in xs + ys), "INVALID_CONTENT", 422)
    height = max(156, policy.get("height_pt", 240))
    left, right, bottom, top = 38, width - 16, 32, height - 18
    axis_contract = policy.get("axis_contract", {})
    x_axis_options = axis_contract.get("x")
    y_axis_options = axis_contract.get("y")
    x_axis = (
        checked_axis("scatter", xs, options=x_axis_options)
        if x_axis_options is not None
        else None
    )
    y_axis = (
        checked_axis("scatter", ys, options=y_axis_options)
        if y_axis_options is not None
        else None
    )
    if x_axis is None:
        x_min, x_max, x_ticks, x_positions = _axis(xs, left, right)
    else:
        x_min, x_max = float(x_axis.minimum), float(x_axis.maximum)
        x_ticks = list(x_axis.ticks)
        x_positions = [
            left + (value - x_min) * (right - left) / (x_max - x_min) for value in xs
        ]
    if y_axis is None:
        y_min, y_max, y_ticks, y_positions = _axis(ys, bottom, top)
    else:
        y_min, y_max = float(y_axis.minimum), float(y_axis.maximum)
        y_ticks = list(y_axis.ticks)
        y_positions = [
            bottom + (value - y_min) * (top - bottom) / (y_max - y_min) for value in ys
        ]
    median_x, median_y = median(xs), median(ys)
    mid_x = left + (median_x - x_min) * (right - left) / (x_max - x_min)
    mid_y = bottom + (median_y - y_min) * (top - bottom) / (y_max - y_min)
    drawing = Drawing(width, height)
    drawing.add(
        Rect(
            left,
            bottom,
            mid_x - left,
            mid_y - bottom,
            strokeColor=None,
            fillColor=colors.HexColor("#EEF3F5"),
        )
    )
    drawing.add(
        Rect(
            mid_x,
            mid_y,
            right - mid_x,
            top - mid_y,
            strokeColor=None,
            fillColor=colors.HexColor("#E5F2EF"),
        )
    )
    for x_tick in x_ticks:
        x = left + (float(x_tick) - x_min) * (right - left) / (x_max - x_min)
        drawing.add(Line(x, bottom, x, top, strokeWidth=0.5, strokeColor=GRID))
        drawing.add(
            String(
                x,
                bottom - 11,
                axis_tick_label(x_tick) if x_axis else format_numeric_value(x_tick),
                fontName=FONT,
                fontSize=7,
                fillColor=INK,
                textAnchor="middle",
            )
        )
    for y_tick in y_ticks:
        y = bottom + (float(y_tick) - y_min) * (top - bottom) / (y_max - y_min)
        drawing.add(Line(left, y, right, y, strokeWidth=0.5, strokeColor=GRID))
        drawing.add(
            String(
                left - 4,
                y - 2,
                axis_tick_label(y_tick) if y_axis else format_numeric_value(y_tick),
                fontName=FONT,
                fontSize=7,
                fillColor=INK,
                textAnchor="end",
            )
        )
    drawing.add(
        Line(mid_x, bottom, mid_x, top, strokeColor=RULE, strokeDashArray=[3, 3])
    )
    drawing.add(
        Line(left, mid_y, right, mid_y, strokeColor=RULE, strokeDashArray=[3, 3])
    )
    for index, label in enumerate(policy["quadrant_labels"]):
        drawing.add(
            String(
                right - 6 if index % 2 else left + 6,
                top - 12 if index < 2 else bottom + 6,
                label,
                fontName="NotoSansKRBold",
                fontSize=9,
                fillColor=INK,
                textAnchor="end" if index % 2 else "start",
            )
        )
    drawing.add(
        String(
            (left + right) / 2,
            4,
            block["x_label"],
            fontName=FONT,
            fontSize=8,
            fillColor=INK,
            textAnchor="middle",
        )
    )
    drawing.add(
        String(
            left, top + 6, block["y_label"], fontName=FONT, fontSize=8, fillColor=INK
        )
    )
    palette = policy.get("palette", ["#007F83"])
    quadrant_palette = palette if len(palette) == 4 else [palette[0]] * 4
    numbered = []
    for x, y, point, raw_x, raw_y in zip(
        x_positions, y_positions, points, xs, ys, strict=True
    ):
        quadrant_index = (
            (0 if raw_x < median_x else 1)
            if raw_y >= median_y
            else (2 if raw_x < median_x else 3)
        )
        drawing.add(
            Circle(
                x,
                y,
                3,
                fillColor=colors.HexColor(quadrant_palette[quadrant_index]),
                strokeColor=None,
            )
        )
        if point.get("series"):
            numbered.append((x, y, point["series"]))
    _place_numbers(drawing, numbered)
    return drawing
