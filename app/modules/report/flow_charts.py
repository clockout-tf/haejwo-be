"""Print verified BoundDocument charts as vector graphics."""

from copy import deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from math import ceil, fsum, hypot, isfinite, sqrt
from threading import RLock
from typing import Callable

from reportlab.graphics.shapes import Circle, Drawing, Group, Line, Rect, String, Wedge
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase.pdfmetrics import getAscentDescent, stringWidth
from reportlab.platypus import LongTable, TableStyle

from app.core.exceptions import AppError, require
from app.modules.report.flow_axis import axis_tick_label, axis_tick_labels, checked_axis
from app.modules.report.flow_horizontal_bars import draw_horizontal
from app.modules.report.flow_quadrants import draw_quadrants
from app.modules.report.numeric_display import format_numeric_value
from app.modules.report.renderer import PdfRenderer

PALETTE = ("#276C9F", "#568557", "#C28338", "#866EAA", "#538799")
AXIS = colors.HexColor("#D3DAE1")
TEXT = colors.HexColor("#343E4C")
SERIES_NAMES = {"reach": "도달률", "peer_median": "유형 중앙값", "entries": "방문 횟수"}
CHART_CAPTION_INSET_PT = 7.5
CHART_CAPTION_TOP_PT = 6
CHART_CAPTION_BOTTOM_PT = 4
PLOT_EDGE_GAP_PT = 2
PLOT_TEXT_INK_MARGIN_PT = 0.34
AXIS_TITLE_TICK_GAP_PT = 1
MINIMUM_PLOT_WIDTH_PT = 32
COMPOSITION_SEGMENT_LABEL_HORIZONTAL_PADDING_PT = 3
COMPOSITION_SEGMENT_LABEL_VERTICAL_PADDING_PT = 2
_GLYPH_METRICS_LOCK = RLock()


class _ValueLabelPlacementError(AppError):
    """Internal placement failure with enough detail for safe layout recovery."""

    def __init__(self, message: str, *, can_extend_height: bool) -> None:
        super().__init__("INVALID_CONTENT", 422, message)
        self.can_extend_height = can_extend_height


def _chart_number_label(value: object, policy: dict | None = None) -> str:
    policy = policy or {}
    return format_numeric_value(
        value,
        fixed_decimals=policy.get("value_fixed_decimals"),
        thousands_separator=policy.get("value_thousands_separator", False),
        show_positive_sign=policy.get(
            "value_show_positive_sign", str(value).startswith("+")
        ),
    )


def _font(style: dict, default_size: float = 7) -> tuple[str, float]:
    name = "NotoSansKRBold" if style.get("bold") else "NotoSansKR"
    return name, style.get("font_size_pt", default_size)


def _text(
    x: float,
    y: float,
    value: str,
    *,
    anchor: str = "start",
    size: float = 8,
    style: dict | None = None,
) -> String:
    style = style or {}
    font, font_size = _font(style, size)
    return String(
        x,
        y,
        value,
        textAnchor=anchor,
        fontName=font,
        fontSize=font_size,
        fillColor=colors.HexColor(style["foreground"])
        if "foreground" in style
        else TEXT,
    )


def _plot_bounds(
    width: float,
    height: float,
    margins: dict,
    *,
    min_left_margin_pt: float = 0,
    min_right_margin_pt: float = 0,
) -> tuple[float, ...]:
    left = max(float(margins["left"]), min_left_margin_pt)
    right = width - max(float(margins["right"]), min_right_margin_pt)
    bottom = float(margins["bottom"])
    top = height - float(margins["top"])
    require(
        all(isfinite(value) for value in (left, right, bottom, top))
        and left < right
        and bottom < top,
        "INVALID_CONTENT",
        422,
    )
    return left, right, bottom, top


def _color(index: int, palette: list[str] | None = None):
    selected = palette or list(PALETTE)
    return colors.HexColor(selected[index % len(selected)])


def _legend(
    drawing: Drawing,
    labels: list[str],
    y: float,
    palette: list[str] | None = None,
    *,
    style: dict | None = None,
    right_edge: float | None = None,
    swatch: dict | None = None,
) -> None:
    if style is None and right_edge is None and swatch is None:
        x = 46
        for index, label in enumerate(labels):
            drawing.add(
                Rect(x, y, 8, 8, fillColor=_color(index, palette), strokeColor=None)
            )
            drawing.add(_text(x + 11, y, SERIES_NAMES.get(label, label)))
            x += 75
        return
    style, swatch = style or {}, swatch or {}
    font, size = _font(style, 8)
    marker_width, marker_height = swatch.get("width_pt", 8), swatch.get("height_pt", 8)
    gap, entry_gap = swatch.get("gap_pt", 3), swatch.get("entry_gap_pt", 8)
    display = [SERIES_NAMES.get(label, label) for label in labels]
    widths = [marker_width + gap + stringWidth(label, font, size) for label in display]
    total = sum(widths) + entry_gap * max(0, len(widths) - 1)
    x = 46 if right_edge is None else right_edge - total
    require(x >= 0 and x + total <= drawing.width, "INVALID_CONTENT", 422)
    for index, label in enumerate(display):
        drawing.add(
            Rect(
                x,
                y,
                marker_width,
                marker_height,
                fillColor=_color(index, palette),
                strokeColor=None,
            )
        )
        drawing.add(_text(x + marker_width + gap, y, label, style=style))
        x += widths[index] + entry_gap


def _line_legend(
    drawing: Drawing,
    labels: list[str],
    y: float,
    policy: dict,
    *,
    right_edge: float | None = None,
    minimum_left: float = 46,
    plot_top: float | None = None,
) -> None:
    label_style = policy.get("line_legend_style", {})
    label_font, label_size = _font(label_style, 8)
    styles = policy.get("line_styles", [])
    marker_legend = policy.get("point_marker_legend")
    entries = [*labels, *([marker_legend["label"]] if marker_legend else [])]
    if right_edge is None:
        x = minimum_left
    else:
        display_labels = [SERIES_NAMES.get(label, label) for label in entries]
        label_widths = [
            stringWidth(label, label_font, label_size) for label in display_labels
        ]
        total_width = sum(29 + width for width in label_widths) - 8
        ascent, descent = getAscentDescent(label_font, label_size)
        require(
            right_edge <= drawing.width - PLOT_EDGE_GAP_PT
            and right_edge - total_width >= minimum_left
            and plot_top is not None
            and y + descent >= plot_top + 2
            and y + ascent <= drawing.height - 2,
            "INVALID_CONTENT",
            422,
            "선 범례가 차트 영역과 겹치지 않도록 폭 또는 위쪽 여백을 조정해 주세요.",
        )
        x = right_edge - total_width
    for index, label in enumerate(entries):
        line_style = styles[index] if index < len(styles) else "solid"
        if marker_legend and index == len(labels):
            drawing.add(
                Circle(
                    x + 8,
                    y + 3,
                    marker_legend["radius_pt"],
                    fillColor=colors.HexColor(marker_legend["color"]),
                    strokeColor=None,
                )
            )
        else:
            drawing.add(
                Line(
                    x,
                    y + 3,
                    x + 16,
                    y + 3,
                    strokeColor=_color(index, policy.get("palette")),
                    strokeWidth=1.5,
                    strokeDashArray={"solid": None, "dashed": [4, 3], "dotted": [1, 2]}[
                        line_style
                    ],
                )
            )
        text = SERIES_NAMES.get(label, label)
        legend_text = _text(x + 21, y, text, style=label_style)
        if right_edge is not None and "foreground" not in label_style:
            legend_text.fillColor = (
                colors.HexColor(marker_legend["color"])
                if marker_legend and index == len(labels)
                else _color(index, policy.get("palette"))
            )
        drawing.add(legend_text)
        label_width = stringWidth(text, label_font, label_size)
        if right_edge is None:
            x += 29 + stringWidth(text, label_font, label_size if label_style else 7)
        else:
            x += 29 + label_width


def _scatter_line_style(line: dict) -> dict:
    defaults = {
        "linear_fit": {
            "foreground": "#91ACBF",
            "border_style": "dashed",
            "border_width_pt": 1.2,
        },
        "identity": {
            "foreground": "#E48338",
            "border_style": "dotted",
            "border_width_pt": 0.8,
        },
    }
    return {**defaults[line["kind"]], **line.get("style", {})}


