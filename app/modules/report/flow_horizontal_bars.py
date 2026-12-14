"""Source horizontal plots and magnitude tracks shared by PDF and SVG."""

from collections.abc import Callable
from decimal import Decimal
from math import ceil, isfinite

from reportlab.graphics.shapes import Drawing, Line, Rect, String
from reportlab.lib.colors import HexColor
from reportlab.pdfbase.pdfmetrics import stringWidth

from app.core.exceptions import require
from app.modules.report.flow_axis import axis_tick_label, axis_tick_labels, checked_axis
from app.modules.report.numeric_display import format_numeric_value

_DEFAULT_LABEL_GAP_PT = 8
_DEFAULT_VALUE_GAP_PT = 8
_MINIMUM_PLOT_WIDTH_PT = 32
_DEFAULT_ROW_HEIGHT_PT = 18
_DEFAULT_TRACK_TOP_INSET_PT = 8
_DEFAULT_TRACK_BOTTOM_INSET_PT = 5
_DEFAULT_BAR_TOP_INSET_PT = 20
_DEFAULT_BAR_BOTTOM_INSET_PT = 27


def _font(style: dict) -> tuple[str, float]:
    return (
        "NotoSansKRBold" if style.get("bold") else "NotoSansKR",
        style.get("font_size_pt", 8),
    )


def _lines(text: str, width: float, style: dict) -> list[str]:
    lines, current = [], ""
    name, size = _font(style)
    for character in text:
        if character == "\n":
            lines.append(current)
            current = ""
            continue
        if current and stringWidth(current + character, name, size) > width:
            lines.append(current)
            current = ""
        current += character
    return [*lines, current] if current else lines or [""]


def _plot_columns(
    points: list[dict],
    values: list[str],
    width: float,
    label_style: dict,
    value_style: dict,
    margins: dict | None,
    *,
    value_label_position: str,
    has_negative_values: bool,
    secondary_values: list[str] | None = None,
    secondary_value_style: dict | None = None,
) -> tuple[float, float, list[list[str]], float, str, float | None, float | None]:
    label_font, label_size = _font(label_style)
    value_font, value_size = _font(value_style)
    widest_label = max(
        stringWidth(str(point["x"] or ""), label_font, label_size) for point in points
    )
    widest_value = max(
        (stringWidth(value, value_font, value_size) for value in values), default=0
    )
    left = (
        float(margins["left"])
        if margins is not None
        else min(width * 0.28, max(44, widest_label + 10))
    )
    if value_label_position == "bar_end" and has_negative_values:
        left = max(left, widest_value + _DEFAULT_VALUE_GAP_PT)
    require(left > _DEFAULT_LABEL_GAP_PT, "INVALID_CONTENT", 422)
    labels = [
        _lines(str(point["x"] or ""), left - _DEFAULT_LABEL_GAP_PT, label_style)
        for point in points
    ]

    if margins is None:
        right = width - widest_value - 2 * _DEFAULT_VALUE_GAP_PT
        if value_style.get("text_align") == "right":
            value_x, value_anchor = width - _DEFAULT_VALUE_GAP_PT, "end"
        else:
            value_x = right + _DEFAULT_VALUE_GAP_PT
            value_anchor = "start"
    else:
        right_margin = max(
            float(margins["right"]), widest_value + _DEFAULT_VALUE_GAP_PT
        )
        right = width - right_margin
        if value_style.get("text_align") == "right":
            value_x, value_anchor = width, "end"
        else:
            value_x, value_anchor = right + _DEFAULT_VALUE_GAP_PT, "start"

    secondary_x = None
    secondary_left = None
    if secondary_values is not None:
        secondary_font, secondary_size = _font(
            value_style if secondary_value_style is None else secondary_value_style
        )
        secondary_width = max(
            stringWidth(value, secondary_font, secondary_size)
            for value in secondary_values
        )
        secondary_x = width - _DEFAULT_VALUE_GAP_PT if margins is None else width
        secondary_left = secondary_x - secondary_width
        right = min(right, secondary_left - _DEFAULT_VALUE_GAP_PT)
        if value_label_position == "column" and value_anchor == "end":
            value_x = secondary_left - _DEFAULT_VALUE_GAP_PT

    require(
        right - left >= _MINIMUM_PLOT_WIDTH_PT,
        "INVALID_CONTENT",
        422,
        "차트의 레이블을 표시할 본문 폭이 부족합니다.",
    )
    return left, right, labels, value_x, value_anchor, secondary_x, secondary_left


