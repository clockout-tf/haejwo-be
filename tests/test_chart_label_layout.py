"""Chart labels preserve declared policies and avoid collisions."""

from copy import deepcopy
from hashlib import sha256

import pytest
from reportlab.graphics import renderSVG
from reportlab.graphics.shapes import Circle, Group, Line, Rect, String
from reportlab.lib.colors import HexColor
from reportlab.pdfbase.pdfmetrics import getAscentDescent, stringWidth

from app.core.exceptions import AppError
from app.modules.report.flow_charts import (
    AXIS,
    PLOT_TEXT_INK_MARGIN_PT,
    _boxes_overlap,
    _glyph_text_box,
    _resolve_value_label_position,
    _text_box,
    _value_label_leader,
    draw,
)
from app.modules.report.flow_print_layout import (
    validate_profile,
    validate_row_cell_bindings,
)
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def _chart_policy_contract(chart_kind, policy):
    return (
        {"version": 1, "charts": {"chart": policy}},
        {
            "blocks": [
                {
                    "id": "chart",
                    "kind": "chart",
                    "chart_kind": chart_kind,
                    "y_fields": ["value"],
                }
            ]
        },
    )


def _chart_items(chart):
    items = []
    pending = list(chart.contents)
    while pending:
        item = pending.pop()
        items.append(item)
        if hasattr(item, "contents"):
            pending.extend(item.contents)
    return items


def chart_block(kind, points):
    return {
        "id": "chart",
        "kind": "chart",
        "chart_kind": kind,
        "style": {},
        "points": points,
        "series_labels": ["횟수"],
        "x_label": "시간",
        "y_label": "값",
    }


def test_bar_shows_every_observed_value_and_highlights_tied_peaks():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": str(i), "x": str(i), "ys": [value]}
        for i, value in enumerate(["0", "12", "12", None, "2"])
    ]
    chart = draw(
        chart_block("bar", points),
        450,
        {
            "show_value_labels": True,
            "value_suffix": "회",
            "highlight_max_color": "#007F83",
            "show_legend": False,
        },
    )
    labels = [item.text for item in chart.contents if isinstance(item, String)]
    assert [label for label in labels if label.endswith("회")] == [
        "0회",
        "12회",
        "12회",
        "2회",
    ]
    highlighted = [
        item
        for item in chart.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#007F83")
    ]
    assert len(highlighted) == 2


def test_bubble_colors_and_labels_only_bound_selected_rows():
    PdfRenderer(*pdf_font_paths())
    points = [
        {
            "id": str(i),
            "x": str(i),
            "ys": [str(80 + i)],
            "size": "25",
            "series": f"강의{i}",
        }
        for i in range(5)
    ]
    policy = {
        "size_label": "시작수",
        "palette": ["#AABBC0"],
        "point_colors": {"1": "#008878", "3": "#C65337"},
        "reference_above_color": "#C65337",
        "y_reference_lines": [{"value": 80, "label": "전체"}],
        "show_legend": False,
    }
    chart = draw(chart_block("bubble", points), 500, policy)
    labels = {item.text for item in chart.contents if isinstance(item, String)}
    assert {"강의1", "강의3"} <= labels
    assert not {"강의0", "강의2", "강의4"} & labels
    circles = [item for item in chart.contents if isinstance(item, Circle)]
    assert [circle.fillColor for circle in circles] == [
        HexColor("#AABBC0"),
        HexColor("#008878"),
        HexColor("#AABBC0"),
        HexColor("#C65337"),
        HexColor("#AABBC0"),
    ]
    assert len([item for item in chart.contents if isinstance(item, Line)]) >= 2
    empty = draw(chart_block("bubble", points), 500, {**policy, "point_colors": {}})
    assert not {f"강의{i}" for i in range(5)} & {
        item.text for item in empty.contents if isinstance(item, String)
    }


def test_composition_labels_fit_without_displacing_a_narrow_segment():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": str(i), "x": label, "ys": [value]}
        for i, (label, value) in enumerate([("wide", "999"), ("narrow", "1")])
    ]
    chart = draw(
        chart_block("composition", points),
        400,
        {
            "render_mode": "composition_bar",
            "show_value_labels": True,
            "value_suffix": "건",
            "show_legend": True,
        },
    )
    labels = [item.text for item in chart.contents if isinstance(item, String)]
    assert "999건" in labels
    assert "1건" not in labels
    assert any("narrow" in value and "1건" in value for value in labels)


@pytest.mark.parametrize(
    ("count_decimals", "expected"),
    [
        (None, "1,234.6원"),
        (0, "1,235원"),
        (2, "1,234.57원"),
        (8, "1,234.56500000원"),
    ],
)
def test_composition_count_precision_formats_segment_and_legend_independently(
    count_decimals, expected
):
    PdfRenderer(*pdf_font_paths())
    policy = {
        "render_mode": "composition_bar",
        "show_value_labels": True,
        "show_legend": True,
        "legend_columns": 1,
        "legend_detail": "two_line",
        "legend_value_order": "percent_first",
        "value_suffix": "원",
        "value_fixed_decimals": 1,
    }
    if count_decimals is not None:
        policy["count_fixed_decimals"] = count_decimals

    chart = draw(
        chart_block("composition", [{"id": "total", "x": "합계", "ys": ["1234.565"]}]),
        400,
        policy,
    )
    labels = [item.text for item in chart.contents if isinstance(item, String)]

    assert sum(expected in label for label in labels) == 2
    assert any("100.0%" in label for label in labels)