def _clip_scatter_segment(
    start: tuple[float, float],
    end: tuple[float, float],
    x_bounds: tuple[float, float],
    y_bounds: tuple[float, float],
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    x_min, x_max = x_bounds
    y_min, y_max = y_bounds
    delta_x, delta_y = end[0] - start[0], end[1] - start[1]
    low, high = 0.0, 1.0
    for direction, distance in (
        (-delta_x, start[0] - x_min),
        (delta_x, x_max - start[0]),
        (-delta_y, start[1] - y_min),
        (delta_y, y_max - start[1]),
    ):
        if direction == 0:
            if distance < 0:
                return None
            continue
        ratio = distance / direction
        if direction < 0:
            low = max(low, ratio)
        else:
            high = min(high, ratio)
        if low > high:
            return None
    return (
        (start[0] + low * delta_x, start[1] + low * delta_y),
        (start[0] + high * delta_x, start[1] + high * delta_y),
    )


def _scatter_overlay_segments(
    points: list[dict],
    scatter_lines: list[dict],
    x_bounds: tuple[float, float],
    y_bounds: tuple[float, float],
) -> list[tuple[tuple[float, float], tuple[float, float], dict]]:
    observations = []
    for point in points:
        if not point.get("ys") or point["ys"][0] is None:
            continue
        x_value, y_value = _axis_value(point.get("x")), _axis_value(point["ys"][0])
        if x_value is not None and y_value is not None:
            x_number, y_number = float(x_value), float(y_value)
            if isfinite(x_number) and isfinite(y_number):
                observations.append((x_number, y_number))

    segments = []
    for overlay in scatter_lines:
        kind = overlay["kind"]
        if kind == "identity":
            start_value = max(x_bounds[0], y_bounds[0])
            end_value = min(x_bounds[1], y_bounds[1])
            if start_value >= end_value:
                continue
            start, end = (start_value, start_value), (end_value, end_value)
        elif kind == "linear_fit":
            unique_x = {x_value for x_value, _ in observations}
            if len(unique_x) < 2:
                continue
            mean_x = fsum(x_value for x_value, _ in observations) / len(observations)
            mean_y = fsum(y_value for _, y_value in observations) / len(observations)
            denominator = fsum((x_value - mean_x) ** 2 for x_value, _ in observations)
            if denominator == 0:
                continue
            slope = (
                fsum(
                    (x_value - mean_x) * (y_value - mean_y)
                    for x_value, y_value in observations
                )
                / denominator
            )
            intercept = mean_y - slope * mean_x
            start = (x_bounds[0], slope * x_bounds[0] + intercept)
            end = (x_bounds[1], slope * x_bounds[1] + intercept)
        else:
            continue
        clipped = _clip_scatter_segment(start, end, x_bounds, y_bounds)
        if clipped is not None:
            segments.append((*clipped, _scatter_line_style(overlay)))
    return segments


def _scatter_legend(
    drawing: Drawing,
    category_colors: dict,
    category_labels: dict,
    scatter_lines: list[dict],
    baseline: float,
) -> None:
    entries = [
        ("category", category_labels.get(key, key), color, {})
        for key, color in category_colors.items()
    ]
    entries.extend(
        ("line", overlay["label"], None, _scatter_line_style(overlay))
        for overlay in scatter_lines
        if overlay.get("label")
    )
    if not entries:
        return
    font_name, font_size = "NotoSansKR", 7
    entry_widths = [
        25 + stringWidth(label, font_name, font_size) + 12 for _, label, _, _ in entries
    ]
    total_width = sum(entry_widths) - 12
    start_x = (drawing.width - total_width) / 2
    require(
        start_x >= PLOT_EDGE_GAP_PT
        and start_x + total_width <= drawing.width - PLOT_EDGE_GAP_PT,
        "INVALID_CONTENT",
        422,
        "산점도 범례가 차트 폭 안에 표시되도록 폭을 조정해 주세요.",
    )
    x = start_x
    for (entry_kind, label, color, style), entry_width in zip(
        entries, entry_widths, strict=True
    ):
        if entry_kind == "category":
            drawing.add(
                Rect(
                    x,
                    baseline + 1,
                    8,
                    8,
                    fillColor=colors.HexColor(color),
                    strokeColor=None,
                )
            )
        else:
            drawing.add(
                Line(
                    x,
                    baseline + 5,
                    x + 16,
                    baseline + 5,
                    strokeColor=colors.HexColor(style["foreground"]),
                    strokeWidth=style["border_width_pt"],
                    strokeDashArray={
                        "solid": None,
                        "dashed": [4, 3],
                        "dotted": [1, 2],
                    }[style["border_style"]],
                )
            )
        drawing.add(_text(x + 21, baseline, label, size=font_size))
        x += entry_width


def _line_segment_style(policy: dict, series_index: int, endpoint: dict) -> str:
    partial_style = policy.get("partial_observation_style")
    if partial_style is not None and endpoint.get("observation_state") == "partial":
        return partial_style["border_style"]
    styles = policy.get("line_styles", ())
    return styles[series_index] if series_index < len(styles) else "solid"


def _reference_legend_positions(
    references: list[dict], labels: list[str], right: float
) -> dict[str, float]:
    """Use free legend space so close thresholds never obscure data points."""
    positions = {}
    cursor = right
    for reference in reversed(references):
        label = reference.get("label")
        if not label:
            continue
        style = reference.get("style", {})
        font = "NotoSansKRBold" if style.get("bold") else "NotoSansKR"
        positions[label] = cursor
        cursor -= stringWidth(label, font, style.get("font_size_pt", 7)) + 24
    if cursor < 46 + 75 * len(labels) or len(positions) != sum(
        bool(ref.get("label")) for ref in references
    ):
        return {}
    return positions


def _y_label(
    chart: Drawing,
    block: dict,
    policy: dict,
    left: float,
    height: float,
    center_y: float | None = None,
) -> String | None:
    label = block["y_label"]
    position = policy.get("y_label_position")
    if not label or position is None:
        return None
    style = policy.get("axis_title_style", {})
    if position == "top-left":
        chart.add(_text(2, height - 10, label, size=7, style=style))
    elif position == "below":
        title = _text(left, 2, label, size=7, style=style)
        chart.add(title)
        return title
    elif position == "left-vertical":
        font_name, font_size = _font(style, 7)
        offset = policy.get("y_label_offset_pt", 12)
        require(
            stringWidth(label, font_name, font_size) + font_size <= height
            and offset >= font_size / 2
            and offset + font_size / 2 <= left,
            "INVALID_CONTENT",
            422,
        )
        title = Group()
        title.add(_text(0, 0, label, anchor="middle", size=7, style=style))
        title.transform = (
            0,
            1,
            -1,
            0,
            offset,
            center_y if center_y is not None else height / 2,
        )
        chart.add(title)
    return None


def _separate_overlapping_x_ticks(
    chart: Drawing,
    tick_nodes: list[String],
    caption_nodes: list[String],
) -> Drawing:
    """Stagger colliding tick labels and grow only the space they need."""
    if len(tick_nodes) < 2:
        return chart

    boxes = {
        id(node): _glyph_text_box(
            node.x,
            node.y,
            node.text,
            node.fontName,
            node.fontSize,
            padding=PLOT_TEXT_INK_MARGIN_PT,
            anchor=node.textAnchor,
        )
        for node in tick_nodes
    }
    row_right_edges: list[float] = []
    row_by_node_id: dict[int, int] = {}
    for node in sorted(tick_nodes, key=lambda item: boxes[id(item)][0]):
        box = boxes[id(node)]
        row_index = next(
            (
                candidate
                for candidate, right_edge in enumerate(row_right_edges)
                if box[0] >= right_edge
            ),
            len(row_right_edges),
        )
        if row_index == len(row_right_edges):
            row_right_edges.append(box[2])
        else:
            row_right_edges[row_index] = box[2]
        row_by_node_id[id(node)] = row_index

    if max(row_by_node_id.values(), default=0) == 0:
        return chart

    row_gap = max(8, max(float(node.fontSize) for node in tick_nodes) + 2)
    caption_top = max(
        (
            _glyph_text_box(
                node.x,
                node.y,
                node.text,
                node.fontName,
                node.fontSize,
                anchor=node.textAnchor,
            )[3]
            for node in caption_nodes
        ),
        default=0,
    )
    shift = 0.0
    for node in tick_nodes:
        row_index = row_by_node_id[id(node)]
        row_baseline = node.y - row_gap * row_index
        origin_box = _glyph_text_box(
            node.x,
            0,
            node.text,
            node.fontName,
            node.fontSize,
            padding=PLOT_TEXT_INK_MARGIN_PT,
            anchor=node.textAnchor,
        )
        ink_bottom = origin_box[1]
        shift = max(
            shift,
            caption_top + 2 - (row_baseline + ink_bottom),
            1 - (row_baseline + ink_bottom),
        )
    shift = max(0, shift)

    detached_ids = {id(node) for node in tick_nodes}
    detached_ids.update(id(node) for node in caption_nodes)
    translated = Group()
    for item in chart.contents:
        if id(item) not in detached_ids:
            translated.add(item)
    translated.translate(0, shift)

    expanded = Drawing(chart.width, chart.height + shift)
    expanded.add(translated)
    for node in tick_nodes:
        node.y += shift - row_gap * row_by_node_id[id(node)]
        expanded.add(node)
    for node in caption_nodes:
        expanded.add(node)
    return expanded


def _pie(points: list[dict], width: float, height: float = 155) -> Drawing | None:
    values = [
        (str(point["x"]), Decimal(str(point["ys"][0])))
        for point in points
        if point["ys"][0] is not None
    ]
    require(all(value >= 0 for _, value in values), "INVALID_CONTENT", 422)
    total = sum(value for _, value in values)
    if not total:
        return None
    drawing = Drawing(width, height)
    radius = min(57, height * 0.36, width * 0.2)
    center_y = height * 0.49
    angle = 90.0
    for index, (label, value) in enumerate(values):
        color = _color(index)
        fraction = value / total
        end = angle + 360 * float(fraction)
        if value:
            drawing.add(
                Wedge(
                    width * 0.31,
                    center_y,
                    radius,
                    angle,
                    end,
                    fillColor=color,
                    strokeColor=colors.white,
                )
            )
        y = height - 35 - index * min(19, height / max(4, len(values) + 1))
        drawing.add(Rect(width * 0.59, y, 8, 8, fillColor=color, strokeColor=None))
        percentage = format_numeric_value(fraction * 100)
        drawing.add(_text(width * 0.62, y, f"{label}  {percentage}%"))
        angle = end
    return drawing


def _composition_legend_row_height(
    row: list[tuple],
    two_line: bool,
    name_step: float,
    detail_step: float,
    *,
    aligned: bool = False,
    minimum: float = 0,
) -> float:
    return max(
        minimum,
        max(
            max(len(lines) * name_step, len(details) * detail_step)
            if aligned
            else len(lines) * name_step + len(details) * detail_step
            for _, lines, details, _ in row
        )
        + 2,
    )


def _composition_segment_label_text(
    point: dict, value: Decimal | None, total: Decimal, policy: dict
) -> tuple[str, str]:
    category = str(point.get("x") if point.get("x") is not None else "")
    require(bool(category.strip()), "INVALID_CONTENT", 422)
    if value is None:
        return category, "미관측"

    count = format_numeric_value(
        value,
        thousands_separator=True,
        fixed_decimals=policy.get("count_fixed_decimals"),
    )
    first_line = f"{category} {count}{policy.get('value_suffix', '건')}"
    if not total:
        return first_line, "비율 미관측"

    share = format_numeric_value(
        value * 100 / total,
        fixed_decimals=policy.get("value_fixed_decimals"),
    )
    return first_line, f"{share}%"


def _composition_segment_label_layout(
    first_line: str,
    second_line: str,
    first_font: str,
    first_size: float,
    second_font: str,
    second_size: float,
) -> tuple[float, float, tuple[float, float, float, float]]:
    first_origin = _glyph_text_box(
        0, 0, first_line, first_font, first_size, anchor="middle"
    )
    second_origin = _glyph_text_box(
        0, 0, second_line, second_font, second_size, anchor="middle"
    )
    line_gap = max(first_size, second_size)
    first_height = first_origin[3] - first_origin[1]
    second_height = second_origin[3] - second_origin[1]
    pair_top = line_gap / 2 + first_height / 2
    pair_bottom = -line_gap / 2 - second_height / 2
    pair_center = (pair_top + pair_bottom) / 2
    first_center = line_gap / 2 - pair_center
    second_center = -line_gap / 2 - pair_center
    first_baseline = first_center - (first_origin[1] + first_origin[3]) / 2
    second_baseline = second_center - (second_origin[1] + second_origin[3]) / 2
    first_box = _glyph_text_box(
        0, first_baseline, first_line, first_font, first_size, anchor="middle"
    )
    second_box = _glyph_text_box(
        0, second_baseline, second_line, second_font, second_size, anchor="middle"
    )
    bounds = (
        min(first_box[0], second_box[0]),
        min(first_box[1], second_box[1]),
        max(first_box[2], second_box[2]),
        max(first_box[3], second_box[3]),
    )
    return first_baseline, second_baseline, bounds


def _composition_bar(
    points: list[dict], width: float, height: float, policy: dict
) -> Drawing | None:
    palette = policy.get("palette")
    point_colors = policy.get("point_colors", {})
    category_colors = policy.get("category_colors", {})
    show_legend = policy.get("show_legend", False)
    legend_columns = policy.get("legend_columns", 4)
    value_suffix = policy.get("value_suffix", "건")
    show_value_labels = policy.get("show_value_labels", False)
    category_count_share_labels = (
        policy.get("segment_label_mode") == "category_count_share"
    )
    require(
        policy.get("segment_label_mode") in {None, "count", "category_count_share"},
        "INVALID_CONTENT",
        422,
    )
    require(
        not category_count_share_labels or show_value_labels,
        "INVALID_CONTENT",
        422,
    )
    value_fixed_decimals = policy.get("value_fixed_decimals")
    legend_value_order = policy.get("legend_value_order")
    legend_detail = policy.get("legend_detail")
    legend_inset = policy.get("legend_inset_pt", 0)
    aligned = legend_detail == "aligned_columns"
    two_line = legend_detail == "two_line" or category_count_share_labels
    label_style = policy.get("label_style", {})
    value_style = policy.get("value_style", {})
    value_font, value_size = _font(value_style)
    name_font, name_size = _font(label_style, 8.5 if two_line or aligned else 7)
    detail_font, detail_size = (
        (value_font, value_size)
        if category_count_share_labels or aligned
        else (
            "NotoSansKRBold" if two_line else "NotoSansKR",
            10 if two_line else 7,
        )
    )
    detail_step = (
        max(12, detail_size + 2)
        if category_count_share_labels or aligned
        else 12
        if two_line
        else 8
    )
    name_step = max(10 if two_line else 8, name_size + 1)
    centered = not aligned and label_style.get("text_align") == "center"
    marker_space = 13.5 if centered else 8
    bar_width = (
        width * value_style["column_width_pct"] / 100
        if "column_width_pct" in value_style
        else width - 16
    )
    bar_height = min(value_style.get("min_row_height_pt", 12), height - 4)
    legend_width = width - 2 * legend_inset
    require(legend_width >= 32, "INVALID_CONTENT", 422)

    def fits_segment(text: str, segment: float) -> bool:
        return (
            value_size <= bar_height
            and stringWidth(text, value_font, value_size) + 6 <= segment
        )

    values = [
        (point, Decimal(str(point["ys"][0])) if point["ys"][0] is not None else None)
        for point in points
    ]
    observed = [value for _, value in values if value is not None]
    require(all(value >= 0 for value in observed), "INVALID_CONTENT", 422)
    total = sum(observed)
    if not values:
        return None
    if not total and not show_legend:
        if not category_count_share_labels:
            return None

    segment_labels = {}
    fallback_segment_indexes = set()
    if category_count_share_labels:
        for index, (point, value) in enumerate(values):
            first_line, second_line = _composition_segment_label_text(
                point, value, total, policy
            )
            segment_width = (
                bar_width * float(value / total) if value is not None and total else 0
            )
            if value is None or not value or not total:
                fallback_segment_indexes.add(index)
                continue
            first_baseline, second_baseline, bounds = _composition_segment_label_layout(
                first_line,
                second_line,
                name_font,
                name_size,
                value_font,
                value_size,
            )
            if (
                bounds[2]
                - bounds[0]
                + 2 * COMPOSITION_SEGMENT_LABEL_HORIZONTAL_PADDING_PT
                <= segment_width
                and bounds[3]
                - bounds[1]
                + 2 * COMPOSITION_SEGMENT_LABEL_VERTICAL_PADDING_PT
                <= bar_height
            ):
                segment_labels[index] = (
                    first_line,
                    second_line,
                    first_baseline,
                    second_baseline,
                    -(bounds[0] + bounds[2]) / 2,
                )
            else:
                fallback_segment_indexes.add(index)

    columns = min(legend_columns, max(1, len(values)))
    legend_items = []
    if show_legend and not category_count_share_labels:
        item_width = legend_width / columns - marker_space - 4
        for index, (point, value) in enumerate(values):
            label = str(point["x"] or "")
            detail = ""
            if legend_detail == "category_only":
                if value is None:
                    detail = "미관측"
            elif value is None:
                if legend_detail:
                    detail = "미관측"
                else:
                    label = f"{label} 미관측".strip()
            else:
                count = format_numeric_value(
                    value,
                    thousands_separator=True,
                    fixed_decimals=policy.get("count_fixed_decimals"),
                )
                if total:
                    share = format_numeric_value(
                        value * 100 / total, fixed_decimals=value_fixed_decimals
                    )
                    if legend_detail in {"two_line", "aligned_columns"}:
                        detail = (
                            (
                                f"{share}% | {count}{value_suffix}"
                                if aligned
                                else f"{share}% ({count}{value_suffix})"
                            )
                            if legend_value_order == "percent_first"
                            else (
                                f"{count}{value_suffix} | {share}%"
                                if aligned
                                else f"{count}{value_suffix} · {share}%"
                            )
                        )
                    elif legend_detail == "overflow":
                        inside = f"{count}{value_suffix}"
                        segment_width = bar_width * float(value / total)
                        if not show_value_labels or not fits_segment(
                            inside, segment_width
                        ):
                            detail = inside
                    elif legend_value_order == "percent_first":
                        label = f"{label} {share}% ({count}{value_suffix})".strip()
                    else:
                        label = f"{label} {count}{value_suffix} · {share}%".strip()
                else:
                    if legend_detail:
                        detail = f"{count}{value_suffix} · 비율 미관측"
                    else:
                        label = f"{label} {count}{value_suffix}".strip()
            name_width = (
                item_width - stringWidth(detail, detail_font, detail_size) - 8
                if aligned
                else item_width
            )
            require(not aligned or name_width >= 16, "INVALID_CONTENT", 422)
            lines = _caption_lines(label, name_width, name_font, name_size)
            details = (
                [detail]
                if aligned
                else _caption_lines(detail, item_width, detail_font, detail_size)
                if detail
                else []
            )
            color = point_colors.get(
                point["id"], (category_colors or {}).get(str(point["x"]))
            )
            legend_items.append((index, lines, details, color))
    elif category_count_share_labels:
        columns = min(legend_columns, max(1, len(fallback_segment_indexes)))
        item_width = legend_width / columns - marker_space - 4
        for index, (point, value) in enumerate(values):
            if index not in fallback_segment_indexes:
                continue
            category = str(point.get("x") if point.get("x") is not None else "")
            first_line, second_line = _composition_segment_label_text(
                point, value, total, policy
            )
            detail = (
                "미관측"
                if value is None
                else f"{first_line.removeprefix(category).strip()} · {second_line}"
            )
            lines = _caption_lines(category, item_width, name_font, name_size)
            details = _caption_lines(detail, item_width, detail_font, detail_size)
            color = point_colors.get(
                point["id"], (category_colors or {}).get(str(point["x"]))
            )
            legend_items.append((index, lines, details, color))
    render_legend = (
        show_legend if not category_count_share_labels else bool(legend_items)
    )
    legend_rows = [
        legend_items[index : index + columns]
        for index in range(0, len(legend_items), columns)
    ]
    legend_height = (
        4
        + sum(
            _composition_legend_row_height(
                row,
                two_line,
                name_step,
                detail_step,
                aligned=aligned,
                minimum=label_style.get("min_row_height_pt", 0) if aligned else 0,
            )
            for row in legend_rows
        )
        if render_legend
        else 0
    )
    plot_height = 0 if observed and total == 0 else height
    drawing = Drawing(width, plot_height + legend_height)
    left = (width - bar_width) / 2
    y = legend_height + (height - bar_height) / 2
    x = left
    value_labels = []
    if total:
        for index, (point, value) in enumerate(values):
            if value is None:
                continue
            segment_width = bar_width * float(value / total)
            point_color = point_colors.get(
                point["id"], (category_colors or {}).get(str(point["x"]))
            )
            color = (
                colors.HexColor(point_color) if point_color else _color(index, palette)
            )
            if segment_width:
                drawing.add(
                    Rect(
                        x,
                        y,
                        segment_width,
                        bar_height,
                        fillColor=color,
                        strokeColor=None,
                    )
                )
                count = format_numeric_value(
                    value,
                    thousands_separator=True,
                    fixed_decimals=policy.get("count_fixed_decimals"),
                )
                text = f"{count}{value_suffix}"
                if show_value_labels and category_count_share_labels:
                    if label_spec := segment_labels.get(index):
                        (
                            first_line,
                            second_line,
                            first_baseline,
                            second_baseline,
                            horizontal_offset,
                        ) = label_spec
                        luminance = (
                            color.red * 0.299 + color.green * 0.587 + color.blue * 0.114
                        )
                        contrast = (
                            colors.white
                            if luminance
                            < (0.6 if "foreground" in value_style else 0.55)
                            else colors.HexColor(value_style["foreground"])
                            if "foreground" in value_style
                            else TEXT
                        )
                        center_x = x + segment_width / 2 + horizontal_offset
                        center_y = y + bar_height / 2
                        value_labels.extend(
                            [
                                String(
                                    center_x,
                                    center_y + first_baseline,
                                    first_line,
                                    textAnchor="middle",
                                    fontName=name_font,
                                    fontSize=name_size,
                                    fillColor=contrast,
                                ),
                                String(
                                    center_x,
                                    center_y + second_baseline,
                                    second_line,
                                    textAnchor="middle",
                                    fontName=value_font,
                                    fontSize=value_size,
                                    fillColor=contrast,
                                ),
                            ]
                        )
                elif show_value_labels and fits_segment(text, segment_width):
                    contrast = (
                        colors.white
                        if (
                            color.red * 0.299 + color.green * 0.587 + color.blue * 0.114
                        )
                        < (0.6 if "foreground" in value_style else 0.55)
                        else colors.HexColor(value_style["foreground"])
                        if "foreground" in value_style
                        else TEXT
                    )
                    value_labels.append(
                        String(
                            x + segment_width / 2,
                            y + bar_height / 2 - value_size * 0.35
                            if value_style
                            else y + (bar_height - 7) / 2 + 1,
                            text,
                            textAnchor="middle",
                            fontName=value_font,
                            fontSize=value_size,
                            fillColor=contrast,
                        )
                    )
            x += segment_width
    if render_legend:
        row_top = legend_height - 4
        for row in legend_rows:
            row_height = _composition_legend_row_height(
                row,
                two_line,
                name_step,
                detail_step,
                aligned=aligned,
                minimum=label_style.get("min_row_height_pt", 0) if aligned else 0,
            )
            slots = [legend_width / columns] * len(row)
            if centered:
                slots = [
                    min(
                        legend_width / columns,
                        marker_space
                        + 10
                        + max(
                            [stringWidth(line, name_font, name_size) for line in lines]
                            + [
                                stringWidth(line, detail_font, detail_size)
                                for line in details
                            ]
                            + [0]
                        ),
                    )
                    for _, lines, details, _ in row
                ]
            for column, (index, lines, details, point_color) in enumerate(row):
                color = (
                    colors.HexColor(point_color)
                    if point_color
                    else _color(index, palette)
                )
                slot_left = (
                    legend_inset + (legend_width - sum(slots)) / 2 + sum(slots[:column])
                    if centered
                    else legend_inset + column * legend_width / columns
                )
                baseline = row_top - max(name_size, 9 if two_line else 8)
                drawing.add(
                    Rect(
                        slot_left,
                        baseline + 1,
                        7.8 if centered else 5,
                        5.8 if centered else 5,
                        fillColor=color,
                        strokeColor=None,
                    )
                )
                for line_index, line in enumerate(lines):
                    drawing.add(
                        String(
                            slot_left + marker_space,
                            baseline - line_index * name_step,
                            line,
                            fontName=name_font,
                            fontSize=name_size,
                            fillColor=colors.HexColor(label_style["foreground"])
                            if "foreground" in label_style
                            else colors.HexColor("#516674")
                            if two_line
                            else TEXT,
                        )
                    )
                detail_y = baseline if aligned else baseline - len(lines) * name_step
                for line_index, line in enumerate(details):
                    drawing.add(
                        String(
                            slot_left + legend_width / columns - 4
                            if aligned
                            else slot_left + marker_space,
                            detail_y - line_index * detail_step,
                            line,
                            textAnchor="end" if aligned else "start",
                            fontName=value_font
                            if aligned
                            else "NotoSansKRBold"
                            if two_line
                            else "NotoSansKR",
                            fontSize=value_size if aligned else 10 if two_line else 7,
                            fillColor=colors.HexColor(
                                value_style.get("foreground", "#172D3D")
                            )
                            if aligned or two_line
                            else TEXT,
                        )
                    )
            row_top -= row_height
    for label in value_labels:
        drawing.add(label)
    return drawing


def _point_label(value: object, *, date_slash: bool = False) -> str:
    text = str(value) if value is not None else ""
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text[5:].replace("-", "/") if date_slash else text[5:]
    return text


def _calendar_dates(points: list[dict]) -> list[date]:
    dates = []
    for point in points:
        value = point.get("x")
        try:
            parsed = date.fromisoformat(value) if isinstance(value, str) else None
        except ValueError:
            parsed = None
        require(
            parsed is not None and parsed.isoformat() == value,
            "INVALID_CONTENT",
            422,
            "날짜 눈금에는 YYYY-MM-DD 형식의 유효한 날짜가 필요합니다.",
        )
        dates.append(parsed)
    return dates


def _calendar_month_dates(points: list[dict]) -> list[date]:
    dates = []
    for point in points:
        value = point.get("x")
        parsed = None
        if isinstance(value, str):
            try:
                if len(value) == 7 and value[4] == "-":
                    parsed = date.fromisoformat(f"{value}-01")
                    valid = f"{parsed.year:04d}-{parsed.month:02d}" == value
                else:
                    parsed = date.fromisoformat(value)
                    valid = len(value) == 10 and parsed.isoformat() == value
            except ValueError:
                valid = False
        else:
            valid = False
        require(
            parsed is not None and valid,
            "INVALID_CONTENT",
            422,
            "월 눈금에는 YYYY-MM 또는 유효한 YYYY-MM-DD 형식이 필요합니다.",
        )
        dates.append(parsed)
    return dates


def _interpolate_color(start, end, ratio: float):
    ratio = max(0.0, min(1.0, ratio))
    if ratio == 0:
        return start
    if ratio == 1:
        return end
    return colors.Color(
        start.red + (end.red - start.red) * ratio,
        start.green + (end.green - start.green) * ratio,
        start.blue + (end.blue - start.blue) * ratio,
    )


def _heatmap_color(
    value: float,
    scale: dict,
    palette: list[str] | None,
) -> colors.Color:
    low, high = float(scale["min"]), float(scale["max"])
    raw_palette = scale.get("rgb_palette")
    if raw_palette is None:
        raw_palette = palette if palette and len(palette) in {2, 3} else None
    raw_palette = raw_palette or ["#79A5D4", "#F2F5F6", "#E09570"]
    stops = [
        colors.Color(*stop)
        if isinstance(stop, (list, tuple))
        else colors.HexColor(stop)
        for stop in raw_palette
    ]
    require(len(stops) in {2, 3}, "INVALID_CONTENT", 422)
    if len(stops) == 2:
        return _interpolate_color(stops[0], stops[1], (value - low) / (high - low))

    middle = (low + high) / 2
    if value >= middle:
        positive_span = high - middle
        ratio = (value - middle) / positive_span if positive_span else 0
        return _interpolate_color(stops[1], stops[0], ratio)
    negative_span = middle - low
    ratio = (middle - value) / negative_span if negative_span else 0
    return _interpolate_color(stops[1], stops[2], ratio)


def _heatmap(
    points: list[dict],
    width: float,
    target_height: float | None = None,
    palette: list[str] | None = None,
    policy: dict | None = None,
) -> Drawing | None:
    policy = policy or {}
    from reportlab.pdfbase.pdfmetrics import stringWidth

    if not points:
        return None
    columns = list(dict.fromkeys(point["x"] for point in points))
    rows = list(dict.fromkeys(point["series"] for point in points))
    cells = {(point["series"], point["x"]): point["ys"][0] for point in points}
    label_style = policy.get("label_style", {})
    value_style = policy.get("value_style", {})
    label_font, label_size = _font(label_style, 8)
    _, value_size = _font(value_style, 8)
    observed = [abs(float(value)) for value in cells.values() if value is not None]
    scale_policy = policy.get("heatmap_scale")
    signed_palette = palette is not None and len(palette) >= 3
    scale = 1 if signed_palette else max(observed, default=0) or 1
    plot_margins = policy.get("plot_margins_pt")
    if plot_margins is None:
        left = max(
            12,
            max(stringWidth(str(row), label_font, label_size) for row in rows) + 8,
        )
        cell_width = min(50, (width - left - 4) / len(columns))
    else:
        left = float(plot_margins["left"])
        plot_width = width - left - float(plot_margins["right"])
        require(plot_width > 0, "INVALID_CONTENT", 422)
        cell_width = plot_width / len(columns)

    explicit_cell_height = policy.get("cell_height_pt")
    if explicit_cell_height is None:
        cell_height = (
            min(22, max(12, (target_height - 25) / len(rows)))
            if target_height is not None
            else 22
        )
        height = cell_height * len(rows) + 25
        row_gap = 0
    else:
        cell_height = float(explicit_cell_height)
        minimum_height = cell_height * len(rows) + 25
        height = target_height if target_height is not None else minimum_height
        require(height >= minimum_height, "INVALID_CONTENT", 422)
        row_gap = (height - minimum_height) / (len(rows) - 1) if len(rows) > 1 else 0
    drawing = Drawing(width, height)
    value_labels = []
    for index, col in enumerate(columns):
        drawing.add(
            _text(
                left + (index + 0.5) * cell_width,
                height - 14,
                str(col),
                anchor="middle",
                style=label_style,
            )
        )
    for index, row in enumerate(rows):
        y = height - 23 - (index + 1) * cell_height - index * row_gap
        drawing.add(
            _text(
                left - 5,
                y + (cell_height - label_size) / 2 + 2,
                str(row),
                anchor="end",
                style=label_style,
            )
        )
        for col_index, column in enumerate(columns):
            x = left + cell_width * col_index
            value = cells.get((row, column))
            shade = colors.HexColor(
                scale_policy.get("missing_color", "#ECEFF1")
                if scale_policy
                else "#ECEFF1"
            )
            label = "-"
            if value is not None:
                number = float(value)
                if scale_policy:
                    shade = _heatmap_color(number, scale_policy, palette)
                else:
                    hue = colors.HexColor(
                        palette[2 if number < 0 else 0]
                        if signed_palette
                        else ("#79A5D4" if number < 0 else "#E09570")
                    )
                    neutral = (
                        colors.HexColor(palette[1]) if signed_palette else colors.white
                    )
                    shade = colors.linearlyInterpolatedColor(
                        neutral, hue, 0, scale, min(abs(number), scale)
                    )
                label = format_numeric_value(
                    value, fixed_decimals=policy.get("value_fixed_decimals")
                ) + policy.get("value_suffix", "")
            drawing.add(
                Rect(
                    x,
                    y,
                    cell_width,
                    cell_height,
                    fillColor=shade,
                    strokeColor=colors.white,
                )
            )
            cell_label = _text(
                x + cell_width / 2,
                y + (cell_height - value_size) / 2 + 2,
                label,
                anchor="middle",
                style=value_style,
            )
            if value is not None and scale_policy and "ink_threshold" in scale_policy:
                comparison = abs(number) if scale_policy.get("ink_absolute") else number
                threshold = float(scale_policy["ink_threshold"])
                cell_label.fillColor = colors.HexColor(
                    scale_policy.get("strong_ink_color", "#FFFFFF")
                    if comparison >= threshold
                    else scale_policy.get("weak_ink_color", "#343E4C")
                )
            value_labels.append(cell_label)
    for label in value_labels:
        drawing.add(label)
    return drawing


def _axis_value(value: object) -> float | None:
    try:
        number = float(str(value))
    except ValueError:
        return None
    return number if isfinite(number) else None


def _interval(
    chart: Drawing,
    center: float,
    values: list[str | None],
    y: Callable[[float], float],
    palette: list[str] | None = None,
) -> None:
    if len(values) < 2:
        return
    lower, upper, *markers = values
    if lower is None or upper is None:
        return
    bottom, top = y(float(lower)), y(float(upper))
    color = _color(0, palette)
    chart.add(Line(center, bottom, center, top, strokeColor=color, strokeWidth=2))
    for cap in (bottom, top):
        chart.add(Line(center - 4, cap, center + 4, cap, strokeColor=color))
    if markers and markers[0] is not None:
        chart.add(
            Circle(
                center,
                y(float(markers[0])),
                3,
                fillColor=_color(1, palette),
                strokeColor=None,
            )
        )


def _signed_ranges(values: list[str | None]) -> list[tuple[int, float, float]]:
    ranges = []
    positive = negative = 0.0
    for index, raw in enumerate(values):
        if raw is None:
            continue
        value = float(raw)
        if value >= 0:
            ranges.append((index, positive, positive + value))
            positive += value
        else:
            ranges.append((index, negative, negative + value))
            negative += value
    return ranges


def _inline_bars(
    block: dict,
    width: float,
    target_height: float | None = None,
    policy: dict | None = None,
) -> Drawing | LongTable | None:
    policy = policy or {}
    points, labels = block["points"], block["series_labels"]
    bands = [_signed_ranges(point["ys"]) for point in points]
    ends = [end for band in bands for _, _, end in band]
    if not ends:
        return None
    minimum, maximum = min(0, min(ends)), max(0, max(ends))
    axis_options = policy.get("axis_contract", {}).get("x")
    if axis_options is not None:
        axis = checked_axis("bar", ends, options=axis_options)
        if axis is not None:
            minimum, maximum = float(axis.minimum), float(axis.maximum)
    span = maximum - minimum or 1
    if _uses_compact_inline_bars(block, policy):
        return _compact_inline_bars(
            points,
            bands,
            labels,
            width,
            target_height,
            minimum,
            maximum,
            policy,
        )

    bar_width = width * 0.36 - 10
    body = ParagraphStyle(
        "inline-chart", fontName="NotoSansKR", fontSize=8, leading=11, wordWrap="CJK"
    )

    def text(value: str):
        return PdfRenderer.paragraph(value, body)

    def x(value: float) -> float:
        return bar_width * (value - minimum) / span

    rows = [
        [
            text(block["x_label"] or "항목"),
            text("비례 막대"),
            text(block["y_label"] or "관측값"),
        ]
    ]
    for point, band in zip(points, bands, strict=True):
        drawing = Drawing(bar_width, 12)
        drawing.add(
            Rect(
                0,
                2,
                bar_width,
                8,
                fillColor=colors.HexColor("#EDF2F6"),
                strokeColor=None,
            )
        )
        for index, start, end in band:
            drawing.add(
                Rect(
                    min(x(start), x(end)),
                    2,
                    abs(x(end) - x(start)),
                    8,
                    fillColor=_color(index, policy.get("palette")),
                    strokeColor=None,
                )
            )
        drawing.add(Line(x(0), 1, x(0), 11, strokeColor=TEXT, strokeWidth=0.5))
        title = str(point["x"] or "")
        if point.get("series"):
            title += f"\n{point['series']}"
        values = [
            _chart_number_label(value, policy) if value is not None else "미관측"
            for value in point["ys"]
        ]
        if len(values) > 1:
            values = [
                f"{label} {value}" for label, value in zip(labels, values, strict=True)
            ]
        rows.append([text(title), drawing, text("\n".join(values))])
    return LongTable(
        rows,
        colWidths=[width * 0.34, width * 0.36, width * 0.30],
        repeatRows=1,
        minRowHeights=(
            [target_height / len(rows)] * len(rows) if target_height else None
        ),
        style=TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EDF2F6")),
                ("LINEBELOW", (0, 0), (-1, -1), 0.25, AXIS),
            ]
        ),
        spaceAfter=8,
    )


