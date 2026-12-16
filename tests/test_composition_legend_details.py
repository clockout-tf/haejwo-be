"""Composition legends preserve both observed values and missing ratios."""

import pytest
from reportlab.graphics.shapes import Rect, String

from app.modules.report.flow_charts import draw
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def _block(values):
    return {
        "id": "chart",
        "kind": "chart",
        "chart_kind": "composition",
        "style": {},
        "points": [
            {
                "id": str(i),
                "x": f"구간{i}",
                "ys": [str(value) if value is not None else None],
            }
            for i, value in enumerate(values)
        ],
        "series_labels": [],
        "x_label": "",
        "y_label": "",
    }


def _strings(chart):
    return [item for item in chart.contents if isinstance(item, String)]


def test_two_line_legend_separates_category_and_share_count():
    PdfRenderer(*pdf_font_paths())
    policy = {
        "render_mode": "composition_bar",
        "show_legend": True,
        "legend_detail": "two_line",
        "legend_value_order": "percent_first",
        "value_suffix": "회",
        "value_fixed_decimals": 1,
        "show_value_labels": False,
    }
    chart = draw(_block([0, 1, 9, 90]), 493.104, policy)
    strings = _strings(chart)
    labels = {item.text: item for item in strings}
    for index, detail in enumerate(
        ("0.0% (0회)", "1.0% (1회)", "9.0% (9회)", "90.0% (90회)")
    ):
        name, value = labels[f"구간{index}"], labels[detail]
        assert name.x == value.x and name.y > value.y
        assert name.fontSize == 8.5 and value.fontSize == 10
        assert value.fontName == "NotoSansKRBold"
    assert not {"1회", "9회", "90회"} & set(labels)


def test_overflow_places_tiny_and_zero_counts_outside_the_bar():
    PdfRenderer(*pdf_font_paths())
    policy = {
        "render_mode": "composition_bar",
        "show_legend": True,
        "legend_detail": "overflow",
        "show_value_labels": True,
        "value_suffix": "건",
    }
    chart = draw(_block([0, 1, 9999, 0]), 493.104, policy)
    texts = [item.text for item in _strings(chart)]
    assert texts.count("0건") == 2
    assert texts.count("1건") == 1
    assert texts.count("9,999건") == 1
    assert all(f"구간{index}" in texts for index in range(4))
    bars = [
        item for item in chart.contents if isinstance(item, Rect) and item.height == 12
    ]
    assert sum(item.width for item in bars) == pytest.approx(493.104 - 16)


def test_category_only_keeps_fitting_values_inside_and_omits_overflow_counts():
    PdfRenderer(*pdf_font_paths())
    chart = draw(
        _block([1659, 3376, 1495, 131]),
        493.104,
        {
            "render_mode": "composition_bar",
            "show_legend": True,
            "legend_detail": "category_only",
            "show_value_labels": True,
            "value_suffix": "건",
            "label_style": {"font_size_pt": 9.5, "text_align": "center"},
            "value_style": {"font_size_pt": 10.2, "min_row_height_pt": 18},
        },
    )

    labels = [item.text for item in _strings(chart)]
    assert {f"구간{index}" for index in range(4)} <= set(labels)
    assert {"1,659건", "3,376건", "1,495건"} <= set(labels)
    assert "131건" not in labels


def test_category_only_uses_segment_fit_for_zero_missing_and_large_counts():
    PdfRenderer(*pdf_font_paths())
    chart = draw(
        _block([0, 1, None, 100000]),
        493.104,
        {
            "render_mode": "composition_bar",
            "show_legend": True,
            "legend_detail": "category_only",
            "show_value_labels": True,
            "value_suffix": "건",
            "label_style": {"font_size_pt": 9.5, "text_align": "center"},
            "value_style": {"font_size_pt": 10.2, "min_row_height_pt": 18},
        },
    )

    labels = [item.text for item in _strings(chart)]
    assert {f"구간{index}" for index in range(4)} <= set(labels)
    assert "미관측" in labels
    assert "100,000건" in labels
    assert "0건" not in labels
    assert "1건" not in labels


def test_empty_single_and_zero_total_are_distinct():
    PdfRenderer(*pdf_font_paths())
    policy = {
        "render_mode": "composition_bar",
        "show_legend": True,
        "legend_detail": "two_line",
        "legend_value_order": "percent_first",
        "value_suffix": "회",
        "value_fixed_decimals": 1,
    }
    assert draw(_block([]), 493.104, policy) is None
    zero = [item.text for item in _strings(draw(_block([0]), 493.104, policy))]
    assert "0회 · 비율 미관측" in zero and not any("0.0%" in item for item in zero)
    one = [item.text for item in _strings(draw(_block([1]), 493.104, policy))]
    assert "100.0% (1회)" in one


def test_four_zero_values_and_missing_are_not_fabricated_percentages():
    PdfRenderer(*pdf_font_paths())
    policy = {
        "render_mode": "composition_bar",
        "show_legend": True,
        "legend_detail": "overflow",
        "value_suffix": "건",
    }
    chart = draw(_block([0, 0, None, 0]), 493.104, policy)
    texts = [item.text for item in _strings(chart)]
    assert texts.count("0건 · 비율 미관측") == 3
    assert texts.count("미관측") == 1
    assert not any("%" in item for item in texts)


def test_two_line_percentages_follow_changed_total():
    PdfRenderer(*pdf_font_paths())
    policy = {
        "render_mode": "composition_bar",
        "show_legend": True,
        "legend_detail": "two_line",
        "legend_value_order": "percent_first",
        "value_suffix": "회",
        "value_fixed_decimals": 1,
    }
    texts = [
        item.text for item in _strings(draw(_block([1, 2, 7, 0]), 493.104, policy))
    ]
    assert {"10.0% (1회)", "20.0% (2회)", "70.0% (7회)", "0.0% (0회)"} <= set(texts)