def test_composition_category_count_share_centers_two_front_labels_per_segment():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": "retained", "x": "2월에도 활동", "ys": ["864"]},
        {"id": "lost", "x": "2월 활동 기록 없음", "ys": ["1827"]},
    ]
    chart = draw(
        chart_block("composition", points),
        500,
        {
            "render_mode": "composition_bar",
            "segment_label_mode": "category_count_share",
            "height_pt": 61,
            "show_value_labels": True,
            "show_legend": True,
            "palette": ["#12847A", "#B5C6CD"],
            "value_suffix": "명",
            "count_fixed_decimals": 0,
            "value_fixed_decimals": 1,
            "label_style": {"font_size_pt": 9.5, "bold": True},
            "value_style": {
                "font_size_pt": 11.2,
                "bold": True,
                "foreground": "#17334A",
                "min_row_height_pt": 31.2,
                "column_width_pct": 97.16,
            },
        },
    )
    rectangles = [item for item in chart.contents if isinstance(item, Rect)]
    labels = {item.text: item for item in chart.contents if isinstance(item, String)}

    assert len(rectangles) == 2
    assert {
        "2월에도 활동 864명",
        "32.1%",
        "2월 활동 기록 없음 1,827명",
        "67.9%",
    } <= labels.keys()
    assert not any(label.text == "2월에도 활동" for label in labels.values())

    for rectangle, line1, line2, expected_color in zip(
        rectangles,
        ("2월에도 활동 864명", "2월 활동 기록 없음 1,827명"),
        ("32.1%", "67.9%"),
        ("#FFFFFF", "#17334A"),
        strict=True,
    ):
        first = labels[line1]
        second = labels[line2]
        first_box = _glyph_text_box(
            first.x,
            first.y,
            first.text,
            first.fontName,
            first.fontSize,
            anchor=first.textAnchor,
        )
        second_box = _glyph_text_box(
            second.x,
            second.y,
            second.text,
            second.fontName,
            second.fontSize,
            anchor=second.textAnchor,
        )
        pair = (
            min(first_box[0], second_box[0]),
            min(first_box[1], second_box[1]),
            max(first_box[2], second_box[2]),
            max(first_box[3], second_box[3]),
        )
        assert abs((pair[0] + pair[2]) / 2 - (rectangle.x + rectangle.width / 2)) < 0.01
        assert (
            abs((pair[1] + pair[3]) / 2 - (rectangle.y + rectangle.height / 2)) < 0.01
        )
        first_center_y = (first_box[1] + first_box[3]) / 2
        second_center_y = (second_box[1] + second_box[3]) / 2
        assert abs(first_center_y - second_center_y - 11.2) < 0.01
        assert first.fillColor.hexval() == HexColor(expected_color).hexval()
        assert second.fillColor.hexval() == first.fillColor.hexval()
        assert chart.contents.index(first) > chart.contents.index(rectangle)
        assert chart.contents.index(second) > chart.contents.index(rectangle)


def test_composition_category_count_share_sends_sliver_zero_and_missing_to_legend():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": "large", "x": "주요 대상", "ys": ["9999"]},
        {
            "id": "sliver",
            "x": "매우 긴 세부 범주명으로 내부 표시를 할 수 없는 구간",
            "ys": ["1"],
        },
        {"id": "zero", "x": "관측된 0명", "ys": ["0"]},
        {"id": "missing", "x": "자료 미관측", "ys": [None]},
    ]
    chart = draw(
        chart_block("composition", points),
        500,
        {
            "render_mode": "composition_bar",
            "segment_label_mode": "category_count_share",
            "height_pt": 61,
            "show_value_labels": True,
            "show_legend": False,
            "legend_columns": 1,
            "value_suffix": "명",
            "count_fixed_decimals": 0,
            "value_fixed_decimals": 1,
            "label_style": {"font_size_pt": 9.5, "bold": True},
            "value_style": {
                "font_size_pt": 11.2,
                "bold": True,
                "min_row_height_pt": 31.2,
                "column_width_pct": 97.16,
            },
        },
    )
    labels = [item.text for item in chart.contents if isinstance(item, String)]
    label_text = " ".join(labels)

    assert "주요 대상 9,999명" in labels
    assert "100.0%" in labels
    assert "주요 대상" not in labels
    assert "1명 · 0.0%" in label_text
    assert "0명 · 0.0%" in label_text
    assert "비율 미관측" not in label_text
    assert "매우 긴 세부 범주명으로 내부 표시를 할 수 없는 구간" in label_text
    assert "자료 미관측" in label_text


def test_composition_category_count_share_zero_total_keeps_unavailable_distinct():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": "zero", "x": "관측된 0명", "ys": ["0"]},
        {"id": "missing", "x": "자료 미관측", "ys": [None]},
    ]
    chart = draw(
        chart_block("composition", points),
        400,
        {
            "render_mode": "composition_bar",
            "segment_label_mode": "category_count_share",
            "show_value_labels": True,
            "show_legend": False,
            "value_suffix": "명",
            "count_fixed_decimals": 0,
        },
    )
    labels = [item.text for item in chart.contents if isinstance(item, String)]

    assert "0명 · 비율 미관측" in " ".join(labels)
    assert "미관측" in labels
    assert not any("%" in label for label in labels)


def test_composition_segment_label_profile_requires_mode_scope_and_palette_contract():
    profile, specification = _chart_policy_contract(
        "composition",
        {
            "render_mode": "composition_bar",
            "segment_label_mode": "category_count_share",
            "show_value_labels": True,
            "palette": ["#12847A", "#B5C6CD"],
        },
    )

    validate_profile(profile, specification)

    missing_value_labels = deepcopy(profile)
    missing_value_labels["charts"]["chart"]["show_value_labels"] = False
    with pytest.raises(AppError):
        validate_profile(missing_value_labels, specification)

    invalid_mode = deepcopy(profile)
    invalid_mode["charts"]["chart"]["segment_label_mode"] = "html"
    with pytest.raises(AppError):
        validate_profile(invalid_mode, specification)

    invalid_kind = deepcopy(specification)
    invalid_kind["blocks"][0]["chart_kind"] = "line"
    with pytest.raises(AppError):
        validate_profile(profile, invalid_kind)

    invalid_palette = deepcopy(profile)
    invalid_palette["charts"]["chart"]["palette"][0] = "green"
    with pytest.raises(AppError):
        validate_profile(invalid_palette, specification)


def test_line_value_labels_use_observed_range_and_preserve_two_series():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": "a", "x": "a", "ys": ["38.2", "38.4"]},
        {"id": "b", "x": "b", "ys": ["39.4", "38.8"]},
    ]
    block = {**chart_block("line", points), "series_labels": ["선택", "중앙"]}
    chart = draw(block, 450, {"show_value_labels": True, "show_legend": False})
    strings = [item.text for item in chart.contents if isinstance(item, String)]
    assert {"38.2", "38.4", "39.4", "38.8"} <= set(strings)
    first = next(
        item
        for item in chart.contents
        if isinstance(item, String)
        and item.text == "38.2"
        and item.textAnchor == "middle"
    )
    second = next(
        item
        for item in chart.contents
        if isinstance(item, String)
        and item.text == "38.4"
        and item.textAnchor == "middle"
    )
    assert abs(first.y - second.y) >= 9
    ticks = [
        item
        for item in chart.contents
        if isinstance(item, String) and item.textAnchor == "end" and item.x < 50
    ]
    assert ticks and all(float(item.text.replace(",", "")) > 30 for item in ticks)