def _uses_compact_inline_bars(block: dict, policy: dict) -> bool:
    points = block.get("points", [])
    return (
        policy.get("show_legend") is True
        and bool(points)
        and all("label" in point and "secondary_label" in point for point in points)
    )


def _compact_inline_bars(
    points: list[dict],
    bands: list[list[tuple[int, float, float]]],
    labels: list[str],
    width: float,
    target_height: float | None,
    minimum: float,
    maximum: float,
    policy: dict,
) -> Drawing:
    left = 5
    label_width = width * 0.24
    value_width = width * 0.23
    bar_left = left + label_width
    bar_width = width - left * 2 - label_width - value_width
    bar_height = 8
    span = maximum - minimum or 1
    label_font, label_size = "NotoSansKRBold", 8
    detail_font, detail_size = "NotoSansKR", 7
    line_height = 9
    row_text = []
    row_heights = []
    for point in points:
        left_lines = _caption_lines(
            str(point.get("x") or ""), label_width, label_font, label_size
        )
        if rate_label := point.get("series"):
            left_lines.extend(
                _caption_lines(str(rate_label), label_width, detail_font, detail_size)
            )
        right_lines = _caption_lines(
            str(point.get("label") or "미관측"), value_width, label_font, label_size
        )
        secondary_label = point.get("secondary_label")
        right_lines.extend(
            _caption_lines(
                str(secondary_label or "비율 미관측"),
                value_width,
                detail_font,
                detail_size,
            )
        )
        row_text.append((left_lines, right_lines))
        row_heights.append(
            max(18, max(len(left_lines), len(right_lines)) * line_height + 4)
        )

    legend_rows = []
    current_legend_row = []
    legend_used_width = left
    available_legend_width = width - 2 * left
    for index, label in enumerate(labels):
        label_lines = _caption_lines(
            str(label), available_legend_width - 24, detail_font, detail_size
        )
        label_width_pt = max(
            stringWidth(line, detail_font, detail_size) for line in label_lines
        )
        item_width = 6 + 4 + label_width_pt + 14
        if current_legend_row and legend_used_width + item_width > width - left:
            legend_rows.append(current_legend_row)
            current_legend_row = []
            legend_used_width = left
        current_legend_row.append((index, label_lines, legend_used_width))
        legend_used_width += item_width
    if current_legend_row:
        legend_rows.append(current_legend_row)
    legend_row_heights = [
        max(8, max(len(lines) for _, lines, _ in row) * line_height)
        for row in legend_rows
    ]
    legend_height = sum(legend_row_heights) + (4 if legend_rows else 0)
    minimum_height = sum(row_heights) + legend_height + 4
    height = max(float(target_height or 0), float(minimum_height))
    if target_height and height > minimum_height:
        extra = (height - minimum_height) / len(row_heights)
        row_heights = [row_height + extra for row_height in row_heights]
    drawing = Drawing(width, height)

    def x(value: float) -> float:
        return bar_left + bar_width * (value - minimum) / span

    content_top = height - 4
    row_top = content_top
    for index, (point, band) in enumerate(zip(points, bands, strict=True)):
        row_height = row_heights[index]
        center_y = row_top - row_height / 2
        left_lines, right_lines = row_text[index]
        bar_y = center_y - bar_height / 2
        drawing.add(
            Rect(
                bar_left,
                bar_y,
                bar_width,
                bar_height,
                fillColor=colors.HexColor("#EDF2F6"),
                strokeColor=None,
            )
        )
        for series_index, start, end in band:
            drawing.add(
                Rect(
                    min(x(start), x(end)),
                    bar_y,
                    abs(x(end) - x(start)),
                    bar_height,
                    fillColor=_color(series_index, policy.get("palette")),
                    strokeColor=None,
                )
            )
        drawing.add(
            Line(x(0), bar_y - 1, x(0), bar_y + bar_height + 1, strokeColor=TEXT)
        )

        for text_index, text_line in enumerate(left_lines):
            drawing.add(
                _text(
                    left,
                    center_y
                    + (len(left_lines) - 1) * line_height / 2
                    - text_index * line_height,
                    text_line,
                    size=label_size if text_index == 0 else detail_size,
                    style={
                        "bold": text_index == 0,
                        "foreground": "#142B42" if text_index == 0 else "#536B7E",
                    },
                )
            )
        value_x = bar_left + bar_width + 7
        for text_index, text_line in enumerate(right_lines):
            drawing.add(
                _text(
                    value_x,
                    center_y
                    + (len(right_lines) - 1) * line_height / 2
                    - text_index * line_height,
                    text_line,
                    size=label_size if text_index == 0 else detail_size,
                    style={
                        "bold": text_index == 0,
                        "foreground": "#142B42" if text_index == 0 else "#536B7E",
                    },
                )
            )
        row_top -= row_height

    legend_top = legend_height
    for row, row_height in zip(legend_rows, legend_row_heights, strict=True):
        baseline = legend_top - row_height / 2 - detail_size * 0.35
        for index, label_lines, item_x in row:
            drawing.add(
                Rect(
                    item_x,
                    baseline - 1,
                    6,
                    6,
                    fillColor=_color(index, policy.get("palette")),
                    strokeColor=None,
                )
            )
            for text_index, text_line in enumerate(label_lines):
                drawing.add(
                    _text(
                        item_x + 10,
                        baseline
                        + (len(label_lines) - 1) * line_height / 2
                        - text_index * line_height,
                        text_line,
                        size=detail_size,
                        style={"foreground": "#536B7E"},
                    )
                )
        legend_top -= row_height

    return drawing


def _waterfall(
    chart: Drawing,
    points: list[dict],
    left: float,
    slot: float,
    y: Callable[[float], float],
    tick_baseline: float,
    palette: list[str] | None = None,
    axis_text_boxes: list[tuple[float, float, float, float]] | None = None,
    line_obstacles: list[tuple[tuple[float, float], tuple[float, float], float]]
    | None = None,
    policy: dict | None = None,
) -> None:
    bar = min(56, slot * 0.64)
    bars = []
    for index, point in enumerate(points):
        if len(point["ys"]) < 3:
            continue
        start, end, amount = point["ys"][:3]
        if start is None or end is None or amount is None:
            continue
        start_y, end_y = y(float(start)), y(float(end))
        center = left + slot * (index + 0.5)
        total = index in (0, len(points) - 1)
        color = (
            _color(0, palette)
            if total
            else (
                _color(1 if end_y < start_y else 2, palette)
                if palette
                else colors.HexColor("#137D85" if end_y < start_y else "#BC483D")
            )
        )
        box = (
            center - bar / 2,
            min(start_y, end_y),
            center + bar / 2,
            min(start_y, end_y) + max(0.4, abs(start_y - end_y)),
        )
        bars.append((index, point, start_y, end_y, center, color, box, amount))

    label_boxes = list(axis_text_boxes or [])
    label_boxes.extend(
        _glyph_text_box(
            center,
            tick_baseline,
            _point_label(point["x"]),
            "NotoSansKR",
            7,
            anchor="middle",
        )
        for _, point, _, _, center, _, _, _ in bars
    )
    label_boxes.extend(box for *_, box, _ in bars)
    strokes = list(line_obstacles or [])
    for index, _, _, end_y, center, _, _, _ in bars:
        if index + 1 < len(points) and any(
            value is not None for value in points[index + 1]["ys"][:1]
        ):
            strokes.extend(
                _visible_strokes(
                    (center + bar / 2, end_y),
                    (center + slot - bar / 2, end_y),
                    0.5,
                    [3, 3],
                )
            )

    leaders = []
    labels = []
    value_boxes = []
    for _, _, start_y, end_y, center, color, mark_box, amount in bars:
        default_baseline = max(start_y, end_y) + 4
        label = _chart_number_label(amount, policy)
        label_x, label_y, label_box = _resolve_value_label_position(
            label,
            center,
            [
                min(chart.height - 2, default_baseline),
                *(
                    min(chart.height - 2, max(1, default_baseline + offset))
                    for offset in (10, -10, 20, -20, 30, -30)
                ),
            ],
            "NotoSansKR",
            7,
            mark_box,
            chart.width,
            chart.height,
            [*label_boxes, *value_boxes],
            strokes,
        )
        leader = _value_label_leader(center, max(start_y, end_y), 0, label_box, color)
        if leader is not None:
            leaders.append(leader)
        labels.append(_text(label_x, label_y, label, anchor="middle", size=7))
        value_boxes.append(label_box)

    for index, point, start_y, end_y, center, color, mark_box, amount in bars:
        chart.add(
            Rect(
                mark_box[0],
                mark_box[1],
                bar,
                mark_box[3] - mark_box[1],
                fillColor=color,
                strokeColor=None,
            )
        )
        chart.add(
            _text(
                center,
                tick_baseline,
                _point_label(point["x"]),
                anchor="middle",
                size=7,
            )
        )
        if index + 1 < len(points) and any(
            v is not None for v in points[index + 1]["ys"][:1]
        ):
            chart.add(
                Line(
                    center + bar / 2,
                    end_y,
                    center + slot - bar / 2,
                    end_y,
                    strokeColor=TEXT,
                    strokeDashArray=[3, 3],
                    strokeWidth=0.5,
                )
            )
    for leader in leaders:
        chart.add(leader)
    for label in labels:
        chart.add(label)


def _source_frame(
    chart: Drawing | LongTable | None, width: float, style: dict
) -> Drawing | LongTable | None:
    if not isinstance(chart, Drawing):
        return chart
    padding = style.get("padding_pt", 0)
    border_width = style.get("border_width_pt", 0)
    border_style = style.get("border_style", "solid")
    background = style.get("background")
    if not padding and not border_width and background is None:
        return chart

    height = chart.height + 2 * padding
    framed = Drawing(width, height)
    if background:
        framed.add(
            Rect(
                0,
                0,
                width,
                height,
                fillColor=colors.HexColor(background),
                strokeColor=None,
            )
        )
    inner = Group()
    inner.add(chart)
    inner.translate(padding, padding)
    framed.add(inner)

    if border_width and border_style != "none":
        dash = {"dashed": [3, 2], "dotted": [1, 2]}.get(border_style)
        inset = border_width / 2
        framed.add(
            Rect(
                inset,
                inset,
                width - border_width,
                height - border_width,
                fillColor=None,
                strokeColor=colors.HexColor(style.get("border_color", "#C7CBD1")),
                strokeWidth=border_width,
                strokeDashArray=dash,
            )
        )
    if graph := getattr(chart, "_bubble_pdf_graph", None):
        framed._bubble_pdf_graph = _source_frame(graph, width, style)
        framed._bubble_pdf_entries = chart._bubble_pdf_entries
    return framed


def _caption_lines(
    text: str, width: float, font_name: str, font_size: float
) -> list[str]:
    lines = []
    for paragraph in text.splitlines() or [text]:
        current = ""
        for word in paragraph.split():
            candidate = f"{current} {word}".strip()
            if stringWidth(candidate, font_name, font_size) <= width:
                current = candidate
                continue
            if current:
                lines.append(current)
                current = ""
            for character in word:
                candidate = current + character
                if current and stringWidth(candidate, font_name, font_size) > width:
                    lines.append(current)
                    current = character
                    continue
                require(
                    stringWidth(candidate, font_name, font_size) <= width,
                    "INVALID_CONTENT",
                    422,
                    "차트 제목이 출력 구획보다 깁니다.",
                )
                current = candidate
        if current:
            lines.append(current)
    return lines


def _with_captions(chart: Drawing | LongTable | None, width: float, policy: dict):
    caption_inset = policy.get("caption_inset_pt", CHART_CAPTION_INSET_PT)
    caption_top = policy.get("caption_top_pt", CHART_CAPTION_TOP_PT)
    caption_bottom = policy.get("caption_bottom_pt", CHART_CAPTION_BOTTOM_PT)
    captions = [
        ("inner_title", "inner_title_style", {"font_size_pt": 9, "bold": True}),
        ("subtitle", "subtitle_style", {"font_size_pt": 8}),
    ]
    rendered_captions = []
    for text_key, style_key, defaults in captions:
        text = policy.get(text_key)
        if not text:
            continue
        style = {**defaults, **policy.get(style_key, {})}
        font_size = style.get("font_size_pt", 9)
        font_name = "NotoSansKRBold" if style.get("bold", False) else "NotoSansKR"
        line_height = font_size * style.get("line_height", 1.2)
        available_width = width - 2 * caption_inset
        require(available_width > 0, "INVALID_CONTENT", 422)
        wrapped = _caption_lines(text, available_width, font_name, font_size)
        rendered_captions.append((wrapped, style, font_name, font_size, line_height))
    if chart is None or not rendered_captions:
        return chart
    require(isinstance(chart, Drawing), "INVALID_CONTENT", 422)
    line_height_total = sum(
        len(lines) * line_height for lines, _, _, _, line_height in rendered_captions
    )
    caption_spacing = sum(
        style.get("space_after_pt", 2) for _, style, _, _, _ in rendered_captions[:-1]
    )
    caption_height = caption_top + caption_bottom + line_height_total + caption_spacing
    result = Drawing(width, chart.height + caption_height)
    result.add(chart)
    baseline = chart.height + caption_height - caption_top
    for caption_index, (lines, style, font_name, font_size, line_height) in enumerate(
        rendered_captions
    ):
        align = style.get("text_align", "left")
        if align == "center":
            x, anchor = width / 2, "middle"
        elif align == "right":
            x, anchor = width - caption_inset, "end"
        else:
            x, anchor = caption_inset, "start"
        for line in lines:
            result.add(
                String(
                    x,
                    baseline - font_size,
                    line,
                    textAnchor=anchor,
                    fontName=font_name,
                    fontSize=font_size,
                    fillColor=colors.HexColor(style.get("foreground", "#343E4C")),
                )
            )
            baseline -= line_height
        if caption_index + 1 < len(rendered_captions):
            baseline -= style.get("space_after_pt", 2)
    if graph := getattr(chart, "_bubble_pdf_graph", None):
        result._bubble_pdf_graph = _with_captions(graph, width, policy)
        result._bubble_pdf_entries = chart._bubble_pdf_entries
    return result


def _center_chart(chart: Drawing | LongTable | None, width: float) -> Drawing | None:
    if chart is None:
        return None
    require(isinstance(chart, Drawing), "INVALID_CONTENT", 422)
    result = Drawing(width, chart.height)
    content = Group()
    content.add(chart)
    content.translate((width - chart.width) / 2, 0)
    result.add(content)
    if graph := getattr(chart, "_bubble_pdf_graph", None):
        result._bubble_pdf_graph = _center_chart(graph, width)
        result._bubble_pdf_entries = chart._bubble_pdf_entries
    return result