def _row_heights(
    labels: list[list[str]],
    label_size: float,
    value_size: float,
    policy: dict,
) -> list[float]:
    minimum_height = float(policy.get("row_min_height_pt", _DEFAULT_ROW_HEIGHT_PT))
    label_padding = policy.get("label_style", {}).get("padding_pt", 4)
    value_padding = policy.get("value_style", {}).get("padding_pt", 4)
    require(
        all(
            type(padding) in (int, float) and isfinite(padding) and 0 <= padding <= 24
            for padding in (label_padding, value_padding)
        ),
        "INVALID_CONTENT",
        422,
    )
    return [
        max(
            minimum_height,
            len(lines) * label_size * 1.25 + 2 * label_padding,
            value_size * 1.3 + 2 * value_padding,
        )
        for lines in labels
    ]


def _bar_heights(row_heights: list[float], policy: dict) -> list[float]:
    configured_height = policy.get("bar_height_pt")
    return [
        min(
            float(configured_height)
            if configured_height is not None
            else min(13, row_height * 0.48),
            row_height,
        )
        for row_height in row_heights
    ]


def _vertical_layout(
    row_heights: list[float],
    policy: dict,
    *,
    track: bool,
    margins: dict | None,
) -> tuple[float, list[float], list[float]]:
    if margins is None:
        top_inset, bottom = (
            (_DEFAULT_TRACK_TOP_INSET_PT, _DEFAULT_TRACK_BOTTOM_INSET_PT)
            if track
            else (_DEFAULT_BAR_TOP_INSET_PT, _DEFAULT_BAR_BOTTOM_INSET_PT)
        )
        height = max(
            policy.get("height_pt", 156), sum(row_heights) + top_inset + bottom
        )
        extra = (height - top_inset - bottom - sum(row_heights)) / len(row_heights)
        row_heights = [row + extra for row in row_heights]
        first_center = height - top_inset - row_heights[0] / 2
    else:
        minimum_row_height = float(policy.get("row_min_height_pt", min(row_heights)))
        configured_bar_height = policy.get("bar_height_pt")
        bar_height = min(
            float(configured_bar_height)
            if configured_bar_height is not None
            else min(13, minimum_row_height * 0.48),
            minimum_row_height,
        )
        row_gap = max(
            0,
            (minimum_row_height - min(bar_height, minimum_row_height)) / 2,
        )
        first_cell_top = float(margins["top"]) - row_gap
        last_cell_bottom = float(margins["bottom"]) - row_gap
        height = max(
            policy.get("height_pt", 0),
            first_cell_top + sum(row_heights) + last_cell_bottom,
        )
        first_center = height - first_cell_top - row_heights[0] / 2

    centers = []
    center = first_center
    for index, row_height in enumerate(row_heights):
        centers.append(center)
        if index + 1 < len(row_heights):
            center -= (row_height + row_heights[index + 1]) / 2
    return height, centers, row_heights


def _text(
    x: float, y: float, value: str, *, anchor: str = "start", style: dict | None = None
) -> String:
    style = style or {}
    name, size = _font(style)
    return String(
        x,
        y,
        value,
        fontName=name,
        fontSize=size,
        textAnchor=anchor,
        fillColor=HexColor(style.get("foreground", "#343E4C")),
    )