def test_line_value_labels_keep_free_defaults_and_avoid_tick_and_marker_collisions():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": "first", "x": "01", "ys": ["5"]},
        {"id": "last", "x": "02", "ys": ["7"]},
    ]
    chart = draw(
        chart_block("line", points),
        450,
        {
            "height_pt": 120,
            "show_legend": False,
            "show_x_label": False,
            "show_value_labels": True,
            "value_fixed_decimals": 1,
            "plot_margins_pt": {"left": 40, "right": 12, "top": 12, "bottom": 23},
            "line_point_inset_pt": 0,
            "y_scale": {"min": 0, "max": 10},
        },
    )
    labels = {
        item.text: item
        for item in chart.contents
        if isinstance(item, String) and item.text in {"5.0", "7.0"}
    }
    markers = [item for item in chart.contents if isinstance(item, Circle)]
    assert set(labels) == {"5.0", "7.0"}
    assert len(markers) == 2

    text_boxes = {
        label: _glyph_text_box(
            item.x,
            item.y,
            item.text,
            item.fontName,
            item.fontSize,
            anchor=item.textAnchor,
        )
        for label, item in labels.items()
    }
    marker_boxes = [
        (
            marker.cx - marker.r - marker.strokeWidth / 2,
            marker.cy - marker.r - marker.strokeWidth / 2,
            marker.cx + marker.r + marker.strokeWidth / 2,
            marker.cy + marker.r + marker.strokeWidth / 2,
        )
        for marker in markers
    ]
    tick_and_other_text = [
        item
        for item in chart.contents
        if isinstance(item, String) and item.text not in labels
    ]
    text_boxes_for_obstacles = [
        _glyph_text_box(
            item.x,
            item.y,
            item.text,
            item.fontName,
            item.fontSize,
            anchor=item.textAnchor,
        )
        for item in tick_and_other_text
    ]
    for box in text_boxes.values():
        assert 0 <= box[0] < box[2] <= chart.width
        assert 0 <= box[1] < box[3] <= chart.height
        assert all(
            not (
                box[0] < obstacle[2]
                and box[2] > obstacle[0]
                and box[1] < obstacle[3]
                and box[3] > obstacle[1]
            )
            for obstacle in [*marker_boxes, *text_boxes_for_obstacles]
        )
    assert not (
        text_boxes["5.0"][0] < text_boxes["7.0"][2]
        and text_boxes["5.0"][2] > text_boxes["7.0"][0]
        and text_boxes["5.0"][1] < text_boxes["7.0"][3]
        and text_boxes["5.0"][3] > text_boxes["7.0"][1]
    )
    assert labels["5.0"].x == pytest.approx(markers[0].cx)
    assert labels["5.0"].y == pytest.approx(markers[0].cy + 5)
    assert labels["7.0"].x == pytest.approx(markers[1].cx)
    assert labels["7.0"].y == pytest.approx(markers[1].cy + 5)


def test_line_value_labels_keep_negative_large_values_and_move_long_edge_labels_inside():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": "first", "x": "first", "ys": ["-123456789.25"]},
        {"id": "last", "x": "last", "ys": ["987654321.75"]},
    ]
    suffix = " original unit with a deliberately long label"
    chart = draw(
        chart_block("line", points),
        350,
        {
            "height_pt": 149,
            "show_legend": False,
            "show_x_label": False,
            "show_value_labels": True,
            "value_fixed_decimals": 2,
            "value_suffix": suffix,
            "plot_margins_pt": {"left": 30, "right": 20, "top": 12, "bottom": 23},
            "line_point_inset_pt": 0,
            "y_scale": {"min": -1_000_000_000, "max": 1_000_000_000},
        },
    )
    expected = {"-123456789.25" + suffix, "987654321.75" + suffix}
    labels = [
        item
        for item in chart.contents
        if isinstance(item, String) and item.text in expected
    ]
    markers = [item for item in chart.contents if isinstance(item, Circle)]
    assert {item.text for item in labels} == expected
    assert len(markers) == 2
    boxes = [
        _text_box(
            item.x,
            item.y,
            item.text,
            item.fontName,
            item.fontSize,
            padding=PLOT_TEXT_INK_MARGIN_PT,
            anchor=item.textAnchor,
        )
        for item in labels
    ]
    assert all(0 <= left and right <= chart.width for left, _, right, _ in boxes)
    assert all(0 <= bottom and top <= chart.height for _, bottom, _, top in boxes)
    assert labels[0].x != pytest.approx(markers[0].cx)
    assert labels[1].x != pytest.approx(markers[1].cx)
    for index, box in enumerate(boxes):
        assert all(
            not (
                box[0] < other[2]
                and box[2] > other[0]
                and box[1] < other[3]
                and box[3] > other[1]
            )
            for other in boxes[index + 1 :]
        )
        assert all(
            not (
                box[0] < marker.cx + marker.r + PLOT_TEXT_INK_MARGIN_PT
                and box[2] > marker.cx - marker.r - PLOT_TEXT_INK_MARGIN_PT
                and box[1] < marker.cy + marker.r + PLOT_TEXT_INK_MARGIN_PT
                and box[3] > marker.cy - marker.r - PLOT_TEXT_INK_MARGIN_PT
            )
            for marker in markers
        )


def test_unresolved_data_label_collision_is_an_explicit_invalid_content_error():
    PdfRenderer(*pdf_font_paths())
    with pytest.raises(AppError) as error:
        _resolve_value_label_position(
            "값이 차트보다 긴 레이블",
            5,
            [5],
            "NotoSansKR",
            8,
            (4, 4, 6, 6),
            10,
            10,
            [],
        )
    assert error.value.info["code"] == "INVALID_CONTENT"
    assert "레이블" in error.value.info["message"]