def draw(
    block: dict, width: float, policy: dict | None = None
) -> Drawing | LongTable | None:
    policy = policy or {}
    style = block.get("style", {})
    padding = style.get("padding_pt", 0)
    chart_width = width - 2 * padding
    require(not padding or chart_width >= 32, "INVALID_CONTENT", 422)
    frame_width = chart_width
    plot_width_pct = policy.get("plot_width_pct")
    if plot_width_pct is not None:
        require(0 < plot_width_pct <= 100, "INVALID_CONTENT", 422)
        chart_width *= plot_width_pct / 100
        require(chart_width >= 32, "INVALID_CONTENT", 422)
    kind = block["chart_kind"]
    target_height = policy.get("height_pt")
    if "quadrant_labels" in policy:
        chart = draw_quadrants(block, chart_width, policy)
    elif policy.get("render_mode") in {"horizontal_bar", "magnitude_track"}:
        chart = draw_horizontal(block, chart_width, policy)
    elif policy.get("render_mode") == "horizontal_interval":
        chart = _horizontal_interval(block, chart_width, target_height, policy)
    elif kind == "heatmap":
        chart = _heatmap(
            block["points"], chart_width, target_height, policy.get("palette"), policy
        )
    elif kind == "inline_bars":
        chart = _inline_bars(block, chart_width, target_height, policy)
    else:
        render_mode = policy.get("render_mode")
        if render_mode == "composition_bar":
            chart = _composition_bar(
                block["points"], chart_width, target_height or 20, policy
            )
        else:
            if render_mode in {"line", "bar"}:
                kind = render_mode
            require(
                kind
                in {
                    "line",
                    "bar",
                    "stacked_bar",
                    "bubble",
                    "interval",
                    "waterfall",
                    "composition",
                },
                "INVALID_CONTENT",
                422,
                "이 그래프 유형의 서버 PDF 출력은 지원되지 않습니다.",
            )
            chart = (
                _pie(block["points"], chart_width, target_height or 155)
                if kind == "composition"
                else _axis_chart(block, chart_width, target_height, policy, kind)
            )
    if plot_width_pct is not None:
        chart = _center_chart(chart, frame_width)
    return _source_frame(_with_captions(chart, frame_width, policy), width, style)


def _horizontal_interval(
    block: dict, width: float, target_height: float | None, policy: dict
) -> Drawing | None:
    points = [
        point
        for point in block["points"]
        if len(point["ys"]) >= 2 and all(value is not None for value in point["ys"][:2])
    ]
    if not points:
        return None
    values = [
        float(value) for point in points for value in point["ys"] if value is not None
    ]
    x_references = policy.get("x_reference_lines", ())
    reference_values = [float(reference["value"]) for reference in x_references]
    domain_values = [*values, *reference_values]
    require(all(isfinite(value) for value in values), "INVALID_CONTENT", 422)
    require(all(isfinite(value) for value in reference_values), "INVALID_CONTENT", 422)
    require(
        all(float(point["ys"][0]) <= float(point["ys"][1]) for point in points),
        "INVALID_CONTENT",
        422,
    )
    axis_options = policy.get("axis_contract", {}).get("x")
    axis = (
        checked_axis(
            "interval",
            [value for point in points for value in point["ys"] if value is not None],
            refs=[0, *reference_values],
            options=axis_options,
        )
        if axis_options is not None
        else None
    )
    low, high = (
        (float(axis.minimum), float(axis.maximum))
        if axis
        else (min(0, min(domain_values)), max(0, max(domain_values)))
    )
    if low == high:
        low, high = low - 1, high + 1
    label_style = policy.get("label_style", {})
    label_font, label_size = _font(label_style, 8)
    tick_style = policy.get("x_tick_style", {})
    tick_font, tick_size = _font(tick_style, 7)
    axis_title_style = policy.get("axis_title_style", {})
    axis_title_font, axis_title_size = _font(axis_title_style, 8)
    value_style = policy.get("value_style", {})
    value_font, value_size = _font(value_style, 7)
    label_width = max(
        stringWidth(str(point["x"]), label_font, label_size) for point in points
    )

    def interval_value_label(point: dict) -> str | None:
        if "label" in point:
            label = point["label"]
            require(label is None or isinstance(label, str), "INVALID_CONTENT", 422)
            return label
        if policy.get("show_value_labels") and len(point["ys"]) > 2:
            marker = point["ys"][2]
            if marker is not None:
                return format_numeric_value(
                    marker,
                    fixed_decimals=policy.get("value_fixed_decimals"),
                    show_positive_sign=True,
                )
        return None

    value_labels = [
        label for point in points if (label := interval_value_label(point)) is not None
    ]
    value_width = max(
        (stringWidth(value, value_font, value_size) for value in value_labels),
        default=0,
    )
    point_label_heading = policy.get("point_label_heading")
    heading_width = (
        stringWidth(point_label_heading, axis_title_font, axis_title_size)
        if point_label_heading
        else 0
    )
    ticks = (
        axis.ticks if axis else [low + (high - low) * index / 4 for index in range(5)]
    )
    tick_labels = (
        [axis_tick_label(tick) for tick in ticks] if axis else axis_tick_labels(ticks)
    )
    tick_widths = [stringWidth(label, tick_font, tick_size) for label in tick_labels]
    margins = policy.get("plot_margins_pt")
    if margins is None:
        left = min(width * 0.4, max(70, label_width + 12))
        right_margin = 55 if value_labels else 15
    else:
        left = float(margins["left"])
        right_margin = float(margins["right"])
    left = max(left, tick_widths[0] / 2 + PLOT_EDGE_GAP_PT)
    right_margin = max(right_margin, tick_widths[-1] / 2 + PLOT_EDGE_GAP_PT)
    if value_labels or point_label_heading:
        right_margin = max(
            right_margin,
            max(value_width, heading_width) + 4 + PLOT_EDGE_GAP_PT,
        )
    right = width - right_margin
    require(
        right - left >= MINIMUM_PLOT_WIDTH_PT,
        "INVALID_CONTENT",
        422,
        "축 눈금과 값 라벨이 들어가도록 여백 또는 차트 크기를 조정해 주세요.",
    )
    plot_margins = (
        {**margins, "left": left, "right": right_margin}
        if margins is not None
        else None
    )
    category_width = left - 7
    require(category_width > 0, "INVALID_CONTENT", 422)
    label_lines = [
        _bubble_label_lines(
            str(point["x"]), category_width, font_size=label_size, font_name=label_font
        )
        for point in points
    ]
    axis_title = _bubble_label_lines(
        block.get("y_label") or "",
        right - left,
        font_size=axis_title_size,
        font_name=axis_title_font,
    )
    axis_leading = max(10, axis_title_size * 1.2)
    label_leading = max(10, label_size * 1.2)
    axis_extra = max(0, len(axis_title) - 1) * axis_leading
    tick_ascent, tick_descent = getAscentDescent(tick_font, tick_size)
    title_ascent, title_descent = getAscentDescent(axis_title_font, axis_title_size)
    title_top = 3 + axis_extra + title_ascent
    tick_baseline = max(17 + axis_extra, title_top + 2 - tick_descent)
    required_bottom_margin = tick_baseline + tick_ascent + 2
    max_lines = max(map(len, label_lines), default=1)
    top_margin = max(20, 15 + (max_lines - 1) * label_leading / 2)
    x_tick_position = policy.get("x_tick_position", "bottom")
    top_tick_reserve = tick_ascent - tick_descent + 4 if x_tick_position == "top" else 0
    heading_reserve = title_ascent - title_descent + 4 if point_label_heading else 0
    reference_label_size = max(
        (
            reference.get("style", {}).get("font_size_pt", 7)
            for reference in x_references
            if reference.get("label")
        ),
        default=0,
    )
    if reference_label_size:
        reference_font = (
            "NotoSansKRBold"
            if any(
                reference.get("style", {}).get("bold")
                and reference.get("label")
                and reference.get("style", {}).get("font_size_pt", 7)
                == reference_label_size
                for reference in x_references
            )
            else "NotoSansKR"
        )
        reference_ascent, reference_descent = getAscentDescent(
            reference_font, reference_label_size
        )
        reference_label_reserve = (
            reference_ascent
            - reference_descent
            + (tick_ascent - tick_descent + 2 if x_tick_position == "top" else 0)
            + 4
        )
    else:
        reference_ascent = reference_descent = 0
        reference_label_reserve = 0
    required_top_margin = max(
        top_tick_reserve,
        heading_reserve,
        reference_label_reserve,
    )
    if plot_margins is not None:
        top_margin = max(float(margins["top"]), required_top_margin)
    else:
        top_margin = max(top_margin, required_top_margin)
    if x_tick_position == "top":
        bottom_margin = max(
            5 + (max_lines - 1) * label_leading / 2,
            5 + axis_extra + title_ascent if axis_title else 0,
        )
    else:
        bottom_margin = max(
            30 + axis_extra + (max_lines - 1) * label_leading / 2,
            required_bottom_margin,
        )
    if plot_margins is not None:
        plot_margins["top"] = top_margin
        plot_margins["bottom"] = max(float(margins["bottom"]), bottom_margin)
    row_height = max(12, max_lines * label_leading)
    minimum_height = (
        top_margin
        + bottom_margin
        + (
            len(points) * row_height
            if margins
            else max(1, len(points) - 1) * row_height
        )
    )
    if plot_margins is not None:
        minimum_height = max(
            minimum_height,
            plot_margins["top"] + plot_margins["bottom"] + len(points) * row_height,
        )
    height = (
        max(target_height, minimum_height)
        if target_height is not None
        else max(50 + 22 * len(points), minimum_height)
    )
    drawing = Drawing(width, height)
    if plot_margins is None:
        left_plot, right_plot = left, right
        bottom_plot, top_plot = bottom_margin, height - top_margin
    else:
        left_plot, right_plot, bottom_plot, top_plot = _plot_bounds(
            width, height, plot_margins
        )
    require(
        right_plot - left_plot >= MINIMUM_PLOT_WIDTH_PT and top_plot > bottom_plot,
        "INVALID_CONTENT",
        422,
        "축 눈금과 값 라벨이 들어가도록 여백 또는 차트 크기를 조정해 주세요.",
    )

    def x(value: float) -> float:
        return left_plot + (right_plot - left_plot) * (value - low) / (high - low)

    labels = tick_labels
    tick_positions = [x(float(tick)) for tick in ticks]
    tick_widths = [stringWidth(label, tick_font, tick_size) for label in labels]
    require(
        tick_positions[0] >= tick_widths[0] / 2
        and width - tick_positions[-1] >= tick_widths[-1] / 2
        and all(
            right_position - left_position >= (left_width + right_width) / 2 + 2
            for left_position, right_position, left_width, right_width in zip(
                tick_positions[:-1],
                tick_positions[1:],
                tick_widths[:-1],
                tick_widths[1:],
                strict=True,
            )
        ),
        "INVALID_CONTENT",
        422,
    )
    axis_text_boxes = []
    line_obstacles = []
    row_centers = [
        top_plot - (index + 0.5) * (top_plot - bottom_plot) / len(points)
        if margins
        else height
        - top_margin
        - index * (height - top_margin - bottom_margin) / max(1, len(points) - 1)
        for index in range(len(points))
    ]
    category_text_boxes = [
        _glyph_text_box(
            left_plot - 6,
            row_centers[index]
            - 3
            + (len(lines) - 1) * label_leading / 2
            - line_index * label_leading,
            line,
            label_font,
            label_size,
            anchor="end",
        )
        for index, lines in enumerate(label_lines)
        for line_index, line in enumerate(lines)
    ]
    axis_title_boxes = [
        _glyph_text_box(
            (left_plot + right_plot) / 2,
            3 + (len(axis_title) - line_index - 1) * axis_leading,
            line,
            axis_title_font,
            axis_title_size,
            anchor="middle",
        )
        for line_index, line in enumerate(axis_title)
    ]
    rendered_tick_baseline = (
        top_plot + 2 - tick_descent if x_tick_position == "top" else tick_baseline
    )
    marker_boxes = [
        (
            x(float(point["ys"][2])) - policy.get("point_radius_pt", 3),
            row_centers[index] - policy.get("point_radius_pt", 3),
            x(float(point["ys"][2])) + policy.get("point_radius_pt", 3),
            row_centers[index] + policy.get("point_radius_pt", 3),
        )
        for index, point in enumerate(points)
        if len(point["ys"]) > 2 and point["ys"][2] is not None
    ]
    for tick, label in zip(ticks, labels):
        value = float(tick)
        grid_line = Line(x(value), bottom_plot, x(value), top_plot, strokeColor=AXIS)
        drawing.add(grid_line)
        line_obstacles.extend(_line_obstacles(grid_line))
        drawing.add(
            _text(
                x(value),
                rendered_tick_baseline,
                label,
                anchor="middle",
                size=tick_size,
                style=tick_style,
            )
        )
        axis_text_boxes.append(
            _glyph_text_box(
                x(value),
                rendered_tick_baseline,
                label,
                tick_font,
                tick_size,
                anchor="middle",
            )
        )
    zero_style = policy.get("zero_reference_style", {})
    zero_line_style = zero_style.get("border_style", "dashed")
    dash_patterns = {"solid": None, "dashed": [3, 3], "dotted": [1, 2]}
    require(zero_line_style in dash_patterns, "INVALID_CONTENT", 422)
    zero_line = Line(
        x(0),
        bottom_plot,
        x(0),
        top_plot,
        strokeColor=colors.HexColor(zero_style["foreground"])
        if "foreground" in zero_style
        else TEXT,
        strokeWidth=zero_style.get("border_width_pt", 1),
        strokeDashArray=dash_patterns[zero_line_style],
    )
    drawing.add(zero_line)
    line_obstacles.extend(_line_obstacles(zero_line))
    reference_dash_patterns = {"solid": None, "dashed": [3, 2], "dotted": [1, 2]}
    for reference in x_references:
        reference_style = reference.get("style", {})
        reference_value = float(reference["value"])
        reference_color = colors.HexColor(reference_style.get("foreground", "#C46B2D"))
        reference_line = Line(
            x(reference_value),
            bottom_plot,
            x(reference_value),
            top_plot,
            strokeColor=reference_color,
            strokeWidth=reference_style.get("border_width_pt", 1.2),
            strokeDashArray=reference_dash_patterns[
                reference_style.get("border_style", "dashed")
            ],
        )
        drawing.add(reference_line)
        line_obstacles.extend(_line_obstacles(reference_line))
        if reference_label := reference.get("label"):
            reference_font, reference_size = _font(reference_style, 7)
            reference_ascent, reference_descent = getAscentDescent(
                reference_font, reference_size
            )
            baseline = top_plot + 2 - reference_descent
            if x_tick_position == "top":
                baseline = rendered_tick_baseline + tick_ascent - tick_descent + 2
            label_x = x(reference_value) + 3
            reference_text = _text(
                label_x,
                baseline,
                reference_label,
                size=reference_size,
                style=reference_style,
            )
            if "foreground" not in reference_style:
                reference_text.fillColor = reference_color
            drawing.add(reference_text)
            axis_text_boxes.append(
                _glyph_text_box(
                    label_x,
                    baseline,
                    reference_label,
                    reference_font,
                    reference_size,
                )
            )
    if point_label_heading:
        heading_center = (right_plot + width - 4) / 2
        heading_baseline = (top_plot + height - title_ascent - title_descent) / 2
        heading_box = _glyph_text_box(
            heading_center,
            heading_baseline,
            point_label_heading,
            axis_title_font,
            axis_title_size,
            anchor="middle",
        )
        drawing.add(
            _text(
                heading_center,
                heading_baseline,
                point_label_heading,
                anchor="middle",
                size=axis_title_size,
                style=axis_title_style,
            )
        )
        axis_text_boxes.append(heading_box)
    for index, point in enumerate(points):
        lower, upper = map(float, point["ys"][:2])
        row_y = row_centers[index]
        line_obstacles.extend(
            _visible_strokes(
                (x(lower), row_y),
                (x(upper), row_y),
                policy.get("interval_line_width_pt", 2),
            )
        )
        for bound in (lower, upper):
            cap_half_height = policy.get("interval_cap_half_height_pt", 4)
            if cap_half_height > 0:
                line_obstacles.extend(
                    _visible_strokes(
                        (x(bound), row_y - cap_half_height),
                        (x(bound), row_y + cap_half_height),
                        policy.get("interval_cap_width_pt", 1),
                    )
                )
    value_label_nodes = []
    value_label_boxes = []
    value_label_leaders = []
    for index, point in enumerate(points):
        y = row_centers[index]
        lower, upper, *markers = point["ys"]
        lines = label_lines[index]
        for line_index, line in enumerate(lines):
            baseline = (
                y
                - 3
                + (len(lines) - 1) * label_leading / 2
                - line_index * label_leading
            )
            drawing.add(
                _text(left_plot - 6, baseline, line, anchor="end", style=label_style)
            )
        marker = float(markers[0]) if markers and markers[0] is not None else 0
        sign_color = (
            policy.get(
                "interval_positive_color" if marker > 0 else "interval_negative_color"
            )
            if marker
            else None
        )
        interval_color = (
            colors.HexColor(sign_color)
            if sign_color
            else _color(0, policy.get("palette"))
        )
        interval_line = Line(
            x(float(lower)),
            y,
            x(float(upper)),
            y,
            strokeColor=interval_color,
            strokeWidth=policy.get("interval_line_width_pt", 2),
        )
        drawing.add(interval_line)
        for bound in (lower, upper):
            cap_half_height = policy.get("interval_cap_half_height_pt", 4)
            if cap_half_height > 0:
                cap = Line(
                    x(float(bound)),
                    y - cap_half_height,
                    x(float(bound)),
                    y + cap_half_height,
                    strokeColor=interval_color,
                    strokeWidth=policy.get("interval_cap_width_pt", 1),
                )
                drawing.add(cap)
        marker = markers[0] if markers else None
        marker_x = (
            x(float(marker))
            if marker is not None
            else x((float(lower) + float(upper)) / 2)
        )
        marker_radius = policy.get("point_radius_pt", 3) if marker is not None else 0
        if marker is not None:
            drawing.add(
                Circle(
                    marker_x,
                    y,
                    marker_radius,
                    fillColor=colors.HexColor(sign_color)
                    if sign_color
                    else _color(1, policy.get("palette")),
                    strokeColor=None,
                )
            )
        label_text = interval_value_label(point)
        if label_text is not None:
            label_width = stringWidth(label_text, value_font, value_size)
            mark_box = (
                marker_x - marker_radius,
                y - marker_radius,
                marker_x + marker_radius,
                y + marker_radius,
            )
            label_x, label_y, label_box = _resolve_value_label_position(
                label_text,
                width - 4 - label_width / 2,
                [
                    y - 3,
                    *(y - 3 + offset for offset in (8, -10, 16, -18, 26, -30, 36)),
                ],
                value_font,
                value_size,
                mark_box,
                width,
                height,
                [
                    *axis_text_boxes,
                    *category_text_boxes,
                    *axis_title_boxes,
                    *marker_boxes,
                    *value_label_boxes,
                ],
                line_obstacles,
                search_horizontally=False,
            )
            leader = (
                _value_label_leader(
                    marker_x, y, marker_radius, label_box, interval_color
                )
                if "label" not in point and marker is not None
                else None
            )
            if leader is not None:
                value_label_leaders.append(leader)
            label = _text(
                label_x,
                label_y,
                label_text,
                anchor="middle",
                size=value_size,
                style=value_style,
            )
            if "foreground" not in value_style:
                label.fillColor = interval_color
            value_label_nodes.append(label)
            value_label_boxes.append(label_box)
    for line_index, line in enumerate(axis_title):
        drawing.add(
            _text(
                (left_plot + right_plot) / 2,
                3 + (len(axis_title) - line_index - 1) * axis_leading,
                line,
                anchor="middle",
                size=axis_title_size,
                style=axis_title_style,
            )
        )
    for leader in value_label_leaders:
        drawing.add(leader)
    for label in value_label_nodes:
        drawing.add(label)
    return drawing