def _bar_end_value_label(
    point: dict,
    value: str,
    *,
    coordinate: Callable[[float], float],
    origin: float,
    right_limit: float,
    value_font: str,
    value_size: float,
    track: bool,
    signed_track: bool,
) -> tuple[float, str, bool]:
    raw_value = float(point["ys"][0])
    number = abs(raw_value) if track and not signed_track else raw_value
    endpoint = coordinate(number)
    direction = 1 if endpoint >= origin else -1
    gap = _DEFAULT_VALUE_GAP_PT
    value_width = stringWidth(value, value_font, value_size)
    if direction > 0:
        if endpoint + gap + value_width <= right_limit:
            label_x, anchor = endpoint + gap, "start"
        else:
            label_x, anchor = endpoint - gap, "end"
    elif endpoint - gap - value_width >= 0:
        label_x, anchor = endpoint - gap, "end"
    else:
        label_x, anchor = endpoint + gap, "start"

    label_left = label_x if anchor == "start" else label_x - value_width
    label_right = label_x + value_width if anchor == "start" else label_x
    require(
        label_left >= 0 and label_right <= right_limit,
        "INVALID_CONTENT",
        422,
        "막대 값 레이블이 차트 경계를 벗어납니다.",
    )
    bar_left, bar_right = sorted((origin, endpoint))
    overlaps_bar = (
        bar_right > bar_left and label_right > bar_left and label_left < bar_right
    )
    return label_x, anchor, overlaps_bar