def test_compact_axis_chart_grows_only_when_a_value_label_cannot_fit():
    PdfRenderer(*pdf_font_paths())
    block = chart_block(
        "line",
        [{"id": "peak", "x": "10시", "ys": ["1"]}],
    )
    block["x_label"] = ""
    block["y_label"] = ""
    compact_policy = {
        "height_pt": 74.975,
        "show_legend": False,
        "show_x_label": False,
        "show_value_labels": True,
        "value_fixed_decimals": 2,
        "value_suffix": "초",
        "value_style": {"font_size_pt": 8.5, "bold": True},
        "plot_margins_pt": {
            "left": 20.213,
            "right": 2.32,
            "top": 5.892,
            "bottom": 14.112,
        },
        "y_reference_lines": [{"value": 3}, {"value": 5}],
        "axis_contract": {
            "y": {"bounds": [0, 6], "target_intervals": 6},
        },
    }

    baseline_chart = draw(block, 505, {**compact_policy, "show_value_labels": False})
    labeled_chart = draw(block, 505, compact_policy)

    labels = [
        item
        for item in labeled_chart.contents
        if isinstance(item, String) and item.text == "1.00초"
    ]
    assert len(labels) == 1
    assert labeled_chart.height > baseline_chart.height
    assert [
        (item.x1, item.y1, item.x2, item.y2)
        for item in labeled_chart.contents
        if isinstance(item, Line) and item.strokeColor == AXIS
    ] == [
        (item.x1, item.y1, item.x2, item.y2)
        for item in baseline_chart.contents
        if isinstance(item, Line) and item.strokeColor == AXIS
    ]
    assert [
        (item.cx, item.cy, item.r)
        for item in labeled_chart.contents
        if isinstance(item, Circle)
    ] == [
        (item.cx, item.cy, item.r)
        for item in baseline_chart.contents
        if isinstance(item, Circle)
    ]
    assert labels[0].fontSize == 8.5
    label_box = _glyph_text_box(
        labels[0].x,
        labels[0].y,
        labels[0].text,
        labels[0].fontName,
        labels[0].fontSize,
        anchor=labels[0].textAnchor,
    )
    assert 0 <= label_box[1] < label_box[3] <= labeled_chart.height

    uncrowded_policy = {**compact_policy, "y_reference_lines": []}
    uncrowded_chart = draw(block, 505, uncrowded_policy)
    assert uncrowded_chart.height == pytest.approx(74.975)


def test_actual_glyph_collision_moves_only_the_colliding_default_candidate():
    PdfRenderer(*pdf_font_paths())
    value = "10.0"
    font, font_size = "NotoSansKR", 7
    default_box = _glyph_text_box(50, 30, value, font, font_size, anchor="middle")

    x, baseline, placed_box = _resolve_value_label_position(
        value,
        50,
        [30, 40],
        font,
        font_size,
        (49, 20, 51, 22),
        100,
        100,
        [default_box],
    )

    assert (x, baseline) != (50, 30)
    assert not _boxes_overlap(placed_box, default_box)
    assert placed_box == _glyph_text_box(
        x,
        baseline,
        value,
        font,
        font_size,
        padding=PLOT_TEXT_INK_MARGIN_PT,
        anchor="middle",
    )


def test_displaced_value_label_gets_a_leader_when_the_gap_is_large():
    PdfRenderer(*pdf_font_paths())
    leader = _value_label_leader(20, 30, 2, (14, 48, 50, 58), HexColor("#006E70"))
    assert isinstance(leader, Line)
    assert leader.x1 == pytest.approx(20)
    assert leader.y1 > 30
    assert leader.x2 == pytest.approx(20)


@pytest.mark.parametrize(
    ("kind", "points", "policy", "value_labels"),
    [
        (
            "line",
            [
                {"id": "a", "x": "A", "ys": ["11"]},
                {"id": "b", "x": "B", "ys": ["22"]},
            ],
            {"show_value_labels": True, "show_legend": False, "value_suffix": "개"},
            {"11개", "22개"},
        ),
        (
            "bar",
            [
                {"id": "a", "x": "A", "ys": ["11"]},
                {"id": "b", "x": "B", "ys": ["22"]},
            ],
            {"show_value_labels": True, "show_legend": False, "value_suffix": "개"},
            {"11개", "22개"},
        ),
        (
            "interval",
            [
                {"id": "a", "x": "A", "ys": ["-2", "1", "-0.7"]},
                {"id": "b", "x": "B", "ys": ["-1", "3", "0.8"]},
            ],
            {"render_mode": "horizontal_interval", "show_value_labels": True},
            {"-0.7", "+0.8"},
        ),
        (
            "composition",
            [
                {"id": "a", "x": "A", "ys": ["11"]},
                {"id": "b", "x": "B", "ys": ["22"]},
            ],
            {
                "render_mode": "composition_bar",
                "show_value_labels": True,
                "show_legend": False,
                "value_suffix": "건",
            },
            {"11건", "22건"},
        ),
        (
            "waterfall",
            [
                {"id": "a", "x": "A", "ys": ["0", "99", "99"]},
                {"id": "b", "x": "B", "ys": ["99", "92", "-7"]},
            ],
            {"show_legend": False},
            {"99", "-7"},
        ),
        (
            "bar",
            [
                {"id": "a", "x": "A", "ys": ["11"]},
                {"id": "b", "x": "B", "ys": ["22"]},
            ],
            {"render_mode": "horizontal_bar", "value_suffix": "회"},
            {"11회", "22회"},
        ),
    ],
)
def test_common_value_labels_are_painted_after_plot_marks(
    kind, points, policy, value_labels
):
    PdfRenderer(*pdf_font_paths())
    chart = draw(chart_block(kind, points), 460, policy)

    value_label_indexes = [
        index
        for index, item in enumerate(chart.contents)
        if isinstance(item, String) and item.text in value_labels and item.x > 50
    ]
    plot_mark_indexes = [
        index
        for index, item in enumerate(chart.contents)
        if isinstance(item, (Line, Rect, Circle))
    ]

    assert len(value_label_indexes) >= len(value_labels)
    assert min(value_label_indexes) > max(plot_mark_indexes)