def _bubble_positions(
    chart: Drawing,
    points: list[dict],
    left: float,
    right: float,
    bottom: float,
    top: float,
    tick_baseline: float,
    options: dict | None = None,
    tick_style: dict | None = None,
    strict_layout: bool = False,
) -> list[float]:
    tick_style = tick_style or {}
    tick_font, tick_size = _font(tick_style, 7)
    axis_layout = _bubble_axis_layout(points, options)
    if axis_layout is None:
        return []
    low, high, observed, ticks, labels = axis_layout

    def coordinate(value: float) -> float:
        return left + (right - left) * (value - low) / (high - low)

    tick_positions = [coordinate(float(tick)) for tick in ticks]
    tick_widths = [stringWidth(label, tick_font, tick_size) for label in labels]
    tick_layout_fits = (
        tick_positions[0] >= tick_widths[0] / 2
        and chart.width - tick_positions[-1] >= tick_widths[-1] / 2
        and all(
            right_position - left_position >= (left_width + right_width) / 2 + 2
            for left_position, right_position, left_width, right_width in zip(
                tick_positions[:-1],
                tick_positions[1:],
                tick_widths[:-1],
                tick_widths[1:],
                strict=True,
            )
        )
    )
    require(
        not strict_layout or tick_layout_fits,
        "INVALID_CONTENT",
        422,
        "X축 눈금 레이블을 겹치지 않고 표시할 폭이 부족합니다.",
    )
    for tick, label in zip(ticks, labels):
        amount = float(tick)
        chart.add(
            _text(
                coordinate(amount),
                tick_baseline,
                label,
                anchor="middle",
                size=tick_size,
                style=tick_style,
            )
        )
    if low <= 0 <= high:
        zero = coordinate(0)
        chart.add(
            Line(zero, bottom, zero, top, strokeColor=AXIS, strokeDashArray=[3, 3])
        )
    return [coordinate(number) for number in observed]


def _bubble_axis_layout(
    points: list[dict], options: dict | None
) -> tuple[float, float, list[float], list[float | Decimal], list[str]] | None:
    numbers = [_axis_value(point["x"]) for point in points]
    observed = [number for number in numbers if number is not None]
    if len(observed) != len(points):
        return None
    low, high = min([0.0, *observed]), max([0.0, *observed])
    axis = (
        checked_axis("scatter", [point["x"] for point in points], options=options)
        if options is not None
        else None
    )
    if axis:
        low, high = float(axis.minimum), float(axis.maximum)
        ticks: list[float | Decimal] = list(axis.ticks)
        labels = [axis_tick_label(tick) for tick in ticks]
    else:
        if high == low:
            low, high = low - 1, high + 1
        ticks = [low + (high - low) * index / 4 for index in range(5)]
        labels = axis_tick_labels(ticks)
    return low, high, observed, ticks, labels


def _line_crosses_box(
    start: tuple[float, float],
    end: tuple[float, float],
    box: tuple[float, float, float, float],
) -> bool:
    """Return whether a leader segment enters a label's bounding rectangle."""
    lower, upper = 0.0, 1.0
    for position, delta, low, high in zip(
        start, (end[0] - start[0], end[1] - start[1]), box[:2], box[2:], strict=True
    ):
        if delta == 0:
            if not low <= position <= high:
                return False
            continue
        near, far = sorted(((low - position) / delta, (high - position) / delta))
        lower, upper = max(lower, near), min(upper, far)
        if lower > upper:
            return False
    return True


def _visible_strokes(
    start: tuple[float, float],
    end: tuple[float, float],
    width: float,
    dash: list[float] | tuple[float, ...] | None = None,
) -> list[tuple[tuple[float, float], tuple[float, float], float]]:
    length = hypot(end[0] - start[0], end[1] - start[1])
    if length == 0:
        return []
    if not dash:
        return [(start, end, width)]
    pattern = [float(value) for value in dash]
    if len(pattern) % 2:
        pattern *= 2
    if not pattern or any(value <= 0 for value in pattern):
        return [(start, end, width)]

    dx, dy = end[0] - start[0], end[1] - start[1]
    segments = []
    distance = 0.0
    dash_index = 0
    while distance < length:
        next_distance = min(length, distance + pattern[dash_index % len(pattern)])
        if dash_index % 2 == 0:
            segments.append(
                (
                    (
                        start[0] + dx * distance / length,
                        start[1] + dy * distance / length,
                    ),
                    (
                        start[0] + dx * next_distance / length,
                        start[1] + dy * next_distance / length,
                    ),
                    width,
                )
            )
        distance = next_distance
        dash_index += 1
    return segments


def _point_segment_distance_squared(
    point: tuple[float, float],
    start: tuple[float, float],
    end: tuple[float, float],
) -> float:
    dx, dy = end[0] - start[0], end[1] - start[1]
    length_squared = dx * dx + dy * dy
    if length_squared == 0:
        return (point[0] - start[0]) ** 2 + (point[1] - start[1]) ** 2
    projection = max(
        0.0,
        min(
            1.0,
            ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length_squared,
        ),
    )
    nearest = start[0] + projection * dx, start[1] + projection * dy
    return (point[0] - nearest[0]) ** 2 + (point[1] - nearest[1]) ** 2


def _stroke_intersects_box(
    stroke: tuple[tuple[float, float], tuple[float, float], float],
    box: tuple[float, float, float, float],
) -> bool:
    start, end, width = stroke
    if _line_crosses_box(start, end, box):
        return True

    corners = (
        (box[0], box[1]),
        (box[0], box[3]),
        (box[2], box[1]),
        (box[2], box[3]),
    )
    start_dx = max(box[0] - start[0], 0.0, start[0] - box[2])
    start_dy = max(box[1] - start[1], 0.0, start[1] - box[3])
    end_dx = max(box[0] - end[0], 0.0, end[0] - box[2])
    end_dy = max(box[1] - end[1], 0.0, end[1] - box[3])
    minimum_distance = min(
        start_dx * start_dx + start_dy * start_dy,
        end_dx * end_dx + end_dy * end_dy,
        *(_point_segment_distance_squared(corner, start, end) for corner in corners),
    )
    return minimum_distance <= (width / 2) ** 2


def _line_obstacles(
    line: Line,
) -> list[tuple[tuple[float, float], tuple[float, float], float]]:
    return _visible_strokes(
        (line.x1, line.y1),
        (line.x2, line.y2),
        float(line.strokeWidth or 1),
        line.strokeDashArray,
    )


def _bubble_label_lines(
    value: str,
    width: float,
    *,
    font_size: float = 7,
    font_name: str = "NotoSansKR",
) -> list[str]:
    """Wrap without deleting or changing any character in a selected name."""
    lines = []
    current = ""
    for character in value:
        candidate = current + character
        if current and stringWidth(candidate, font_name, font_size) > width:
            lines.append(current)
            current = character
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _bubble_point_key(raw_x: str, raw_y: str) -> tuple:
    try:
        return Decimal(raw_x), Decimal(raw_y)
    except InvalidOperation:
        return raw_x, raw_y


def _bubble_group_tag(numbers: list[int]) -> str:
    if len(numbers) > 2 and numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"{numbers[0]}–{numbers[-1]}"
    return ",".join(map(str, numbers))


def _text_box(
    x: float,
    baseline: float,
    value: str,
    font: str,
    font_size: float,
    padding: float = 1,
    anchor: str = "start",
) -> tuple[float, float, float, float]:
    width = stringWidth(value, font, font_size)
    ascent, descent = getAscentDescent(font, font_size)
    if anchor == "middle":
        left, right = x - width / 2, x + width / 2
    elif anchor == "end":
        left, right = x - width, x
    else:
        left, right = x, x + width
    return (
        left - padding,
        baseline + descent - padding,
        right + padding,
        baseline + ascent + padding,
    )


def _boxes_overlap(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
) -> bool:
    return (
        first[0] < second[2]
        and first[2] > second[0]
        and first[1] < second[3]
        and first[3] > second[1]
    )


@lru_cache(maxsize=2)
def _outline_font(font_path: str):
    from fontTools.ttLib import TTFont

    font = TTFont(font_path, lazy=False)
    return font, font.getBestCmap(), font.getGlyphSet()


@lru_cache(maxsize=4096)
def _font_text_ink_metrics(
    font_path: str, font_size: float, value: str
) -> tuple[float, float, float, float, float]:
    from fontTools.pens.boundsPen import BoundsPen

    font, cmap, glyph_set = _outline_font(font_path)
    left = bottom = float("inf")
    right = top = float("-inf")
    advance = 0
    with _GLYPH_METRICS_LOCK:
        for character in value:
            glyph_name = cmap.get(ord(character))
            require(
                glyph_name is not None,
                "INVALID_CONTENT",
                422,
                "차트의 출력 글꼴에서 지원하지 않는 문자가 있습니다.",
            )
            pen = BoundsPen(glyph_set)
            glyph_set[glyph_name].draw(pen)
            if pen.bounds is not None:
                glyph_left, glyph_bottom, glyph_right, glyph_top = pen.bounds
                left = min(left, advance + glyph_left)
                bottom = min(bottom, glyph_bottom)
                right = max(right, advance + glyph_right)
                top = max(top, glyph_top)
            advance += font["hmtx"].metrics[glyph_name][0]

    if left == float("inf"):
        return 0, 0, 0, 0, 0
    scale = font_size / font["head"].unitsPerEm
    return left * scale, bottom * scale, right * scale, top * scale, advance * scale


def _glyph_text_box(
    x: float,
    baseline: float,
    value: str,
    font_name: str,
    font_size: float,
    padding: float = 0,
    anchor: str = "start",
) -> tuple[float, float, float, float]:
    from reportlab.pdfbase import pdfmetrics

    font_path = pdfmetrics.getFont(font_name).face.filename
    ink_left, ink_bottom, ink_right, ink_top, advance = _font_text_ink_metrics(
        font_path, font_size, value
    )
    if anchor == "middle":
        start = x - advance / 2
    elif anchor == "end":
        start = x - advance
    else:
        start = x
    return (
        start + ink_left - padding,
        baseline + ink_bottom - padding,
        start + ink_right + padding,
        baseline + ink_top + padding,
    )


def _resolve_value_label_position(
    value: str,
    anchor_x: float,
    baseline_candidates: list[float],
    font: str,
    font_size: float,
    mark_box: tuple[float, float, float, float],
    chart_width: float,
    chart_height: float,
    obstacles: list[tuple[float, float, float, float]],
    line_obstacles: list[tuple[tuple[float, float], tuple[float, float], float]]
    | None = None,
    *,
    search_horizontally: bool = True,
) -> tuple[float, float, tuple[float, float, float, float]]:
    """Keep a free default label anchor; search nearby only when it collides."""
    text_width = stringWidth(value, font, font_size)
    mark_center_x = (mark_box[0] + mark_box[2]) / 2
    mark_half_width = (mark_box[2] - mark_box[0]) / 2
    candidates = [(anchor_x, baseline) for baseline in baseline_candidates]
    if search_horizontally:
        for baseline in baseline_candidates:
            for gap in (3, 6, 12, 20, 32, 48):
                side_offset = mark_half_width + text_width / 2 + gap
                candidates.extend(
                    (
                        (mark_center_x + side_offset, baseline),
                        (mark_center_x - side_offset, baseline),
                    )
                )
    step = max(8, font_size + 2)
    default_baseline = baseline_candidates[0]
    fallback_baselines = sorted(
        (step * index for index in range(int(chart_height / step) + 1)),
        key=lambda baseline: abs(baseline - default_baseline),
    )
    for baseline in fallback_baselines:
        candidates.append((anchor_x, baseline))
        if search_horizontally:
            for gap in (6, 16, 32):
                side_offset = mark_half_width + text_width / 2 + gap
                candidates.extend(
                    (
                        (mark_center_x + side_offset, baseline),
                        (mark_center_x - side_offset, baseline),
                    )
                )

    seen = set()
    default_position = (
        round(anchor_x, 4),
        round(baseline_candidates[0], 4),
    )
    has_horizontal_candidate = False
    for x, baseline in candidates:
        position = (round(x, 4), round(baseline, 4))
        if position in seen:
            continue
        seen.add(position)
        padding = 0 if position == default_position else PLOT_TEXT_INK_MARGIN_PT
        box = _glyph_text_box(
            x,
            baseline,
            value,
            font,
            font_size,
            padding=padding,
            anchor="middle",
        )
        if 0 <= box[0] and box[2] <= chart_width:
            has_horizontal_candidate = True
        if (
            box[0] < 0
            or box[1] < 0
            or box[2] > chart_width
            or box[3] > chart_height
            or any(_boxes_overlap(box, obstacle) for obstacle in obstacles)
            or any(_stroke_intersects_box(line, box) for line in (line_obstacles or []))
        ):
            continue
        return x, baseline, box

    raise _ValueLabelPlacementError(
        f"그래프 값 레이블 {value!r}을 축 눈금·데이터 표시·다른 레이블·그래프 경계와 겹치지 않게 배치할 수 없습니다.",
        can_extend_height=has_horizontal_candidate,
    )


def _resolve_axis_value_label_position(
    chart: Drawing,
    value: str,
    anchor_x: float,
    baseline_candidates: list[float],
    font: str,
    font_size: float,
    mark_box: tuple[float, float, float, float],
    plot_height: float,
    obstacles: list[tuple[float, float, float, float]],
    line_obstacles: list[tuple[tuple[float, float], tuple[float, float], float]]
    | None = None,
    *,
    search_horizontally: bool = True,
) -> tuple[float, float, tuple[float, float, float, float]]:
    """Use a free lane above the chart only after ordinary placement fails."""
    try:
        return _resolve_value_label_position(
            value,
            anchor_x,
            baseline_candidates,
            font,
            font_size,
            mark_box,
            chart.width,
            plot_height,
            obstacles,
            line_obstacles,
            search_horizontally=search_horizontally,
        )
    except _ValueLabelPlacementError as error:
        if not error.can_extend_height:
            raise

    original_height = chart.height
    glyph_bounds = _glyph_text_box(
        0,
        0,
        value,
        font,
        font_size,
        padding=PLOT_TEXT_INK_MARGIN_PT,
        anchor="middle",
    )
    step = max(8, font_size + 2)
    lane_gap = 1
    first_clear_baseline = original_height + lane_gap - glyph_bounds[1]
    lane_baseline = ceil(first_clear_baseline / step) * step
    expanded_height = lane_baseline + glyph_bounds[3] + lane_gap
    chart.height = expanded_height
    chart_obstacle = (0, 0, chart.width, original_height)
    try:
        return _resolve_value_label_position(
            value,
            anchor_x,
            baseline_candidates,
            font,
            font_size,
            mark_box,
            chart.width,
            expanded_height,
            [*obstacles, chart_obstacle],
            line_obstacles,
            search_horizontally=search_horizontally,
        )
    except _ValueLabelPlacementError:
        chart.height = original_height
        raise


def _value_label_leader(
    anchor_x: float,
    anchor_y: float,
    mark_radius: float,
    box: tuple[float, float, float, float],
    color,
) -> Line | None:
    target_x = min(max(anchor_x, box[0]), box[2])
    target_y = min(max(anchor_y, box[1]), box[3])
    dx, dy = target_x - anchor_x, target_y - anchor_y
    distance = hypot(dx, dy)
    if distance - mark_radius <= 6 or distance == 0:
        return None
    start_x = anchor_x + dx * mark_radius / distance
    start_y = anchor_y + dy * mark_radius / distance
    return Line(
        start_x, start_y, target_x, target_y, strokeColor=color, strokeWidth=0.5
    )


def _bubble_label_area(
    chart: Drawing,
    bubbles: list[tuple[float, float, float, str, colors.Color]],
    coordinates: list[tuple[str, str, str, str] | None] | None,
    left: float,
    right: float,
    bottom: float,
    top: float,
    reference_lines: tuple[float, ...] = (),
    label_style: dict | None = None,
) -> None:
    """Connect numbered plotted points to an expandable list of full names."""
    label_style = label_style or {}
    font, font_size = _font(label_style, 7)
    line_height = max(10, font_size * 1.3)
    available = chart.width - 27
    require(available > 0, "INVALID_CONTENT", 422)
    entries, groups = [], {}
    for index, (x, y, _, label, color) in enumerate(bubbles):
        if not label:
            continue
        number = len(entries) + 1
        values = coordinates[index] if coordinates else None
        value = f"[{number}] {label}"
        if values:
            x_value, y_value, raw_x, raw_y = values
            value += f" (x {x_value}; y {y_value})"
            identity = _bubble_point_key(raw_x, raw_y)
        else:
            identity = (x, y)
        entries.append(
            (
                _bubble_label_lines(
                    value, available, font_size=font_size, font_name=font
                ),
                color,
                value,
            )
        )
        groups.setdefault(identity, {"x": x, "y": y, "numbers": []})["numbers"].append(
            number
        )

    occupied = [
        (x - r - 2, y - r - 2, x + r + 2, y + r + 2) for x, y, r, _, _ in bubbles
    ]
    occupied.extend((left, y - 1, right, y + 1) for y in reference_lines)
    leaders, badge_boxes, missed = [], [], []
    for group in groups.values():
        x, y = group["x"], group["y"]
        tag = _bubble_group_tag(group["numbers"])
        tag_width = stringWidth(tag, font, font_size)
        ascent, descent = getAscentDescent(font, font_size)
        row_step = max(9, font_size + 2)
        column_step = max(6, tag_width + 2)
        positions = [
            (left + 1 + col * column_step, bottom + 1 - descent + row * row_step)
            for row in range(
                max(0, int((top - bottom - ascent + descent - 2) / row_step) + 1)
            )
            for col in range(
                max(0, int((right - left - tag_width - 2) / column_step) + 1)
            )
        ]
        positions.sort(key=lambda pos: abs(pos[0] - x) + abs(pos[1] - y))
        for text_x, baseline in positions:
            box = _text_box(text_x, baseline, tag, font, font_size)
            if any(
                box[0] < b[2] and box[2] > b[0] and box[1] < b[3] and box[3] > b[1]
                for b in occupied
            ):
                continue
            end = (min(max(x, text_x), text_x + tag_width), min(max(y, box[1]), box[3]))
            if any(_line_crosses_box(*line, box) for line in leaders) or any(
                _line_crosses_box((x, y), end, previous) for previous in badge_boxes
            ):
                continue
            chart.add(Line(x, y, *end, strokeColor=TEXT, strokeWidth=0.5))
            tag_text = _text(text_x, baseline, tag, size=font_size, style=label_style)
            if "foreground" not in label_style:
                tag_text.fillColor = TEXT
            chart.add(tag_text)
            occupied.append(box)
            badge_boxes.append(box)
            leaders.append(((x, y), end))
            break
        else:
            missed.append((x, y, tag))
    rows = sum(len(lines) for lines, _, _ in entries)
    old_height = chart.height
    chart.height += (rows + len(missed)) * line_height + 12
    for index, (x, y, tag) in enumerate(missed):
        baseline = old_height + 4 + index * line_height
        chart.add(Line(x, y, 8, baseline + 3, strokeColor=TEXT, strokeWidth=0.5))
        chart.add(_text(8, baseline, tag, size=font_size, style=label_style))
    baseline = chart.height - 10
    list_start = len(chart.contents)
    for lines, color, _ in entries:
        chart.add(Circle(11, baseline + 2, 2.5, fillColor=color, strokeColor=None))
        for line in lines:
            text = _text(19, baseline, line, size=font_size, style=label_style)
            if "foreground" not in label_style:
                text.fillColor = color
            chart.add(text)
            baseline -= line_height
    chart._bubble_pdf_spec = {
        "start": list_start,
        "end": len(chart.contents),
        "graph_height": old_height + (len(missed) * 10 + 4 if missed else 0),
        "entries": [(value, color) for _, color, value in entries],
    }