def draw_horizontal(block: dict, width: float, policy: dict) -> Drawing | None:
    require(
        "show_x_label" not in policy or type(policy["show_x_label"]) is bool,
        "INVALID_CONTENT",
        422,
    )
    points = block["points"]
    require(all(len(point["ys"]) == 1 for point in points), "INVALID_CONTENT", 422)
    observed = [float(point["ys"][0]) for point in points if point["ys"][0] is not None]
    if not observed:
        return None
    require(all(isfinite(value) for value in observed), "INVALID_CONTENT", 422)
    track = policy["render_mode"] == "magnitude_track"
    value_label_position = policy.get("value_label_position", "column")
    suffix = policy.get("value_suffix", "")
    signed_track = track and "zero_line" in policy
    show_positive_sign = policy.get("value_show_positive_sign", False)
    label_style, value_style = (
        policy.get("label_style", {}),
        policy.get("value_style", {}),
    )
    secondary_style = policy.get("secondary_value_style", value_style)
    secondary_font, secondary_size = _font(secondary_style)
    secondary_values = None
    if any("secondary_label" in point for point in points):
        secondary_values = []
        for point in points:
            label = point.get("secondary_label")
            require(label is None or isinstance(label, str), "INVALID_CONTENT", 422)
            secondary_values.append(label if label is not None else "미관측")
    values = []
    for point in points:
        if "label" in point:
            label = point["label"]
            require(label is None or isinstance(label, str), "INVALID_CONTENT", 422)
            values.append(label or "")
        elif point["ys"][0] is not None:
            values.append(
                format_numeric_value(
                    point["ys"][0],
                    fixed_decimals=policy.get("value_fixed_decimals"),
                    thousands_separator=True,
                    show_positive_sign=show_positive_sign,
                )
                + suffix
            )
        else:
            values.append("미관측")
    margins = policy.get("plot_margins_pt")
    (
        left,
        right,
        labels,
        value_x,
        value_anchor,
        secondary_x,
        secondary_left,
    ) = _plot_columns(
        points,
        values,
        width,
        label_style,
        value_style,
        margins,
        value_label_position=value_label_position,
        has_negative_values=not track and any(value < 0 for value in observed),
        secondary_values=secondary_values,
        secondary_value_style=secondary_style,
    )
    low, high = min(0, min(observed)), max(0, max(observed))
    axis_options = policy.get("axis_contract", {}).get("x")
    axis_values = [point["ys"][0] for point in points]
    if track and not signed_track:
        axis_values = [
            abs(Decimal(str(value))) if value is not None else None
            for value in axis_values
        ]
    axis = (
        checked_axis("bar", axis_values, options=axis_options)
        if axis_options is not None
        else None
    )
    if axis:
        low, high = float(axis.minimum), float(axis.maximum)
    elif track:
        if signed_track:
            low, high = min(0, min(observed)), max(0, max(observed))
        else:
            low, high = 0, max(abs(value) for value in observed)
            if step := policy.get("domain_step"):
                high = ceil(high / step) * step
    if low == high:
        high = low + 1
    if "zero_line" in policy:
        require(low <= 0 <= high, "INVALID_CONTENT", 422)

    def coordinate(value: float) -> float:
        return left + (right - left) * (value - low) / (high - low)

    _, label_size = _font(label_style)
    value_font, value_size = _font(value_style)
    row_heights = _row_heights(
        labels,
        label_size,
        max(value_size, secondary_size) if secondary_values is not None else value_size,
        policy,
    )
    base_layout = _vertical_layout(
        row_heights.copy(), policy, track=track, margins=margins
    )
    base_bar_heights = _bar_heights(base_layout[2], policy)
    row_heights = row_heights.copy()
    lane_rows = set()
    value_label_layouts = []
    right_limit = (
        secondary_left - _DEFAULT_VALUE_GAP_PT if secondary_left is not None else width
    )
    for index, (point, value) in enumerate(zip(points, values)):
        label_x, label_anchor = value_x, value_anchor
        label_y_offset = -value_size * 0.4
        raw_value = point["ys"][0]
        if value_label_position == "bar_end" and raw_value is not None and value:
            label_x, label_anchor, overlaps_bar = _bar_end_value_label(
                point,
                value,
                coordinate=coordinate,
                origin=coordinate(0),
                right_limit=right_limit,
                value_font=value_font,
                value_size=value_size,
                track=track,
                signed_track=signed_track,
            )
            if overlaps_bar:
                lane_rows.add(index)
                glyph_bounds = _text(0, 0, value, style=value_style).getBounds()
                label_y_offset = (
                    base_bar_heights[index] / 2
                    + _DEFAULT_VALUE_GAP_PT
                    - glyph_bounds[1]
                )
                top_extent = label_y_offset + glyph_bounds[3]
                row_heights[index] = max(row_heights[index], 2 * top_extent)
        value_label_layouts.append((label_x, label_anchor, label_y_offset))

    if lane_rows:
        height, centers, row_heights = _vertical_layout(
            row_heights, policy, track=track, margins=margins
        )
    else:
        height, centers, row_heights = base_layout
    bar_heights = base_bar_heights
    drawing = Drawing(width, height)

    if not track:
        widest_tick = (
            max(
                stringWidth(format_numeric_value(value), "NotoSansKR", 8)
                for value in (low, high)
            )
            + 10
        )
        tick_count = max(2, min(5, int((right - left) / widest_tick) + 1))
        ticks = (
            axis.ticks
            if axis
            else [
                low + (high - low) * index / (tick_count - 1)
                for index in range(tick_count)
            ]
        )
        tick_labels = (
            [axis_tick_label(tick) for tick in ticks]
            if axis
            else axis_tick_labels(ticks)
        )
        for tick, label in zip(ticks, tick_labels):
            value = float(tick)
            x = coordinate(value)
            drawing.add(
                Line(
                    x,
                    margins.get("bottom", _DEFAULT_BAR_BOTTOM_INSET_PT)
                    if margins is not None
                    else _DEFAULT_BAR_BOTTOM_INSET_PT,
                    x,
                    height
                    - (
                        margins.get("top", _DEFAULT_BAR_TOP_INSET_PT)
                        if margins is not None
                        else _DEFAULT_BAR_TOP_INSET_PT
                    ),
                    strokeColor=HexColor("#D3DAE1"),
                )
            )
            drawing.add(
                _text(
                    x,
                    (
                        margins.get("bottom", _DEFAULT_BAR_BOTTOM_INSET_PT)
                        if margins is not None
                        else _DEFAULT_BAR_BOTTOM_INSET_PT
                    )
                    - 12,
                    label,
                    anchor="middle",
                )
            )
        axis_bottom = (
            margins.get("bottom", _DEFAULT_BAR_BOTTOM_INSET_PT)
            if margins is not None
            else _DEFAULT_BAR_BOTTOM_INSET_PT
        )
        drawing.add(
            Line(
                left,
                axis_bottom,
                right,
                axis_bottom,
                strokeColor=HexColor("#718290"),
            )
        )
        if block["y_label"] and policy.get("show_x_label", True):
            drawing.add(_text((left + right) / 2, 1, block["y_label"], anchor="middle"))
    palette = policy.get("palette") or ["#276C9F"]
    point_colors = policy.get("point_colors", {})
    category_colors = policy.get("category_colors", {})
    value_labels = []
    secondary_labels = []
    for index, (point, lines, value, center) in enumerate(
        zip(points, labels, values, centers)
    ):
        for line_index, line in enumerate(lines):
            drawing.add(
                _text(
                    0,
                    center
                    + (len(lines) - 1) * label_size * 0.625
                    - line_index * label_size * 1.25
                    - label_size * 0.4,
                    line,
                    style=label_style,
                )
            )
        bar_height = bar_heights[index]
        radius = min(policy.get("track_radius_pt", 0), bar_height / 2)
        if track:
            drawing.add(
                Rect(
                    left,
                    center - bar_height / 2,
                    right - left,
                    bar_height,
                    rx=radius,
                    ry=radius,
                    fillColor=HexColor(
                        policy.get(
                            "track_color", "#FFFFFF" if signed_track else "#F2F6FA"
                        )
                    ),
                    strokeColor=None,
                )
            )
        raw = point["ys"][0]
        if raw is not None:
            number = abs(float(raw)) if track and not signed_track else float(raw)
            origin, end = coordinate(0), coordinate(number)
            bar_width = abs(end - origin)
            if bar_width > 0:
                bar_radius = min(radius, bar_width / 2)
                color = point_colors.get(point["id"])
                if color is None:
                    color = category_colors.get(str(point["x"]))
                if color is None:
                    color = palette[0]
                drawing.add(
                    Rect(
                        min(origin, end),
                        center - bar_height / 2,
                        bar_width,
                        bar_height,
                        rx=bar_radius,
                        ry=bar_radius,
                        fillColor=HexColor(color),
                        strokeColor=None,
                    )
                )
        if value:
            label_x, label_anchor, label_y_offset = value_label_layouts[index]
            value_labels.append(
                _text(
                    label_x,
                    center + label_y_offset,
                    value,
                    anchor=label_anchor,
                    style=value_style,
                )
            )
        if secondary_values is not None:
            secondary_value = secondary_values[index]
            secondary_width = stringWidth(
                secondary_value, secondary_font, secondary_size
            )
            require(
                secondary_x is not None
                and secondary_x - secondary_width >= 0
                and secondary_x <= width,
                "INVALID_CONTENT",
                422,
                "보조 값 레이블이 차트 경계를 벗어납니다.",
            )
            secondary_labels.append(
                _text(
                    secondary_x,
                    center - secondary_size * 0.4,
                    secondary_value,
                    anchor="end",
                    style=secondary_style,
                )
            )
    if zero_line := policy.get("zero_line"):
        if margins is not None and track:
            minimum_row_height = float(
                policy.get("row_min_height_pt", min(row_heights))
            )
            configured_height = policy.get("bar_height_pt")
            bar_height = min(
                float(configured_height)
                if configured_height is not None
                else min(13, minimum_row_height * 0.48),
                minimum_row_height,
            )
            row_gap = max(
                0, (minimum_row_height - min(bar_height, minimum_row_height)) / 2
            )
            axis_bottom = float(margins.get("bottom", 0)) - row_gap
            axis_top = height - float(margins.get("top", 0)) + row_gap
        else:
            axis_bottom = (
                float(margins.get("bottom", _DEFAULT_TRACK_BOTTOM_INSET_PT))
                if margins is not None
                else _DEFAULT_TRACK_BOTTOM_INSET_PT
            )
            axis_top = (
                height - float(margins.get("top", _DEFAULT_TRACK_TOP_INSET_PT))
                if margins is not None
                else height - _DEFAULT_TRACK_TOP_INSET_PT
            )
        zero = coordinate(0)
        drawing.add(
            Line(
                zero,
                axis_bottom,
                zero,
                axis_top,
                strokeColor=HexColor(zero_line["color"]),
                strokeWidth=float(zero_line["width_pt"]),
            )
        )
    for label in value_labels:
        drawing.add(label)
    for label in secondary_labels:
        drawing.add(label)
    return drawing