def test_heatmap_scale_preserves_raw_display_missing_and_signed_color_stops():
    PdfRenderer(*pdf_font_paths())
    chart = draw(
        chart_block(
            "heatmap",
            [
                {"id": "positive", "x": "A", "series": "R", "ys": ["1.235"]},
                {"id": "zero", "x": "B", "series": "R", "ys": ["0"]},
                {"id": "negative", "x": "C", "series": "R", "ys": ["-1"]},
                {"id": "missing", "x": "D", "series": "R", "ys": [None]},
            ],
        ),
        400,
        {
            "palette": ["#376C91", "#F2F5F6", "#B5654B"],
            "value_fixed_decimals": 2,
            "heatmap_scale": {
                "min": -1,
                "max": 1,
                "ink_threshold": 0.6,
                "ink_absolute": True,
                "weak_ink_color": "#1A2C40",
                "strong_ink_color": "#FFFFFF",
                "missing_color": "#E9EDF2",
            },
        },
    )

    cells = [item for item in chart.contents if isinstance(item, Rect)]
    labels = [item for item in chart.contents if isinstance(item, String)]
    data_labels = {
        item.text: item
        for item in labels
        if item.text in {"1.24", "0.00", "-1.00", "-"}
    }

    assert len(cells) == 4
    assert [cell.fillColor.hexval() for cell in cells] == [
        HexColor("#376C91").hexval(),
        HexColor("#F2F5F6").hexval(),
        HexColor("#B5654B").hexval(),
        HexColor("#E9EDF2").hexval(),
    ]
    assert set(data_labels) == {"1.24", "0.00", "-1.00", "-"}
    assert data_labels["1.24"].fillColor == HexColor("#FFFFFF")
    assert data_labels["0.00"].fillColor == HexColor("#1A2C40")
    assert min(chart.contents.index(item) for item in data_labels.values()) > max(
        chart.contents.index(cell) for cell in cells
    )


def test_heatmap_geometry_is_opt_in_and_preserves_legacy_svg_bytes():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": "a1", "x": "09/01", "series": "A", "ys": ["34.4"]},
        {"id": "a2", "x": "09/02", "series": "A", "ys": ["35.8"]},
        {"id": "b1", "x": "09/01", "series": "B", "ys": ["33.4"]},
        {"id": "b2", "x": "09/02", "series": "B", "ys": ["36.0"]},
    ]
    block = {
        "id": "chart",
        "kind": "chart",
        "chart_kind": "heatmap",
        "style": {},
        "points": points,
        "series_labels": ["A", "B"],
        "x_label": "날짜",
        "y_label": "도달률",
    }
    legacy_chart = draw(
        block,
        400,
        {"height_pt": 60, "value_fixed_decimals": 1, "value_suffix": "%"},
    )
    legacy_svg = renderSVG.drawToString(legacy_chart)
    if isinstance(legacy_svg, str):
        legacy_svg = legacy_svg.encode()
    assert sha256(legacy_svg).hexdigest() == (
        "d964ff5f034676e644027d7565014e3a4835231e16d00d65a3e95c8065a79b74"
    )

    source_points = [
        {
            "id": f"{row}-{column}",
            "x": f"09/{column + 1:02d}",
            "series": row,
            "ys": [str(30 + row_index + column / 10)],
        }
        for row_index, row in enumerate(("A", "B", "C", "D"))
        for column in range(7)
    ]
    source_points[0]["ys"] = ["37.6"]
    source_chart = draw(
        {**block, "points": source_points},
        515.276,
        {
            "height_pt": 168,
            "cell_height_pt": 32,
            "plot_margins_pt": {"left": 139, "right": 1, "top": 0, "bottom": 0},
            "palette": ["#EBF5F2", "#389191"],
            "heatmap_scale": {
                "min": 25,
                "max": 40,
                "rgb_palette": [[0.92, 0.96, 0.95], [0.22, 0.57, 0.57]],
                "ink_threshold": 35,
                "weak_ink_color": "#172D3D",
                "strong_ink_color": "#FFFFFF",
                "missing_color": "#E9EDF2",
            },
            "value_fixed_decimals": 1,
            "value_suffix": "%",
        },
    )
    cells = [item for item in _chart_items(source_chart) if isinstance(item, Rect)]
    assert len(cells) == 28
    assert source_chart.height == pytest.approx(168)
    assert {round(cell.height, 3) for cell in cells} == {32}
    assert {round(cell.width, 3) for cell in cells} == {
        round((515.276 - 139 - 1) / 7, 3)
    }
    assert min(cell.x for cell in cells) == pytest.approx(139)
    assert max(cell.x + cell.width for cell in cells) == pytest.approx(514.276)
    row_positions = sorted({round(cell.y, 3) for cell in cells})
    assert row_positions == pytest.approx([2, 39, 76, 113])
    first_source_cell = next(
        cell
        for cell in cells
        if cell.x == pytest.approx(139) and cell.y == pytest.approx(113)
    )
    assert first_source_cell.fillColor.red == pytest.approx(0.332)
    assert first_source_cell.fillColor.green == pytest.approx(0.6324)
    assert first_source_cell.fillColor.blue == pytest.approx(0.6308)


def test_heatmap_scale_profile_requires_heatmap_kind_and_finite_increasing_bounds():
    profile, specification = _chart_policy_contract(
        "heatmap", {"heatmap_scale": {"min": 0, "max": 1}}
    )

    validate_profile(profile, specification)

    invalid_bounds = deepcopy(profile)
    invalid_bounds["charts"]["chart"]["heatmap_scale"]["max"] = -1
    with pytest.raises(AppError):
        validate_profile(invalid_bounds, specification)

    invalid_kind = deepcopy(specification)
    invalid_kind["blocks"][0]["chart_kind"] = "line"
    with pytest.raises(AppError):
        validate_profile(profile, invalid_kind)


def test_table_authored_overlay_binding_must_reference_a_declared_authored_column():
    definition = {
        "authored_schema": {
            "properties": {
                "notes": {
                    "properties": {
                        "rows": {
                            "properties": {
                                "row-1": {
                                    "properties": {"memo": {"type": "string"}}
                                }
                            }
                        }
                    }
                }
            }
        },
        "document_spec": {
            "blocks": [
                {
                    "id": "table",
                    "kind": "table",
                    "row_source": {"origin": "authored", "field_id": "notes"},
                    "columns": [
                        {
                            "id": "memo",
                            "role": "authored",
                            "binding": {
                                "kind": "authored_overlay",
                                "field_id": "notes",
                                "column_id": "memo",
                            },
                        }
                    ],
                }
            ]
        },
    }
    validate_row_cell_bindings(definition)

    invalid = deepcopy(definition)
    table = next(
        block
        for block in invalid["document_spec"]["blocks"]
        if block["id"] == "table"
    )
    table["columns"][-1]["binding"]["column_id"] = "missing_authored_cell"
    with pytest.raises(AppError):
        validate_row_cell_bindings(invalid)