def _label_bubbles(
    chart: Drawing,
    bubbles: list[tuple[float, float, float, str, colors.Color]],
    left: float,
    right: float,
    bottom: float,
    top: float,
    *,
    selected_only: bool = False,
    coordinates: list[tuple[str, str, str, str] | None] | None = None,
    reference_lines: tuple[float, ...] = (),
    label_style: dict | None = None,
) -> None:
    """Place selected labels without obscuring marks, or up to three defaults."""
    label_style = label_style or {}
    font, font_size = _font(label_style, 7)
    ascent, descent = getAscentDescent(font, font_size)
    occupied = [
        (x - radius - 2, y - radius - 2, x + radius + 2, y + radius + 2)
        for x, y, radius, _, _ in bubbles
    ]
    occupied.extend((left, y - 1, right, y + 1) for y in reference_lines)
    label_boxes = []
    leaders = []
    original_contents = len(chart.contents)
    selected_count = sum(bool(label) for _, _, _, label, _ in bubbles)
    shown = 0
    for x, y, radius, label, color in sorted(bubbles, key=lambda item: -item[2]):
        if not label:
            continue
        text_width = stringWidth(label, font, font_size)
        candidates = [
            (radius + 3, 3),
            (-radius - text_width - 3, 3),
            (radius + 3, 12),
            (-radius - text_width - 3, -10),
        ]
        if selected_only:
            candidates.extend(
                (dx, dy)
                for distance in (18, 28, 40, 54, 70)
                for dx, dy in (
                    (radius + 3, distance),
                    (-radius - text_width - 3, distance),
                    (radius + 3, -distance),
                    (-radius - text_width - 3, -distance),
                )
            )
            # Nearby positions can all be blocked even when the plot has room.
            # Search the whole plotting area before suppressing a selected label.
            grid = [
                (
                    left + 1 + column * 8 - x,
                    bottom + 1 - descent - y + row * max(10, font_size + 3),
                )
                for row in range(
                    max(
                        0,
                        int(
                            (top - bottom - ascent + descent - 2)
                            / max(10, font_size + 3)
                        )
                        + 1,
                    )
                )
                for column in range(
                    max(0, int((right - left - text_width - 2) / 8) + 1)
                )
            ]
            candidates.extend(
                sorted(grid, key=lambda offset: abs(offset[0]) + abs(offset[1]))
            )
        for dx, dy in candidates:
            x0, baseline = x + dx, y + dy
            box = _text_box(x0, baseline, label, font, font_size)
            if box[0] < left or box[2] > right or box[1] < bottom or box[3] > top:
                continue
            if any(
                box[0] < b[2] and box[2] > b[0] and box[1] < b[3] and box[3] > b[1]
                for b in occupied
            ):
                continue
            edge_x = min(max(x, x0), x0 + text_width)
            edge_y = min(max(y, box[1]), box[3])
            leader = ((x, y), (edge_x, edge_y))
            if selected_only and (
                any(_line_crosses_box(*old, box) for old in leaders)
                or any(_line_crosses_box(*leader, old) for old in label_boxes)
            ):
                continue
            text = _text(x0, baseline, label, size=font_size, style=label_style)
            if selected_only and "foreground" not in label_style:
                text.fillColor = color
            chart.add(text)
            if selected_only:
                chart.add(
                    Line(x, y, edge_x, edge_y, strokeColor=color, strokeWidth=0.5)
                )
                leaders.append(leader)
                label_boxes.append(box)
            occupied.append(box)
            shown += 1
            break
        if not selected_only and shown == 3:
            break
    if selected_only and shown != selected_count:
        del chart.contents[original_contents:]
        _bubble_label_area(
            chart,
            bubbles,
            coordinates,
            left,
            right,
            bottom,
            top,
            reference_lines,
            label_style,
        )