def test_interval_shows_signed_values_and_a_zero_reference_line():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": "a", "x": "A", "ys": ["-2", "1", "-0.7"]},
        {"id": "b", "x": "B", "ys": ["-1", "3", "0.8"]},
    ]
    chart = draw(
        chart_block("interval", points),
        400,
        {
            "render_mode": "horizontal_interval",
            "show_value_labels": True,
            "interval_positive_color": "#008878",
            "interval_negative_color": "#C65337",
        },
    )
    values = {item.text: item for item in chart.contents if isinstance(item, String)}
    assert values["+0.8"].fillColor == HexColor("#008878")
    assert values["-0.7"].fillColor == HexColor("#C65337")
    assert any(
        isinstance(item, Line) and item.strokeDashArray == [3, 3] and item.x1 == item.x2
        for item in chart.contents
    )


def test_interval_applies_measured_source_styles_and_margin_row_centers():
    PdfRenderer(*pdf_font_paths())
    block = chart_block(
        "interval",
        [
            {"id": "a", "x": "현재", "ys": ["-2", "1", "-0.7"]},
            {"id": "b", "x": "직전", "ys": ["-1", "3", "0.8"]},
        ],
    )
    margins = {"left": 62.53, "right": 41.2, "top": 7.8, "bottom": 35.75}
    chart = draw(
        block,
        500,
        {
            "render_mode": "horizontal_interval",
            "plot_margins_pt": margins,
            "label_style": {"font_size_pt": 9.6, "foreground": "#253B48"},
            "value_style": {"font_size_pt": 10, "bold": True},
            "x_tick_style": {
                "font_size_pt": 9.5,
                "foreground": "#74818B",
            },
            "axis_title_style": {"font_size_pt": 9.6, "foreground": "#253B48"},
            "interval_positive_color": "#138479",
            "interval_negative_color": "#B25A42",
            "interval_line_width_pt": 1.25,
            "interval_cap_width_pt": 1.1,
            "interval_cap_half_height_pt": 3.2,
            "point_radius_pt": 3,
            "zero_reference_style": {
                "foreground": "#74818B",
                "border_width_pt": 0.9,
                "border_style": "solid",
            },
            "show_value_labels": True,
        },
    )

    lower_plot = margins["bottom"]
    upper_plot = chart.height - margins["top"]
    row_slot = (upper_plot - lower_plot) / 2
    row_centers = [(upper_plot - (index + 0.5) * row_slot) for index in range(2)]
    interval_lines = [
        item
        for item in chart.contents
        if isinstance(item, Line) and item.y1 == item.y2 and item.strokeWidth == 1.25
    ]
    caps = [
        item
        for item in chart.contents
        if isinstance(item, Line) and item.x1 == item.x2 and item.strokeWidth == 1.1
    ]
    zero = next(
        item
        for item in chart.contents
        if isinstance(item, Line) and item.x1 == item.x2 and item.strokeWidth == 0.9
    )
    median_values = {
        item.text: item for item in chart.contents if isinstance(item, String)
    }
    tick_labels = [
        item
        for item in chart.contents
        if isinstance(item, String)
        and item.textAnchor == "middle"
        and item.fontSize == 9.5
    ]
    markers = [item for item in chart.contents if isinstance(item, Circle)]

    assert [
        item.cy for item in chart.contents if isinstance(item, Circle)
    ] == pytest.approx(row_centers)
    assert len(interval_lines) == 2
    assert len(caps) == 4
    assert all(abs(item.y2 - item.y1) == pytest.approx(6.4) for item in caps)
    assert zero.strokeColor == HexColor("#74818B") and zero.strokeDashArray is None
    assert [item.r for item in markers] == [3, 3]
    assert median_values["-0.7"].fontName == "NotoSansKRBold"
    assert median_values["+0.8"].fontName == "NotoSansKRBold"
    assert median_values["-0.7"].fontSize == 10
    assert median_values["-0.7"].fillColor == HexColor("#B25A42")
    assert median_values["+0.8"].fillColor == HexColor("#138479")
    assert tick_labels and all(
        item.fillColor == HexColor("#74818B") for item in tick_labels
    )


def test_sized_bubble_uses_explicit_suffix_and_styled_label_without_size_note():
    PdfRenderer(*pdf_font_paths())
    points = [
        {
            "id": "selected",
            "x": "1.25",
            "ys": ["4"],
            "size": "9",
            "series": "선택" * 120,
        },
        {"id": "other", "x": "2", "ys": ["5"], "size": "16", "series": "다른 항목"},
    ]
    block = {
        **chart_block("bubble", points),
        "x_label": "변화 (%p)",
        "y_label": "위험률",
    }
    policy = {
        "size_label": "등록수",
        "point_colors": {"selected": "#138479"},
        "show_legend": False,
        "show_size_note": False,
        "x_value_suffix": "%p",
        "x_tick_style": {
            "font_size_pt": 9.5,
            "foreground": "#74818B",
            "bold": True,
        },
        "y_tick_style": {"font_size_pt": 9.5, "foreground": "#253B48"},
        "axis_title_style": {"font_size_pt": 9.6, "foreground": "#253B48"},
        "label_style": {"font_size_pt": 9.2, "bold": True},
        "y_label_position": "left-vertical",
        "y_label_offset_pt": 12,
        "plot_margins_pt": {"left": 36, "right": 7.2, "top": 6.8, "bottom": 33.6},
    }
    chart = draw(block, 500, policy)
    chart_with_note = draw(
        block,
        500,
        {**policy, "show_size_note": True},
    )
    texts = [item for item in chart.contents if isinstance(item, String)]
    selected_text = [item for item in texts if item.text.startswith("[1]")]
    x_title = next(item for item in texts if item.text == block["x_label"])
    ticks = [item for item in texts if item.text == "0" and item.textAnchor == "middle"]
    vertical_title = next(item for item in chart.contents if isinstance(item, Group))

    assert selected_text and all(
        item.fontName == "NotoSansKRBold" and item.fontSize == 9.2
        for item in selected_text
    )
    assert any("x 1.25%p;" in item.text for item in texts)
    assert x_title.fontSize == 9.6 and x_title.fillColor == HexColor("#253B48")
    assert ticks and ticks[0].fontName == "NotoSansKRBold" and ticks[0].fontSize == 9.5
    assert vertical_title.transform == pytest.approx((0, 1, -1, 0, 12, 91.4))
    assert not any(item.text.startswith("크기:") for item in texts)
    assert not any(item.text == "횟수" for item in texts)
    assert any(
        item.text.startswith("크기:")
        for item in chart_with_note.contents
        if isinstance(item, String)
    )

    def point_markers(value):
        return [
            (item.cx, item.cy, item.r)
            for item in value.contents
            if isinstance(item, Circle) and item.r > 2.5
        ]

    assert point_markers(chart) == point_markers(chart_with_note)
    assert len(point_markers(chart)) == 2

    no_suffix_chart = draw(
        block,
        500,
        {key: value for key, value in policy.items() if key != "x_value_suffix"},
    )
    assert any(
        "x 1.25;" in item.text
        for item in no_suffix_chart.contents
        if isinstance(item, String)
    )


def test_bubble_profile_keeps_vertical_title_clear_of_y_tick_labels():
    PdfRenderer(*pdf_font_paths())
    profile = {
        "axis_title_style": {"font_size_pt": 8.5},
        "y_tick_style": {"font_size_pt": 8},
        "y_label_position": "left-vertical",
        "y_label_offset_pt": 12,
    }
    block = {
        **chart_block(
            "bubble",
            [
                {
                    "id": "low",
                    "x": "-1.2",
                    "ys": ["80"],
                    "size": "16",
                    "series": "sample-low",
                },
                {
                    "id": "high",
                    "x": "0.8",
                    "ys": ["96"],
                    "size": "160",
                    "series": "sample-high",
                },
            ],
        ),
        "id": "chart_demand_bubbles",
        "title": "측정 결과",
        "series_labels": ["측정값 (%)"],
        "x_label": "변화 (%)",
        "y_label": "측정값 (%)",
    }

    drawing = draw(block, 493.104, profile)
    assert drawing is not None
    items = _chart_items(drawing)
    vertical_title = next(
        item
        for item in items
        if isinstance(item, Group)
        and item.transform is not None
        and tuple(item.transform[:4]) == (0, 1, -1, 0)
    )
    tick_labels = [
        item
        for item in items
        if isinstance(item, String)
        and item.textAnchor == "end"
        and item.fontSize == profile["y_tick_style"]["font_size_pt"]
    ]
    _, title_descent = getAscentDescent(
        "NotoSansKR", profile["axis_title_style"]["font_size_pt"]
    )
    leftmost_tick = min(
        item.x - stringWidth(item.text, item.fontName, item.fontSize)
        for item in tick_labels
    )
    title_right = vertical_title.transform[4] - title_descent

    assert len(block["points"]) == 2
    assert tick_labels
    assert drawing.width == pytest.approx(493.104)
    assert leftmost_tick >= title_right + 1


def test_interval_value_label_moves_only_to_avoid_its_actual_marker():
    PdfRenderer(*pdf_font_paths())
    profile = {
        "render_mode": "horizontal_interval",
        "show_value_labels": True,
        "value_fixed_decimals": 2,
        "plot_margins_pt": {"left": 70, "right": 4, "top": 8, "bottom": 20},
    }
    block = chart_block(
        "interval",
        [
            {"id": "negative", "x": "Lower", "ys": ["-12.5", "0", "-12.5"]},
            {"id": "positive", "x": "Upper", "ys": ["0", "12.5", "12.5"]},
        ],
    )
    block["x_label"] = "Change (percentage points)"

    drawing = draw(block, 493.104, profile)
    items = _chart_items(drawing)
    labels = [item.text for item in items if isinstance(item, String)]
    positive_label = next(
        item for item in items if isinstance(item, String) and item.text == "+12.50"
    )
    positive_marker = next(
        item
        for item in items
        if isinstance(item, Circle)
        and item.cx == max(marker.cx for marker in items if isinstance(marker, Circle))
    )
    marker_box = (
        positive_marker.cx - positive_marker.r,
        positive_marker.cy - positive_marker.r,
        positive_marker.cx + positive_marker.r,
        positive_marker.cy + positive_marker.r,
    )
    default_box = _glyph_text_box(
        positive_label.x,
        positive_marker.cy - 3,
        positive_label.text,
        positive_label.fontName,
        positive_label.fontSize,
        anchor="middle",
    )
    moved_box = _glyph_text_box(
        positive_label.x,
        positive_label.y,
        positive_label.text,
        positive_label.fontName,
        positive_label.fontSize,
        padding=PLOT_TEXT_INK_MARGIN_PT,
        anchor="middle",
    )

    assert drawing.width == pytest.approx(493.104)
    assert "+12.50" in labels
    assert "-12.50" in labels
    assert _boxes_overlap(default_box, marker_box)
    assert not _boxes_overlap(moved_box, marker_box)
    assert positive_label.y != pytest.approx(positive_marker.cy - 3)


def test_bubble_plot_margins_change_viewport_without_changing_axis_domain():
    PdfRenderer(*pdf_font_paths())
    block = chart_block(
        "bubble",
        [
            {"id": "a", "x": "-2", "ys": ["2"], "size": "9"},
            {"id": "b", "x": "0", "ys": ["5"], "size": "16"},
            {"id": "c", "x": "5", "ys": ["9"], "size": "25"},
        ],
    )
    plain = draw(block, 500, {"show_legend": False})
    margins = {"left": 36, "right": 7.2, "top": 6.8, "bottom": 33.6}
    inset = draw(block, 500, {"show_legend": False, "plot_margins_pt": margins})
    plain_points = [item for item in plain.contents if isinstance(item, Circle)]
    inset_points = [item for item in inset.contents if isinstance(item, Circle)]
    plain_left, plain_right = 60, 500 - 27
    inset_left, inset_right = margins["left"], 500 - margins["right"]
    plain_bottom, plain_top = 27, 122
    inset_bottom, inset_top = margins["bottom"], inset.height - margins["top"]

    assert [
        (item.cx - plain_left) / (plain_right - plain_left) for item in plain_points
    ] == pytest.approx(
        [(item.cx - inset_left) / (inset_right - inset_left) for item in inset_points]
    )
    assert [
        (item.cy - plain_bottom) / (plain_top - plain_bottom) for item in plain_points
    ] == pytest.approx(
        [(item.cy - inset_bottom) / (inset_top - inset_bottom) for item in inset_points]
    )