def _axis_chart(
    block: dict,
    width: float,
    target_height: float | None = None,
    policy: dict | None = None,
    render_mode: str | None = None,
) -> Drawing | None:
    policy = policy or {}
    kind, points = render_mode or block["chart_kind"], block["points"]
    require(
        "value_thousands_separator" not in policy
        or (
            kind in {"line", "waterfall"}
            and type(policy["value_thousands_separator"]) is bool
        ),
        "INVALID_CONTENT",
        422,
    )
    show_x_tick_labels = policy.get("show_x_tick_labels", True)
    require(type(show_x_tick_labels) is bool, "INVALID_CONTENT", 422)
    partial_opacity = policy.get("partial_value_opacity")
    require(
        partial_opacity is None
        or (
            kind in {"line", "bar", "stacked_bar"}
            and type(partial_opacity) in (int, float)
            and isfinite(partial_opacity)
            and 0 < partial_opacity <= 1
        ),
        "INVALID_CONTENT",
        422,
    )

    def partial_mark_style(point: dict, *, stroke_only: bool = False) -> dict:
        if partial_opacity is None or point.get("observation_state") != "partial":
            return {}
        return {
            "strokeOpacity": partial_opacity,
            **({} if stroke_only else {"fillOpacity": partial_opacity}),
        }

    def partial_mark_color(point: dict, color: colors.Color | None):
        if (
            color is None
            or partial_opacity is None
            or point.get("observation_state") != "partial"
        ):
            return color
        # The SVG renderer reads Color.alpha; PDF also supports shape opacity.
        # Keep the original palette objects opaque for labels and legends.
        return colors.Color(color.red, color.green, color.blue, alpha=partial_opacity)

    missing_series_band = policy.get("missing_series_band")
    missing_series_index = None
    if missing_series_band is not None:
        require(isinstance(missing_series_band, dict), "INVALID_CONTENT", 422)
        missing_series_index = missing_series_band.get("series_index")
        label = missing_series_band.get("label")
        label_style = missing_series_band.get("label_style", {})
        require(
            kind == "line"
            and type(missing_series_index) is int
            and 0 <= missing_series_index < len(block.get("series_labels", ()))
            and isinstance(missing_series_band.get("series_field"), str)
            and bool(missing_series_band["series_field"])
            and isinstance(missing_series_band.get("fill_color"), str)
            and len(missing_series_band["fill_color"]) == 7
            and missing_series_band["fill_color"].startswith("#")
            and (label is None or isinstance(label, str) and bool(label.strip()))
            and isinstance(label_style, dict),
            "INVALID_CONTENT",
            422,
        )
    observation_states_present = any("observation_state" in point for point in points)
    require(
        not observation_states_present or kind in {"line", "bar", "stacked_bar"},
        "INVALID_CONTENT",
        422,
    )
    for point in points:
        if "observation_state" in point:
            require(
                point["observation_state"] in {None, "complete", "partial"},
                "INVALID_CONTENT",
                422,
            )
    partial_observation_style = policy.get("partial_observation_style")
    if partial_observation_style is not None:
        require(
            kind in {"line", "bar", "stacked_bar"}
            and partial_observation_style.get("background")
            and partial_observation_style.get("border_style")
            in {"solid", "dashed", "dotted"},
            "INVALID_CONTENT",
            422,
        )
    observation_notes = []
    for point in points:
        note = point.get("observation_note")
        require(note is None or isinstance(note, str), "INVALID_CONTENT", 422)
        if isinstance(note, str) and note.strip():
            require(
                point.get("observation_state") == "partial"
                and partial_observation_style is not None
                and "foreground" in partial_observation_style
                and "font_size_pt" in partial_observation_style,
                "INVALID_CONTENT",
                422,
                "관측 메모는 부분 관측 구간의 명시적 메모여야 합니다.",
            )
            observation_notes.append(note)
    if observation_notes:
        note_font, note_size = _font(partial_observation_style, 8)
        require(
            type(note_size) in (int, float) and isfinite(note_size) and note_size > 0,
            "INVALID_CONTENT",
            422,
        )
        observation_note_space = max(
            _glyph_text_box(
                0,
                0,
                note,
                note_font,
                note_size,
                anchor="middle",
            )[3]
            - _glyph_text_box(
                0,
                0,
                note,
                note_font,
                note_size,
                anchor="middle",
            )[1]
            + 4
            for note in observation_notes
        )
    else:
        observation_note_space = 0
    require(
        "show_x_label" not in policy
        or (
            kind in {"line", "bar", "interval", "stacked_bar", "waterfall"}
            and type(policy["show_x_label"]) is bool
        ),
        "INVALID_CONTENT",
        422,
    )
    x_value_suffix = policy.get("x_value_suffix", "")
    if "x_value_suffix" in policy:
        require(
            type(x_value_suffix) is str
            and len(x_value_suffix) <= 20
            and (
                kind == "bar" or (kind == "bubble" and bool(policy.get("size_label")))
            ),
            "INVALID_CONTENT",
            422,
        )
    bar_width_ratio = policy.get("bar_width_ratio")
    if "bar_width_ratio" in policy:
        require(
            kind == "bar"
            and isinstance(bar_width_ratio, (int, float))
            and not isinstance(bar_width_ratio, bool)
            and isfinite(bar_width_ratio)
            and 0.01 <= bar_width_ratio <= 1,
            "INVALID_CONTENT",
            422,
        )
    line_point_inset = policy.get("line_point_inset_pt")
    if "line_point_inset_pt" in policy:
        require(
            kind == "line"
            and isinstance(line_point_inset, (int, float))
            and not isinstance(line_point_inset, bool)
            and isfinite(line_point_inset)
            and 0 <= line_point_inset <= 100,
            "INVALID_CONTENT",
            422,
        )
    show_x_label = bool(block.get("x_label")) and policy.get("show_x_label", True)
    date_presentation = policy.get("x_date_presentation")
    calendar_tick_days = policy.get("x_tick_calendar_days")
    calendar_tick_months = policy.get("x_tick_calendar_months")
    x_tick_stride = policy.get("x_tick_stride")
    calendar_dates = None
    calendar_month_dates = None
    if x_tick_stride is not None:
        require(
            kind in {"line", "bar", "stacked_bar"}
            and type(x_tick_stride) is int
            and 1 <= x_tick_stride <= 500
            and calendar_tick_days is None
            and calendar_tick_months is None,
            "INVALID_CONTENT",
            422,
        )
    if date_presentation is not None:
        require(
            kind in {"line", "bar"}
            and date_presentation
            in {
                "month_day_slash",
                "year_month_short",
                "day_of_month",
                "day_of_month_padded",
            },
            "INVALID_CONTENT",
            422,
        )
        if date_presentation in {
            "month_day_slash",
            "day_of_month",
            "day_of_month_padded",
        }:
            calendar_dates = _calendar_dates(points)
        else:
            calendar_month_dates = _calendar_month_dates(points)
    if calendar_tick_days is not None:
        require(
            kind == "line"
            and date_presentation
            in {"month_day_slash", "day_of_month", "day_of_month_padded"}
            and type(calendar_tick_days) is int
            and 1 <= calendar_tick_days <= 31,
            "INVALID_CONTENT",
            422,
        )
        if calendar_dates is None:
            calendar_dates = _calendar_dates(points)
    if calendar_tick_months is not None:
        require(
            kind == "line"
            and date_presentation == "year_month_short"
            and type(calendar_tick_months) is int
            and 1 <= calendar_tick_months <= 12,
            "INVALID_CONTENT",
            422,
        )
        if calendar_month_dates is None:
            calendar_month_dates = _calendar_month_dates(points)
    date_slash = kind == "line" and (
        date_presentation == "month_day_slash"
        or (date_presentation is None and "axis_contract" in policy)
    )

    month_labels_by_point = (
        {
            id(point): f"{current_date.year % 100:02d}-{current_date.month:02d}"
            for point, current_date in zip(points, calendar_month_dates, strict=True)
        }
        if date_presentation == "year_month_short"
        else {}
    )
    day_labels_by_point = (
        {
            id(point): (
                f"{current_date.day:02d}"
                if date_presentation == "day_of_month_padded"
                else str(current_date.day)
            )
            for point, current_date in zip(points, calendar_dates, strict=True)
        }
        if date_presentation in {"day_of_month", "day_of_month_padded"}
        else {}
    )

    def x_tick_label(point: dict) -> str:
        if date_presentation in {"day_of_month", "day_of_month_padded"}:
            label = day_labels_by_point[id(point)]
        else:
            label = month_labels_by_point.get(id(point)) or _point_label(
                point["x"], date_slash=date_slash
            )
            if kind == "bar":
                label += x_value_suffix
        if point.get("observation_state") == "partial" and not label.endswith("*"):
            label += "*"
        return label

    sized_bubble = kind == "bubble" and bool(policy.get("size_label"))
    original_size_scale = (
        kind == "bubble" and policy.get("bubble_radius_policy") == "sqrt_starts"
    )
    if original_size_scale:
        points = [
            point
            for point in points
            if point.get("size") is not None and _axis_value(point.get("x")) is not None
        ]
        if not points:
            return None
    palette = policy.get("palette")
    point_colors = policy.get("point_colors", {})
    category_colors = policy.get("category_colors", {})
    selected_bubbles = sized_bubble and "point_colors" in policy
    bands = (
        [_signed_ranges(point["ys"]) for point in points]
        if kind == "stacked_bar"
        else []
    )
    if bands:
        observed = [end for band in bands for _, _, end in band]
    else:
        observed = [
            float(value)
            for point in points
            if (
                kind not in ("interval", "waterfall")
                or (
                    kind == "interval"
                    and len(point["ys"]) >= 2
                    and all(value is not None for value in point["ys"][:2])
                )
                or (
                    kind == "waterfall"
                    and len(point["ys"]) >= 3
                    and all(value is not None for value in point["ys"][:3])
                )
            )
            for value in (point["ys"][:2] if kind == "waterfall" else point["ys"])
            if value is not None
        ]
    show_missing = kind == "line" and policy.get("missing_value_marker") == "cross"
    if not observed and (
        (policy.get("axis_contract") and missing_series_band is None)
        or not ((show_missing or missing_series_band is not None) and points)
    ):
        return None
    show_legend = policy.get("show_legend", True)
    legend_position = policy.get("legend_position")
    top_label = bool(
        block.get("y_label") and policy.get("y_label_position") == "top-left"
    )
    height = max(target_height or 156, 64 if show_legend or top_label else 48)
    vertical_scale = height / 156
    chart = Drawing(width, height + observation_note_space)
    scatter_lines = policy.get("scatter_lines", ())
    scatter_bottom_legend = (
        kind == "bubble"
        and show_legend
        and legend_position == "bottom"
        and bool(scatter_lines)
    )
    bottom_legend = (
        show_legend
        and legend_position == "bottom"
        and (kind == "line" or scatter_bottom_legend)
    )
    top_right_legend = (
        kind in {"line", "bar", "stacked_bar"}
        and show_legend
        and legend_position == "top_right"
    )
    bottom_legend_space = 14 if bottom_legend else 0
    caption_baseline = max(3, vertical_scale) + bottom_legend_space
    has_bottom_caption = show_x_label or policy.get("y_label_position") == "below"
    tick_baseline = max(
        12 * vertical_scale + bottom_legend_space,
        caption_baseline + 11 if has_bottom_caption else 3 + bottom_legend_space,
    )
    base_legend_baseline = (
        3
        if bottom_legend
        else min(137 * vertical_scale, height - (20 if top_label else 10))
    )
    legend_baseline = base_legend_baseline + (
        observation_note_space if observation_notes and not bottom_legend else 0
    )
    margins = policy.get("plot_margins_pt")
    label_style = policy.get("label_style", {})
    x_tick_style = policy.get("x_tick_style", {})
    x_tick_label_style = x_tick_style if "x_tick_style" in policy else label_style
    x_tick_font, x_tick_size = _font(x_tick_label_style, 7)
    x_tick_ascent, x_tick_descent = getAscentDescent(x_tick_font, x_tick_size)
    axis_title_style = policy.get("axis_title_style", {})
    axis_title_font, axis_title_size = _font(axis_title_style, 8)
    title_ascent, title_descent = getAscentDescent(axis_title_font, axis_title_size)
    left, right = 48, width - 15
    base = max(27 * vertical_scale + bottom_legend_space, tick_baseline + 10)
    top = min(
        122 * vertical_scale,
        legend_baseline - 5 - observation_note_space
        if show_legend and not bottom_legend
        else height - 10,
    )
    if margins is not None:
        left, right, base, top = _plot_bounds(width, height, margins)
        tick_baseline = base - x_tick_size - 3
        caption_baseline = (
            tick_baseline - axis_title_size - 5 if show_x_label else tick_baseline
        )
        require(
            tick_baseline + x_tick_ascent <= base - 2
            and (
                not show_x_label
                or (
                    caption_baseline + title_descent >= 1
                    and tick_baseline + x_tick_descent
                    >= caption_baseline + title_ascent + 2
                )
            ),
            "INVALID_CONTENT",
            422,
            "X축 눈금과 제목을 표시할 아래쪽 여백이 부족합니다.",
        )
        if show_x_label:
            require(
                stringWidth(block["x_label"], axis_title_font, axis_title_size)
                <= right - left - 2,
                "INVALID_CONTENT",
                422,
                "X축 제목이 들어가도록 여백 또는 차트 크기를 조정해 주세요.",
            )
    elif x_tick_style or axis_title_style:
        if show_x_label:
            require(
                stringWidth(block["x_label"], axis_title_font, axis_title_size)
                <= right - left - 2,
                "INVALID_CONTENT",
                422,
                "X축 제목을 잘리지 않게 표시할 폭이 부족합니다.",
            )
            caption_top = caption_baseline + title_ascent
            tick_baseline = max(
                tick_baseline,
                caption_top + 2 - x_tick_descent,
            )
        base = max(base, tick_baseline + x_tick_ascent + 2)
        require(
            not show_x_label
            or tick_baseline + x_tick_descent >= caption_baseline + title_ascent + 2,
            "INVALID_CONTENT",
            422,
            "X축 눈금과 제목이 함께 들어가도록 아래 여백 또는 차트 높이를 조정해 주세요.",
        )
        require(
            top > base,
            "INVALID_CONTENT",
            422,
            "선택한 글자 크기에 맞는 그래프 영역이 부족합니다.",
        )
    y_scale = policy.get("y_scale")
    references = policy.get("y_reference_lines", [])
    if policy.get("show_reference_value"):
        references = [
            {
                **reference,
                "label": " ".join(
                    part
                    for part in (
                        reference.get("label", ""),
                        format_numeric_value(
                            reference["value"],
                            fixed_decimals=policy.get("value_fixed_decimals"),
                        )
                        + policy.get("value_suffix", ""),
                    )
                    if part
                ),
            }
            for reference in references
        ]
    legend_positions = (
        _reference_legend_positions(references, block["series_labels"], right)
        if references and show_legend and not top_right_legend
        else {}
    )
    reference_values = [float(line["value"]) for line in references]
    require(all(isfinite(value) for value in reference_values), "INVALID_CONTENT", 422)
    domain_values = [*observed, *reference_values]
    axis_options = policy.get("axis_contract", {}).get("y")
    cumulative_axis = kind in {"stacked_bar", "waterfall"}
    axis_kind = "scatter" if kind == "bubble" else "bar" if cumulative_axis else kind
    axis_values = (
        observed
        if cumulative_axis
        else [value for point in points for value in point["ys"]]
    )
    axis = (
        checked_axis(
            axis_kind,
            axis_values,
            refs=reference_values,
            options=axis_options,
        )
        if axis_options is not None and not y_scale
        else None
    )
    automatic_domain = domain_values or [0.0, 1.0]
    minimum, maximum = (
        (float(y_scale["min"]), float(y_scale["max"]))
        if y_scale
        else (min(0, min(automatic_domain)), max(0, max(automatic_domain)))
    )
    if axis:
        minimum, maximum = float(axis.minimum), float(axis.maximum)
    elif y_scale is None and sized_bubble:
        minimum, maximum = min(domain_values), max(domain_values)
        margin = max((maximum - minimum) * 0.2, 1)
        minimum, maximum = minimum - margin, maximum + margin
    elif (
        y_scale is None
        and domain_values
        and kind == "line"
        and policy.get("show_value_labels")
    ):
        minimum, maximum = min(domain_values), max(domain_values)
        margin = max(
            (maximum - minimum) * 0.2, max(abs(minimum), abs(maximum)) * 0.005, 0.25
        )
        minimum, maximum = minimum - margin, maximum + margin
        if all(value >= 0 for value in domain_values):
            minimum = max(0, minimum)
    if y_scale is None and minimum == maximum:
        maximum = minimum + 1
    require(minimum < maximum, "INVALID_CONTENT", 422)
    y_tick_style = policy.get("y_tick_style", label_style)
    value_style = policy.get("value_style", {})
    y_tick_font = _font(y_tick_style)
    value_font, value_size = _font(value_style)
    if axis and margins is None:
        left = max(
            left,
            max(stringWidth(axis_tick_label(tick), *y_tick_font) for tick in axis.ticks)
            + 8,
        )
        require(
            right - left >= MINIMUM_PLOT_WIDTH_PT,
            "INVALID_CONTENT",
            422,
            "축 레이블을 표시할 폭이 부족합니다.",
        )
    require(
        not y_scale or all(minimum <= value <= maximum for value in domain_values),
        "INVALID_CONTENT",
        422,
    )
    tick_count = max(2, min(5, int((top - base) / 12) + 1))
    ticks = (
        axis.ticks
        if axis
        else [
            minimum + (maximum - minimum) * index / (tick_count - 1)
            for index in range(tick_count)
        ]
    )
    labels = (
        [axis_tick_label(tick) for tick in ticks] if axis else axis_tick_labels(ticks)
    )
    widest_y_tick = max(
        (stringWidth(label, *y_tick_font) for label in labels), default=0
    )
    min_left_margin = widest_y_tick + 5 if margins is not None else 0
    min_right_margin = 0
    if (
        margins is not None
        and points
        and kind == "line"
        and line_point_inset is not None
    ):
        first_width = stringWidth(x_tick_label(points[0]), x_tick_font, x_tick_size)
        last_width = stringWidth(x_tick_label(points[-1]), x_tick_font, x_tick_size)
        min_left_margin = max(
            min_left_margin,
            first_width / 2 - line_point_inset + PLOT_TEXT_INK_MARGIN_PT,
        )
        min_right_margin = max(
            min_right_margin,
            last_width / 2 - line_point_inset + PLOT_TEXT_INK_MARGIN_PT,
        )
    if margins is not None and points and kind == "bar" and bar_width_ratio is not None:
        category_slot = (right - left) / len(points)
        first_width = stringWidth(x_tick_label(points[0]), x_tick_font, x_tick_size)
        last_width = stringWidth(x_tick_label(points[-1]), x_tick_font, x_tick_size)
        min_left_margin = max(
            min_left_margin,
            first_width / 2 - category_slot / 2 + PLOT_TEXT_INK_MARGIN_PT,
        )
        min_right_margin = max(
            min_right_margin,
            last_width / 2 - category_slot / 2 + PLOT_TEXT_INK_MARGIN_PT,
        )
    if policy.get("y_label_position") == "left-vertical":
        offset = policy.get("y_label_offset_pt", 12)
        _, title_descent = getAscentDescent(axis_title_font, axis_title_size)
        min_left_margin = max(
            min_left_margin,
            widest_y_tick + 5 + offset - title_descent + AXIS_TITLE_TICK_GAP_PT,
        )
    if margins is not None and kind == "bubble":
        x_axis_layout = _bubble_axis_layout(
            points, policy.get("axis_contract", {}).get("x")
        )
        if x_axis_layout is not None:
            x_labels = x_axis_layout[4]
            x_tick_widths = [
                stringWidth(label, x_tick_font, x_tick_size) for label in x_labels
            ]
            min_left_margin = max(
                min_left_margin,
                x_tick_widths[0] / 2 + PLOT_EDGE_GAP_PT,
            )
            min_right_margin = x_tick_widths[-1] / 2 + PLOT_EDGE_GAP_PT
    if margins is not None:
        left, right, base, top = _plot_bounds(
            width,
            height,
            margins,
            min_left_margin_pt=min_left_margin,
            min_right_margin_pt=min_right_margin,
        )
        require(
            right - left >= MINIMUM_PLOT_WIDTH_PT,
            "INVALID_CONTENT",
            422,
            "축 눈금과 제목이 들어가도록 여백 또는 차트 크기를 조정해 주세요.",
        )
        if show_x_label:
            require(
                stringWidth(block["x_label"], axis_title_font, axis_title_size)
                <= right - left - 2,
                "INVALID_CONTENT",
                422,
                "X축 제목이 들어가도록 여백 또는 차트 크기를 조정해 주세요.",
            )
    elif policy.get("y_label_position") == "left-vertical":
        left = max(left, min_left_margin)
        require(
            right - left >= MINIMUM_PLOT_WIDTH_PT,
            "INVALID_CONTENT",
            422,
            "축 눈금과 제목이 들어가도록 여백 또는 차트 크기를 조정해 주세요.",
        )
    if line_point_inset is not None and len(points) > 1:
        require(
            right - left > 2 * line_point_inset,
            "INVALID_CONTENT",
            422,
            "선 데이터 점을 배치할 폭이 부족합니다.",
        )

    def coordinate(value: float) -> float:
        return base + (top - base) * (value - minimum) / (maximum - minimum)

    slot = (right - left) / len(points)

    def line_point_center(index: int) -> float:
        if line_point_inset is None:
            return left + slot * (index + 0.5)
        if len(points) == 1:
            return (left + right) / 2
        return (
            left
            + line_point_inset
            + index * (right - left - 2 * line_point_inset) / (len(points) - 1)
        )

    for band in policy.get("y_bands", ()):
        lower, upper = coordinate(float(band["min"])), coordinate(float(band["max"]))
        chart.add(
            Rect(
                left,
                lower,
                right - left,
                upper - lower,
                fillColor=colors.HexColor(band["color"]),
                strokeColor=None,
            )
        )

    observation_note_boxes = []
    missing_series_band_runs = []
    if missing_series_band is not None:
        centers = [line_point_center(index) for index in range(len(points))]
        boundaries = [
            left,
            *((first + second) / 2 for first, second in zip(centers, centers[1:])),
            right,
        ]
        missing_runs = []
        run_start = None
        for index, point in enumerate(points):
            values = point.get("ys", ())
            is_missing = (
                missing_series_index >= len(values)
                or values[missing_series_index] is None
            )
            if is_missing:
                if run_start is None:
                    run_start = index
                continue
            if run_start is not None:
                missing_runs.append((run_start, index))
                run_start = None
        if run_start is not None:
            missing_runs.append((run_start, len(points)))

        band_fill = colors.HexColor(missing_series_band["fill_color"])
        for run_start, run_end in missing_runs:
            band_left, band_right = boundaries[run_start], boundaries[run_end]
            chart.add(
                Rect(
                    band_left,
                    base,
                    band_right - band_left,
                    top - base,
                    fillColor=band_fill,
                    strokeColor=None,
                )
            )
            missing_series_band_runs.append((band_left, band_right))

    if kind in {"line", "bar", "stacked_bar"} and partial_observation_style is not None:
        centers = [line_point_center(index) for index in range(len(points))]
        boundaries = [
            left,
            *((first + second) / 2 for first, second in zip(centers, centers[1:])),
            right,
        ]
        partial_fill = colors.HexColor(partial_observation_style["background"])
        if observation_notes:
            partial_runs = []
            run_start = None
            for index, point in enumerate(points):
                if point.get("observation_state") == "partial":
                    if run_start is None:
                        run_start = index
                    continue
                if run_start is not None:
                    partial_runs.append((run_start, index))
                    run_start = None
            if run_start is not None:
                partial_runs.append((run_start, len(points)))
        else:
            partial_runs = [
                (index, index + 1)
                for index, point in enumerate(points)
                if point.get("observation_state") == "partial"
            ]
        note_font, note_size = _font(partial_observation_style, 8)
        for run_start, run_end in partial_runs:
            band_left, band_right = boundaries[run_start], boundaries[run_end]
            band_top = top + observation_note_space
            chart.add(
                Rect(
                    band_left,
                    base,
                    band_right - band_left,
                    band_top - base,
                    fillColor=partial_fill,
                    strokeColor=None,
                )
            )
            notes_in_run = [
                point["observation_note"]
                for point in points[run_start:run_end]
                if isinstance(point.get("observation_note"), str)
                and point["observation_note"].strip()
            ]
            require(len(notes_in_run) <= 1, "INVALID_CONTENT", 422)
            if notes_in_run:
                note = notes_in_run[0]
                center = (band_left + band_right) / 2
                origin_box = _glyph_text_box(
                    center,
                    0,
                    note,
                    note_font,
                    note_size,
                    anchor="middle",
                )
                baseline = band_top - 2 - origin_box[3]
                note_box = _glyph_text_box(
                    center,
                    baseline,
                    note,
                    note_font,
                    note_size,
                    anchor="middle",
                )
                require(
                    band_left <= note_box[0]
                    and note_box[2] <= band_right
                    and 0 <= note_box[1]
                    and note_box[3] <= chart.height,
                    "INVALID_CONTENT",
                    422,
                    "부분 관측 메모가 관측 구간 안에 표시되도록 차트 폭을 조정해 주세요.",
                )
                chart.add(
                    _text(
                        center,
                        baseline,
                        note,
                        anchor="middle",
                        style=partial_observation_style,
                    )
                )
                observation_note_boxes.append(note_box)

    axis_text_boxes = list(observation_note_boxes)
    axis_line_obstacles = []
    for tick, label in zip(ticks, labels):
        value = float(tick)
        y = coordinate(value)
        tick_x = left - 5
        tick_y = y - 2 * vertical_scale
        grid_line = Line(left, y, right, y, strokeColor=AXIS)
        chart.add(grid_line)
        axis_line_obstacles.extend(_line_obstacles(grid_line))
        chart.add(
            _text(
                tick_x,
                tick_y,
                label,
                anchor="end",
                size=7,
                style=y_tick_style,
            )
        )
        axis_text_boxes.append(
            _glyph_text_box(
                tick_x,
                tick_y,
                label,
                y_tick_font[0],
                y_tick_font[1],
                anchor="end",
            )
        )
    if priority_rule := policy.get("x_tick_priority_rule_style"):
        for index, point in enumerate(points):
            if index and point.get("x_tick_priority") is True:
                x = (line_point_center(index - 1) + line_point_center(index)) / 2
                rule = Line(
                    x,
                    base,
                    x,
                    top,
                    strokeColor=colors.HexColor(
                        priority_rule.get(
                            "border_color", priority_rule.get("foreground", "#B2C5D8")
                        )
                    ),
                    strokeWidth=priority_rule.get("border_width_pt", 0.8),
                    strokeDashArray={
                        "solid": None,
                        "dashed": [3, 2],
                        "dotted": [1, 2],
                    }.get(priority_rule.get("border_style", "dotted")),
                )
                chart.add(rule)
                axis_line_obstacles.extend(_line_obstacles(rule))
    for reference in references:
        style = reference.get("style", {})
        y = coordinate(float(reference["value"]))
        color = colors.HexColor(
            style.get("foreground", "#C46B2D" if sized_bubble else "#91ACBF")
        )
        rule = Line(
            left,
            y,
            right,
            y,
            strokeColor=color,
            strokeWidth=style.get("border_width_pt", 1.2 if sized_bubble else 0.6),
            strokeDashArray={"solid": None, "dashed": [3, 2], "dotted": [1, 2]}[
                style.get("border_style", "dashed")
            ],
        )
        chart.add(rule)
        axis_line_obstacles.extend(_line_obstacles(rule))
        if label := reference.get("label"):
            size = style.get("font_size_pt", 7)
            font = "NotoSansKRBold" if style.get("bold") else "NotoSansKR"
            x, baseline = right - 2, min(y + 2, top - size - 2)
            if label in legend_positions:
                x, baseline = legend_positions[label], legend_baseline
                end = x - stringWidth(label, font, size) - 3
                chart.add(
                    Line(
                        end - 12,
                        baseline + 3,
                        end,
                        baseline + 3,
                        strokeColor=color,
                        strokeWidth=rule.strokeWidth,
                        strokeDashArray=rule.strokeDashArray,
                    )
                )
            chart.add(
                String(
                    x,
                    baseline,
                    label,
                    textAnchor="end",
                    fontName=font,
                    fontSize=size,
                    fillColor=color,
                )
            )
            axis_text_boxes.append(
                _glyph_text_box(
                    x,
                    baseline,
                    label,
                    font,
                    size,
                    anchor="end",
                )
            )
    if kind == "waterfall":
        zero_line = Line(left, coordinate(0), right, coordinate(0), strokeColor=TEXT)
        chart.add(zero_line)
        _waterfall(
            chart,
            points,
            left,
            slot,
            coordinate,
            tick_baseline,
            palette,
            axis_text_boxes,
            [*axis_line_obstacles, *_line_obstacles(zero_line)],
            policy,
        )
        if show_x_label:
            chart.add(
                _text(
                    (left + right) / 2,
                    caption_baseline,
                    block["x_label"],
                    anchor="middle",
                )
            )
        _y_label(chart, block, policy, left, height)
        return chart
    positions = (
        _bubble_positions(
            chart,
            points,
            left if margins is not None else left + 12,
            right if margins is not None else right - 12,
            base,
            top,
            tick_baseline,
            policy.get("axis_contract", {}).get("x"),
            x_tick_style,
            strict_layout=margins is not None or "x_tick_style" in policy,
        )
        if kind == "bubble"
        else []
    )
    if kind == "bubble" and scatter_lines and positions:
        x_axis_layout = _bubble_axis_layout(
            points, policy.get("axis_contract", {}).get("x")
        )
        if x_axis_layout is not None:
            x_min, x_max = x_axis_layout[:2]
            plot_left = left if margins is not None else left + 12
            plot_right = right if margins is not None else right - 12
            for start, end, style in _scatter_overlay_segments(
                points,
                list(scatter_lines),
                (x_min, x_max),
                (minimum, maximum),
            ):
                line = Line(
                    plot_left
                    + (start[0] - x_min) * (plot_right - plot_left) / (x_max - x_min),
                    coordinate(start[1]),
                    plot_left
                    + (end[0] - x_min) * (plot_right - plot_left) / (x_max - x_min),
                    coordinate(end[1]),
                    strokeColor=colors.HexColor(style["foreground"]),
                    strokeWidth=style["border_width_pt"],
                    strokeDashArray={"solid": None, "dashed": [4, 3], "dotted": [1, 2]}[
                        style["border_style"]
                    ],
                )
                chart.add(line)
                axis_line_obstacles.extend(_line_obstacles(line))

    def point_center(index: int) -> float:
        center = left + slot * (index + 0.5)
        if line_point_inset is not None:
            center = (
                (left + right) / 2
                if len(points) == 1
                else left
                + line_point_inset
                + index * (right - left - 2 * line_point_inset) / (len(points) - 1)
            )
        return positions[index] if positions else center

    columns = block["series_labels"]
    line_obstacles = list(axis_line_obstacles)
    if kind == "line":
        for series in range(len(columns)):
            previous = None
            for point_index, point in enumerate(points):
                raw = point["ys"][series]
                if raw is None:
                    previous = None
                    continue
                current = (
                    point_center(point_index),
                    coordinate(float(raw)),
                )
                if previous is not None:
                    line_style = _line_segment_style(policy, series, point)
                    line_obstacles.extend(
                        _visible_strokes(
                            previous,
                            current,
                            1.5,
                            {"dashed": [4, 3], "dotted": [1, 2]}.get(line_style),
                        )
                    )
                previous = current

    interval_marker_boxes = []
    if kind == "interval":
        for index, point in enumerate(points):
            if len(point["ys"]) < 2 or point["ys"][0] is None or point["ys"][1] is None:
                continue
            center = point_center(index)
            lower_y, upper_y = map(coordinate, map(float, point["ys"][:2]))
            line_obstacles.extend(
                _visible_strokes((center, lower_y), (center, upper_y), 2)
            )
            for bound_y in (lower_y, upper_y):
                line_obstacles.extend(
                    _visible_strokes((center - 4, bound_y), (center + 4, bound_y), 1)
                )
            if len(point["ys"]) > 2 and point["ys"][2] is not None:
                marker_y = coordinate(float(point["ys"][2]))
                marker_radius = 3
                interval_marker_boxes.append(
                    (
                        center - marker_radius,
                        marker_y - marker_radius,
                        center + marker_radius,
                        marker_y + marker_radius,
                    )
                )

    series_maxima = [
        max(
            (
                float(point["ys"][index])
                for point in points
                if point["ys"][index] is not None
            ),
            default=None,
        )
        for index in range(len(columns))
    ]
    first_maximum_indices = [
        next(
            (
                point_index
                for point_index, point in enumerate(points)
                if point["ys"][series] is not None
                and float(point["ys"][series]) == maximum
            ),
            None,
        )
        if maximum is not None
        else None
        for series, maximum in enumerate(series_maxima)
    ]
    first_positive_maxima = [
        index if maximum is not None and maximum > 0 else None
        for index, maximum in zip(first_maximum_indices, series_maxima)
    ]
    point_markers = policy.get("point_markers", {})

    def selected_marker(point_index: int, series_index: int) -> dict | None:
        marker = point_markers.get(points[point_index]["id"])
        return marker if marker and marker["series_index"] == series_index else None

    def line_marker_radius(point_index: int, series_index: int) -> float:
        if marker := selected_marker(point_index, series_index):
            return float(marker["radius_pt"])
        if (
            policy.get("peak_marker")
            and point_index == first_maximum_indices[series_index]
        ):
            return float(policy["peak_marker"]["radius_pt"])
        return float(policy.get("point_radius_pt", 2))

    max_bubble_size = max(
        (abs(_axis_value(point.get("size")) or 0) for point in points), default=0
    )
    max_radius = 7 if sized_bubble else 16
    bubble_scale = min(1, max_radius / sqrt(max_bubble_size)) if max_bubble_size else 1
    bubbles = []
    bubble_coordinates = []
    data_value_boxes = list(observation_note_boxes)
    last = [None for _ in columns]
    bar_width = (
        slot * bar_width_ratio / max(1, len(columns))
        if bar_width_ratio is not None
        else min(20, slot * 0.65 / max(1, len(columns)))
    )
    widest_label = (
        max(
            stringWidth(x_tick_label(point), x_tick_font, x_tick_size)
            for point in points
        )
        + 6
    )
    tick_capacity = max(1, int((right - left) / widest_label))
    tick_step = max(1, (len(points) + tick_capacity - 1) // tick_capacity)
    calendar_tick_indexes = None
    if calendar_tick_days is not None:
        calendar_tick_indexes = {0, len(points) - 1} if points else set()
        calendar_tick_indexes.update(
            index
            for index, current_date in enumerate(calendar_dates)
            if current_date.day % calendar_tick_days == 0
        )
    elif calendar_tick_months is not None:
        calendar_tick_indexes = {0, len(points) - 1} if points else set()
        seen_months = set()
        for index, current_date in enumerate(calendar_month_dates):
            month_bucket = (current_date.year, current_date.month)
            if month_bucket in seen_months:
                continue
            seen_months.add(month_bucket)
            if (current_date.month - 1) % calendar_tick_months == 0:
                calendar_tick_indexes.add(index)

    if calendar_tick_indexes is not None:
        candidate_tick_indexes = set(calendar_tick_indexes)
    elif x_tick_stride is not None:
        candidate_tick_indexes = set(range(0, len(points), x_tick_stride))
        if points:
            candidate_tick_indexes.add(len(points) - 1)
    else:
        candidate_tick_indexes = set(range(0, len(points), tick_step))
    partial_tick_indexes = {
        index
        for index, point in enumerate(points)
        if point.get("observation_state") == "partial"
    }
    priority_tick_indexes = {
        index
        for index, point in enumerate(points)
        if point.get("x_tick_priority") is True
    }
    protected_tick_indexes = priority_tick_indexes | (
        {0, len(points) - 1} | partial_tick_indexes
        if x_tick_stride is not None and points
        else set()
    )
    visible_tick_indexes = (
        candidate_tick_indexes | partial_tick_indexes | priority_tick_indexes
    )
    for partial_index in partial_tick_indexes:
        partial_center = line_point_center(partial_index)
        partial_width = stringWidth(
            x_tick_label(points[partial_index]), x_tick_font, x_tick_size
        )
        for index in candidate_tick_indexes - partial_tick_indexes:
            center = line_point_center(index)
            tick_width = stringWidth(
                x_tick_label(points[index]), x_tick_font, x_tick_size
            )
            if (
                abs(center - partial_center) < (tick_width + partial_width) / 2 + 2
                and index not in protected_tick_indexes
            ):
                visible_tick_indexes.discard(index)

    for index, point in enumerate(points):
        show_x_tick = show_x_tick_labels and index in visible_tick_indexes
        if show_x_tick and not positions:
            axis_text_boxes.append(
                _glyph_text_box(
                    point_center(index),
                    tick_baseline,
                    x_tick_label(point),
                    x_tick_font,
                    x_tick_size,
                    anchor="middle",
                )
            )

    data_mark_boxes = []
    has_explicit_line_labels = kind == "line" and any(
        "label" in point and point["label"] is not None for point in points
    )
    has_explicit_bar_labels = kind == "bar" and any(
        "label" in point and point["label"] is not None for point in points
    )
    if (policy.get("show_value_labels") or has_explicit_line_labels) and kind == "line":
        for index, point in enumerate(points):
            center = point_center(index)
            for series_index, raw in enumerate(point["ys"]):
                if raw is None:
                    if not show_missing:
                        continue
                    marker_y, radius = base + 4, 2
                else:
                    marker_y, radius = (
                        coordinate(float(raw)),
                        line_marker_radius(index, series_index),
                    )
                gap = radius + (0.4 if raw is None else 0.5)
                data_mark_boxes.append(
                    (
                        center - gap,
                        marker_y - gap,
                        center + gap,
                        marker_y + gap,
                    )
                )

    value_labels = []
    value_leaders = []
    selected_marker_shapes = []
    if (policy.get("show_value_labels") or has_explicit_bar_labels) and kind == "bar":
        baseline = coordinate(0)
        explicit_bar_width = bar_width_ratio is not None
        for index, point in enumerate(points):
            center = point_center(index)
            for series, raw in enumerate(point["ys"]):
                if raw is None:
                    continue
                bar_x = (
                    center - bar_width * len(columns) / 2 + series * bar_width
                    if explicit_bar_width
                    else center + bar_width * (series - len(columns) / 2)
                )
                painted_width = bar_width if explicit_bar_width else bar_width * 0.9
                value_y = coordinate(float(raw))
                data_mark_boxes.append(
                    (
                        bar_x,
                        min(baseline, value_y),
                        bar_x + painted_width,
                        max(baseline, value_y),
                    )
                )

    x_tick_nodes: list[String] = []
    for index, point in enumerate(points):
        center = point_center(index)
        show_x_tick = show_x_tick_labels and index in visible_tick_indexes
        if not positions and show_x_tick:
            tick_node = _text(
                center,
                tick_baseline,
                x_tick_label(point),
                anchor="middle",
                size=7,
                style=x_tick_label_style,
            )
            chart.add(tick_node)
            x_tick_nodes.append(tick_node)
        if kind == "interval":
            _interval(chart, center, point["ys"], coordinate, palette)
            if "label" in point:
                point_label = point["label"]
                require(
                    point_label is None or isinstance(point_label, str),
                    "INVALID_CONTENT",
                    422,
                )
                marker_value = point["ys"][2] if len(point["ys"]) > 2 else None
                if point_label is not None and marker_value is not None:
                    marker_x = center
                    marker_y = coordinate(float(marker_value))
                    marker_radius = 3
                    label_width = stringWidth(point_label, value_font, value_size)
                    label_x, label_y, label_box = _resolve_axis_value_label_position(
                        chart,
                        point_label,
                        marker_x + marker_radius + label_width / 2 + 3,
                        [
                            marker_y - value_size * 0.4,
                            *(
                                marker_y - value_size * 0.4 + offset
                                for offset in (8, -10, 16, -18, 26, -30, 36)
                            ),
                        ],
                        value_font,
                        value_size,
                        (
                            marker_x - marker_radius,
                            marker_y - marker_radius,
                            marker_x + marker_radius,
                            marker_y + marker_radius,
                        ),
                        height,
                        [
                            *axis_text_boxes,
                            *interval_marker_boxes,
                            *data_mark_boxes,
                            *data_value_boxes,
                        ],
                        line_obstacles,
                    )
                    leader = _value_label_leader(
                        marker_x, marker_y, marker_radius, label_box, _color(1, palette)
                    )
                    if leader is not None:
                        value_leaders.append(leader)
                    label_node = _text(
                        label_x,
                        label_y,
                        point_label,
                        anchor="middle",
                        size=value_size,
                        style=value_style,
                    )
                    if "foreground" not in value_style:
                        label_node.fillColor = _color(1, palette)
                    value_labels.append(label_node)
                    data_value_boxes.append(label_box)
            continue
        if kind == "stacked_bar":
            width_per_stack = min(28, slot * 0.72)
            for series, start, end in bands[index]:
                line_start, line_end = coordinate(start), coordinate(end)
                chart.add(
                    Rect(
                        center - width_per_stack / 2,
                        min(line_start, line_end),
                        width_per_stack,
                        abs(line_end - line_start),
                        fillColor=partial_mark_color(point, _color(series, palette)),
                        strokeColor=None,
                        **partial_mark_style(point),
                    )
                )
            continue
        for series, raw in enumerate(point["ys"]):
            if raw is None:
                last[series] = None
                if show_missing:
                    marker_y, radius = base + 4, 2
                    for direction in (-1, 1):
                        chart.add(
                            Line(
                                center - radius,
                                marker_y - direction * radius,
                                center + radius,
                                marker_y + direction * radius,
                                strokeColor=AXIS,
                                strokeWidth=0.8,
                            )
                        )
                continue
            y = coordinate(float(raw))
            color = (
                colors.HexColor(point_colors[point["id"]])
                if point["id"] in point_colors
                else colors.HexColor(category_colors[str(point.get("series"))])
                if kind == "bubble" and str(point.get("series")) in category_colors
                else _color(series, palette)
            )
            if (
                kind == "bar"
                and policy.get("highlight_max_color")
                and float(raw) == series_maxima[series]
                and (
                    policy.get("highlight_max_policy") != "first_positive"
                    or index == first_positive_maxima[series]
                )
            ):
                color = colors.HexColor(policy["highlight_max_color"])
            if (
                kind == "bubble"
                and not selected_bubbles
                and references
                and policy.get("reference_above_color")
                and float(raw) >= float(references[0]["value"])
            ):
                color = colors.HexColor(policy["reference_above_color"])
            if kind == "line" and policy.get("point_bands"):
                for band_index, band in enumerate(policy["point_bands"]):
                    if band["min"] <= float(raw) < band["max"] or (
                        band_index == len(policy["point_bands"]) - 1
                        and float(raw) == band["max"]
                    ):
                        color = colors.HexColor(band["color"])
                        break
            if kind == "bar":
                explicit_bar_width = bar_width_ratio is not None
                x = (
                    center - bar_width * len(columns) / 2 + series * bar_width
                    if explicit_bar_width
                    else center + bar_width * (series - len(columns) / 2)
                )
                bar_painted_width = bar_width if explicit_bar_width else bar_width * 0.9
                baseline = coordinate(0)
                chart.add(
                    Rect(
                        x,
                        min(baseline, y),
                        bar_painted_width,
                        abs(y - baseline),
                        fillColor=partial_mark_color(point, color),
                        strokeColor=None,
                        **partial_mark_style(point),
                    )
                )
                if policy.get("show_value_labels") or has_explicit_bar_labels:
                    explicit_label = "label" in point
                    point_label = point.get("label")
                    require(
                        not explicit_label
                        or point_label is None
                        or isinstance(point_label, str),
                        "INVALID_CONTENT",
                        422,
                    )
                    show_label = (
                        point_label is not None
                        if explicit_label
                        else policy.get("show_value_labels")
                    )
                    if not show_label:
                        continue
                    label = (
                        point_label
                        if explicit_label
                        else format_numeric_value(
                            raw,
                            thousands_separator=True,
                            fixed_decimals=policy.get("value_fixed_decimals"),
                        )
                        + policy.get("value_suffix", "")
                    )
                    label_x = x + bar_painted_width / 2
                    default_label_y = min(top + 2, max(baseline, y) + 3)
                    baseline_candidates = [default_label_y]
                    baseline_candidates.extend(
                        min(top + 2, max(base, default_label_y + offset))
                        for offset in (10, -10, 20, -20, 30, -30)
                    )
                    mark_box = (
                        x,
                        min(baseline, y),
                        x + bar_painted_width,
                        max(baseline, y),
                    )
                    label_x, label_y, label_box = _resolve_axis_value_label_position(
                        chart,
                        label,
                        label_x,
                        baseline_candidates,
                        value_font,
                        value_size,
                        mark_box,
                        height,
                        [*axis_text_boxes, *data_mark_boxes, *data_value_boxes],
                        line_obstacles,
                    )
                    leader = _value_label_leader(
                        x + bar_painted_width / 2,
                        max(baseline, y),
                        0,
                        label_box,
                        color,
                    )
                    if leader is not None:
                        value_leaders.append(leader)
                    label_node = _text(
                        label_x,
                        label_y,
                        label,
                        anchor="middle",
                        size=7,
                        style=value_style,
                    )
                    if explicit_label and "foreground" not in value_style:
                        label_node.fillColor = color
                    value_labels.append(label_node)
                    data_value_boxes.append(label_box)
            elif kind == "bubble":
                size = _axis_value(point["size"]) or 0
                require(not original_size_scale or size >= 0, "INVALID_CONTENT", 422)
                radius = (
                    min(12, max(1.8, sqrt(size) * 0.62))
                    if original_size_scale
                    else max(3, sqrt(abs(size)) * bubble_scale)
                )
                chart.add(Circle(center, y, radius, fillColor=color, strokeColor=None))
                if sized_bubble:
                    label = str(point.get("series") or "")
                    if selected_bubbles and point["id"] not in point_colors:
                        label = ""
                    bubbles.append((center, y, radius, label, color))
                    bubble_coordinates.append(
                        (
                            format_numeric_value(point["x"], fixed_decimals=2)
                            + x_value_suffix
                            if _axis_value(point["x"]) is not None
                            else str(point["x"]),
                            format_numeric_value(
                                raw, fixed_decimals=policy.get("value_fixed_decimals")
                            )
                            + policy.get("value_suffix", ""),
                            str(point["x"]),
                            str(raw),
                        )
                        if label
                        else None
                    )
                elif point.get("series") and not category_colors:
                    chart.add(
                        _text(center + radius + 2, y + 2, str(point["series"]), size=7)
                    )
            else:
                if last[series] is not None:
                    x_prev, y_prev = last[series]
                    line_style = _line_segment_style(policy, series, point)
                    chart.add(
                        Line(
                            x_prev,
                            y_prev,
                            center,
                            y,
                            strokeColor=partial_mark_color(
                                point,
                                _color(series, palette)
                                if policy.get("point_bands")
                                else color,
                            ),
                            strokeWidth=1.5,
                            strokeDashArray={
                                "dashed": [4, 3],
                                "dotted": [1, 2],
                            }.get(line_style),
                            **partial_mark_style(point, stroke_only=True),
                        )
                    )
                add_marker = (
                    selected_marker_shapes.append
                    if selected_marker(index, series)
                    else chart.add
                )
                add_marker(
                    Circle(
                        center,
                        y,
                        line_marker_radius(index, series),
                        fillColor=partial_mark_color(
                            point,
                            colors.HexColor(selected_marker(index, series)["color"])
                            if selected_marker(index, series)
                            else colors.HexColor(policy["peak_marker"]["color"])
                            if policy.get("peak_marker")
                            and index == first_maximum_indices[series]
                            else color,
                        ),
                        strokeColor=partial_mark_color(
                            point,
                            None
                            if selected_marker(index, series)
                            or (
                                policy.get("peak_marker")
                                and index == first_maximum_indices[series]
                            )
                            else color,
                        ),
                        **partial_mark_style(point),
                    )
                )
                if kind == "line":
                    explicit_label = "label" in point
                    point_label = point.get("label")
                    require(
                        not explicit_label
                        or point_label is None
                        or isinstance(point_label, str),
                        "INVALID_CONTENT",
                        422,
                    )
                    show_label = (
                        point_label is not None
                        if explicit_label
                        else policy.get("show_value_labels")
                        and (
                            "value_label_series" not in policy
                            or series in policy["value_label_series"]
                        )
                    )
                else:
                    show_label = False
                    point_label = None
                    explicit_label = False
                if show_label:
                    label = (
                        point_label
                        if explicit_label
                        else format_numeric_value(
                            raw,
                            fixed_decimals=policy.get("value_fixed_decimals"),
                            thousands_separator=policy.get(
                                "value_thousands_separator", False
                            ),
                        )
                        + policy.get("value_suffix", "")
                    )
                    offsets = (
                        (5, -11, 15, -21, 25, -31)
                        if series % 2 == 0
                        else (-11, 5, -21, 15, -31, 25)
                    )
                    baseline_candidates = [
                        min(top + 2, max(base, y + offset)) for offset in offsets
                    ]
                    point_radius = line_marker_radius(index, series)
                    mark_padding = point_radius + 0.5
                    mark_box = (
                        center - mark_padding,
                        y - mark_padding,
                        center + mark_padding,
                        y + mark_padding,
                    )
                    label_x, label_y, label_box = _resolve_axis_value_label_position(
                        chart,
                        label,
                        center,
                        baseline_candidates,
                        value_font,
                        value_size,
                        mark_box,
                        height,
                        [*axis_text_boxes, *data_mark_boxes, *data_value_boxes],
                        line_obstacles,
                    )
                    leader = _value_label_leader(
                        center, y, point_radius, label_box, color
                    )
                    if leader is not None:
                        value_leaders.append(leader)
                    text = _text(
                        label_x,
                        label_y,
                        label,
                        anchor="middle",
                        size=7,
                        style=value_style,
                    )
                    if "foreground" not in value_style:
                        text.fillColor = color
                    value_labels.append(text)
                    data_value_boxes.append(label_box)
                last[series] = (center, y)
    if sized_bubble:
        _label_bubbles(
            chart,
            bubbles,
            left,
            right,
            base,
            top,
            selected_only=selected_bubbles,
            coordinates=bubble_coordinates,
            reference_lines=tuple(coordinate(value) for value in reference_values),
            label_style=label_style,
        )
    if show_legend:
        if bottom_legend:
            if kind == "line":
                _line_legend(chart, columns, legend_baseline, policy)
            else:
                _scatter_legend(
                    chart,
                    category_colors,
                    policy.get("category_labels", {}),
                    list(scatter_lines),
                    legend_baseline,
                )
        elif top_right_legend:
            minimum_legend_left = 46.0
            if top_label:
                minimum_legend_left = max(
                    minimum_legend_left,
                    2
                    + stringWidth(block["y_label"], axis_title_font, axis_title_size)
                    + 4,
                )
            if kind == "line":
                _line_legend(
                    chart,
                    columns,
                    legend_baseline,
                    policy,
                    right_edge=right,
                    minimum_left=minimum_legend_left,
                    plot_top=top,
                )
            else:
                _legend(
                    chart,
                    columns,
                    legend_baseline,
                    palette,
                    style=policy.get("legend_style"),
                    right_edge=right,
                    swatch=policy.get("legend_swatch"),
                )
        elif kind == "bubble" and category_colors:
            category_labels = policy.get("category_labels", {})
            _legend(
                chart,
                [category_labels.get(key, key) for key in category_colors],
                legend_baseline,
                list(category_colors.values()),
            )
        elif kind == "line" and (
            policy.get("point_marker_legend") or "line_legend_style" in policy
        ):
            _line_legend(
                chart,
                columns,
                legend_baseline,
                policy,
                minimum_left=policy.get("caption_inset_pt", 46),
            )
        else:
            _legend(chart, columns, legend_baseline, palette)
    bottom_caption_nodes: list[String] = []
    if show_x_label:
        x_axis_title = _text(
            (left + right) / 2,
            caption_baseline,
            block["x_label"],
            anchor="middle",
            size=axis_title_size,
            style=axis_title_style,
        )
        chart.add(x_axis_title)
        bottom_caption_nodes.append(x_axis_title)
    if kind == "bubble":
        _y_label(
            chart,
            block,
            {"y_label_position": "top-left", **policy},
            left,
            top - base if margins is not None else height,
            (base + top) / 2 if margins is not None else None,
        )
        if size_label := policy.get("size_label"):
            if not policy.get("show_size_note", True):
                size_label = None
        if size_label:
            chart.add(
                _text(right, height - 10, f"크기: {size_label}", anchor="end", size=7)
            )
    else:
        y_axis_caption = _y_label(
            chart,
            block,
            policy,
            left,
            height + observation_note_space,
            center_y=height / 2,
        )
        if y_axis_caption is not None:
            bottom_caption_nodes.append(y_axis_caption)
    missing_series_band_label_node = None
    missing_series_band_label_leader = None
    if (
        missing_series_band is not None
        and missing_series_band.get("label")
        and missing_series_band_runs
    ):
        band_left, band_right = max(
            missing_series_band_runs,
            key=lambda bounds: bounds[1] - bounds[0],
        )
        label = missing_series_band["label"]
        label_style = {
            "foreground": "#536B7E",
            **missing_series_band.get("label_style", {}),
        }
        label_font, label_size = _font(label_style, 8)
        origin_box = _glyph_text_box(0, 0, label, label_font, label_size)
        default_x = band_left + 9
        default_y = top - 4 - origin_box[3]
        default_box = _glyph_text_box(
            default_x, default_y, label, label_font, label_size
        )
        point_marker_boxes = []
        for index, point in enumerate(points):
            center = point_center(index)
            for value_index, raw in enumerate(point["ys"]):
                if raw is None:
                    if show_missing:
                        marker_y = base + 4
                        point_marker_boxes.append(
                            (center - 2, marker_y - 2, center + 2, marker_y + 2)
                        )
                    continue
                marker_y = coordinate(float(raw))
                marker_radius = (
                    line_marker_radius(index, value_index) if kind == "line" else 0
                )
                point_marker_boxes.append(
                    (
                        center - marker_radius,
                        marker_y - marker_radius,
                        center + marker_radius,
                        marker_y + marker_radius,
                    )
                )
        label_obstacles = [
            *axis_text_boxes,
            *data_mark_boxes,
            *data_value_boxes,
            *point_marker_boxes,
        ]
        default_fits_band = (
            default_box[0] >= band_left
            and default_box[2] <= band_right
            and default_box[1] >= base
            and default_box[3] <= top
        )
        default_is_clear = not any(
            _boxes_overlap(default_box, obstacle) for obstacle in label_obstacles
        ) and not any(
            _stroke_intersects_box(line, default_box) for line in line_obstacles
        )
        if default_fits_band and default_is_clear:
            label_x, label_y, label_box = default_x, default_y, default_box
        else:
            anchor_x, anchor_y = (band_left + band_right) / 2, top - 1
            plot_obstacles = [
                *label_obstacles,
                (0, 0, width, base),
            ]
            label_x, label_y, label_box = _resolve_value_label_position(
                label,
                anchor_x,
                [
                    top - 4 - origin_box[3] - offset
                    for offset in range(
                        0, max(1, int(top - base)), max(8, label_size + 2)
                    )
                ],
                label_font,
                label_size,
                (anchor_x - 0.5, anchor_y - 0.5, anchor_x + 0.5, anchor_y + 0.5),
                width,
                top,
                plot_obstacles,
                line_obstacles,
            )
            missing_series_band_label_leader = _value_label_leader(
                anchor_x,
                anchor_y,
                0,
                label_box,
                colors.HexColor(label_style["foreground"]),
            )
        missing_series_band_label_node = _text(
            label_x, label_y, label, style=label_style
        )
    for marker in selected_marker_shapes:
        chart.add(marker)
    for leader in value_leaders:
        chart.add(leader)
    for label in value_labels:
        chart.add(label)
    if missing_series_band_label_leader is not None:
        chart.add(missing_series_band_label_leader)
    if missing_series_band_label_node is not None:
        chart.add(missing_series_band_label_node)
    chart = _separate_overlapping_x_ticks(
        chart,
        x_tick_nodes,
        bottom_caption_nodes,
    )
    if spec := getattr(chart, "_bubble_pdf_spec", None):
        graph = deepcopy(chart)
        del graph.contents[spec["start"] : spec["end"]]
        graph.height = spec["graph_height"]
        del graph._bubble_pdf_spec
        chart._bubble_pdf_graph = graph
        chart._bubble_pdf_entries = spec["entries"]
    return chart