def test_labeled_line_handles_flat_zero_and_small_changes():
    PdfRenderer(*pdf_font_paths())
    for values in (["0", "0"], ["0.1", "0.2"], ["38.2", "38.2"]):
        points = [
            {"id": str(index), "x": str(index), "ys": [value]}
            for index, value in enumerate(values)
        ]
        chart = draw(
            chart_block("line", points),
            400,
            {"show_value_labels": True, "show_legend": False},
        )
        assert len([item for item in chart.contents if isinstance(item, Circle)]) == 2
        assert all(
            item.cy >= 0 and item.cy <= chart.height
            for item in chart.contents
            if isinstance(item, Circle)
        )


def test_overlapping_priority_and_partial_ticks_stagger_without_changing_plot():
    PdfRenderer(*pdf_font_paths())
    points = [
        {
            "id": str(index),
            "x": (
                "06/02 00시" if index == 14 else "01시" if index == 15 else str(index)
            ),
            "ys": [str(index)],
            **(
                {"x_tick_priority": True}
                if index == 14
                else {"observation_state": "partial"}
                if index == 15
                else {}
            ),
        }
        for index in range(16)
    ]
    policy = {
        "show_legend": False,
        "x_tick_stride": 3,
        "x_tick_style": {"font_size_pt": 7},
    }
    collision_chart = draw(chart_block("line", points), 360, policy)
    no_priority_points = [
        {key: value for key, value in point.items() if key != "x_tick_priority"}
        for point in points
    ]
    no_priority_chart = draw(
        chart_block("line", no_priority_points),
        360,
        policy,
    )
    collision_items = _chart_items(collision_chart)
    baseline_items = _chart_items(no_priority_chart)
    collision_ticks = {
        item.text: item
        for item in collision_items
        if isinstance(item, String) and item.text in {"06/02 00시", "01시*"}
    }
    baseline_ticks = {
        item.text: item
        for item in baseline_items
        if isinstance(item, String) and item.text == "01시*"
    }

    assert set(collision_ticks) == {"06/02 00시", "01시*"}
    assert set(baseline_ticks) == {"01시*"}
    collision_boxes = [
        _glyph_text_box(
            item.x,
            item.y,
            item.text,
            item.fontName,
            item.fontSize,
            padding=PLOT_TEXT_INK_MARGIN_PT,
            anchor=item.textAnchor,
        )
        for item in collision_ticks.values()
    ]
    assert not _boxes_overlap(*collision_boxes)
    caption = next(
        item
        for item in collision_items
        if isinstance(item, String) and item.text == "시간"
    )
    caption_box = _glyph_text_box(
        caption.x,
        caption.y,
        caption.text,
        caption.fontName,
        caption.fontSize,
        anchor=caption.textAnchor,
    )
    assert min(box[1] for box in collision_boxes) >= caption_box[3] + 2
    assert collision_chart.height > no_priority_chart.height
    assert collision_ticks["06/02 00시"].y > collision_ticks["01시*"].y
    translated_plot = next(
        item
        for item in collision_chart.contents
        if isinstance(item, Group) and item.transform is not None
    )
    assert translated_plot.transform[5] == pytest.approx(
        collision_chart.height - no_priority_chart.height
    )
    assert next(
        item
        for item in collision_items
        if isinstance(item, String) and item.text == "시간"
    ).y == pytest.approx(
        next(
            item
            for item in baseline_items
            if isinstance(item, String) and item.text == "시간"
        ).y
    )

    wide_priority_chart = draw(chart_block("line", points), 700, policy)
    wide_no_priority_chart = draw(chart_block("line", no_priority_points), 700, policy)
    assert wide_priority_chart.height == wide_no_priority_chart.height
    assert not any(
        isinstance(item, Group) and item.transform is not None
        for item in wide_priority_chart.contents
    )


def test_signed_heatmap_uses_declared_positive_neutral_negative_palette():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": "a", "x": "A", "series": "Y", "ys": ["1"]},
        {"id": "b", "x": "B", "series": "Y", "ys": ["0"]},
        {"id": "c", "x": "C", "series": "Y", "ys": ["-1"]},
    ]
    chart = draw(
        chart_block("heatmap", points),
        400,
        {"palette": ["#376C91", "#F1F4F6", "#B6654B"]},
    )
    cells = [item for item in chart.contents if isinstance(item, Rect)]
    assert [cell.fillColor for cell in cells] == [
        HexColor("#376C91"),
        HexColor("#F1F4F6"),
        HexColor("#B6654B"),
    ]


def test_categorical_scatter_uses_category_legend_without_repeating_point_names():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": "a", "x": "1", "ys": ["10"], "size": "1", "series": "SPECIAL"},
        {"id": "b", "x": "2", "ys": ["15"], "size": "1", "series": "BOOTH"},
        {"id": "c", "x": "3", "ys": ["20"], "size": "1", "series": "BOOTH"},
    ]
    policy = {
        "category_colors": {"BOOTH": "#007F83", "SPECIAL": "#476E99"},
        "category_labels": {"BOOTH": "일반 부스", "SPECIAL": "특별관"},
        "show_legend": True,
    }
    chart = draw(chart_block("bubble", points), 450, policy)
    circles = [item for item in chart.contents if isinstance(item, Circle)]
    assert [item.fillColor for item in circles] == [
        HexColor("#476E99"),
        HexColor("#007F83"),
        HexColor("#007F83"),
    ]
    labels = [item.text for item in chart.contents if isinstance(item, String)]
    assert labels.count("일반 부스") == 1 and labels.count("특별관") == 1
    assert "BOOTH" not in labels and "SPECIAL" not in labels


def test_category_and_value_labels_use_separate_declared_typography():
    PdfRenderer(*pdf_font_paths())
    for kind in ("bar", "line"):
        points = [{"id": str(i), "x": f"{i}시", "ys": [str(120 + i)]} for i in (10, 11)]
        chart = draw(
            chart_block(kind, points),
            450,
            {
                "label_style": {"font_size_pt": 8, "foreground": "#516674"},
                "value_style": {
                    "font_size_pt": 8.4,
                    "foreground": "#172D3D",
                    "bold": True,
                },
                "show_value_labels": True,
                "show_legend": False,
                "value_suffix": "회",
            },
        )
        labels = {
            item.text: item for item in chart.contents if isinstance(item, String)
        }
        assert labels["10시"].fontSize == 8
        assert labels["10시"].fillColor == HexColor("#516674")
        assert labels["130회"].fontName == "NotoSansKRBold"
        assert labels["130회"].fontSize == 8.4
        assert labels["130회"].fillColor == HexColor("#172D3D")
