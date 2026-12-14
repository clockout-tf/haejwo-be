"""Acceptance fixtures exercise product axis calculation and the chart renderer."""

import json
from pathlib import Path

import pytest
from reportlab.graphics.shapes import String

from app.core.exceptions import AppError
from app.modules.report.flow_axis import axis_label, axis_tick_label, calculate_axis
from app.modules.report.flow_charts import draw
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths

BACKEND_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("maximum", "expected_top", "expected_step"),
    [("10.1", "12", "2"), ("101", "120", "20")],
)
def test_interval_density_changes_with_observed_range(
    maximum, expected_top, expected_step
):
    axis = calculate_axis(
        "interval",
        ["0", maximum],
        refs=[5],
        bounds=[0, None],
        padding_ratio=0,
        target_intervals=6,
    )
    assert axis_label(axis.maximum) == expected_top
    assert axis_label(axis.step) == expected_step
    assert axis.minimum == 0
    assert axis.ticks[-1] == axis.maximum


@pytest.mark.parametrize("density", [True, 1, 13, 2.5, "6"])
def test_interval_density_rejects_invalid_counts(density):
    with pytest.raises(ValueError):
        calculate_axis("interval", [1, 2], target_intervals=density)


CASES = json.loads(
    (BACKEND_ROOT / "tests/fixtures/poc/axis_cases.json").read_text(encoding="utf-8")
)


def _axis_case_chart(case):
    data = case["input"]
    kind = data["kind"]
    axis_options = {
        key: data[key] for key in ("bounds", "integral", "flat_step") if key in data
    }
    policy = {"show_legend": False}
    if kind == "interval":
        points = [
            {
                "id": "p",
                "x": "CI",
                "ys": data["values"],
                "size": None,
                "series": None,
            }
        ]
        chart_kind = "interval"
        policy.update(
            render_mode="horizontal_interval",
            axis_contract={"x": axis_options},
        )
    else:
        chart_kind = {
            "scatter": "bubble",
            "risk": "line",
            "composition": "composition",
        }.get(kind, kind)
        points = [
            {
                "id": f"p{index}",
                "x": str(index + 1 if kind == "scatter" else index),
                "ys": [value],
                "size": "1",
                "series": None,
            }
            for index, value in enumerate(data["values"])
        ]
        if kind in {"line", "bar", "scatter"}:
            policy["axis_contract"] = {"y": axis_options}
        if data.get("refs"):
            policy["y_reference_lines"] = [{"value": value} for value in data["refs"]]
        if kind == "risk":
            policy["y_scale"] = {"min": 0, "max": 100}
        if kind == "composition":
            policy["render_mode"] = "composition_bar"
    block = {
        "id": "chart",
        "kind": "chart",
        "title": "",
        "style": {},
        "chart_kind": chart_kind,
        "points": points,
        "series_labels": ["관측"],
        "x_label": "",
        "y_label": "",
        "empty_policy": "empty_message",
    }
    return block, policy


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_axis_fixture_reaches_chart_with_declared_range(case):
    PdfRenderer(*pdf_font_paths())
    expected = case["expected"]
    block, policy = _axis_case_chart(case)
    if expected["state"] == "INVALID":
        with pytest.raises(ValueError):
            calculate_axis(**case["input"])
        with pytest.raises(AppError):
            draw(block, 500, policy)
        return
    axis = calculate_axis(**case["input"])
    picture = draw(block, 500, policy)
    if expected["state"] == "EMPTY":
        assert axis is None and picture is None
        return
    assert axis is not None and picture is not None
    actual = {
        "min": axis_label(axis.minimum),
        "max": axis_label(axis.maximum),
        "step": axis_label(axis.step),
        "ticks": [axis_label(tick) for tick in axis.ticks],
    }
    assert all(
        actual[key] == value for key, value in expected.items() if key != "state"
    )
    labels = [item.text for item in picture.contents if isinstance(item, String)]
    if case["input"]["kind"] == "composition":
        assert not any("건" in label for label in labels)
    else:
        assert all(axis_tick_label(tick) in labels for tick in axis.ticks)


def test_axis_policy_rejects_invalid_bounds_and_wrong_chart_kind():
    from app.modules.report.flow_print_layout import project_profile, validate_profile

    chart_spec = {
        "blocks": [
            {
                "id": "chart",
                "kind": "chart",
                "chart_kind": "line",
                "y_fields": ["value"],
            }
        ]
    }
    profile = {
        "version": 1,
        "charts": {
            "chart": {"axis_contract": {"y": {"bounds": [0, 100], "flat_step": 0.1}}}
        },
    }
    validate_profile(profile, chart_spec)
    assert (
        project_profile(profile, chart_spec["blocks"], ordered=False)["charts"][
            "chart"
        ]["axis_contract"]
        == profile["charts"]["chart"]["axis_contract"]
    )
    for options in ({"bounds": [100, 0]}, {"flat_step": 0}):
        with pytest.raises(AppError):
            validate_profile(
                {"version": 1, "charts": {"chart": {"axis_contract": {"y": options}}}},
                chart_spec,
            )
    with pytest.raises(AppError):
        validate_profile(
            {"version": 1, "charts": {"chart": {"axis_contract": {"x": {}}}}},
            chart_spec,
        )


def test_horizontal_bars_use_unrounded_axis_and_proportional_widths():
    from math import isclose

    from reportlab.graphics.shapes import Rect

    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "chart",
        "chart_kind": "bar",
        "style": {},
        "points": [
            {"id": "small", "x": "작은 값", "ys": ["0.0001"]},
            {"id": "large", "x": "큰 값", "ys": ["4.04"]},
        ],
        "series_labels": ["오류율"],
        "x_label": "",
        "y_label": "",
    }
    picture = draw(
        block,
        500,
        {
            "render_mode": "magnitude_track",
            "axis_contract": {"x": {"bounds": [0, 100]}},
        },
    )
    bars = [
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor.hexval() != "0xf2f6fa"
    ]
    assert len(bars) == 2
    assert isclose(bars[0].width / bars[1].width, 0.0001 / 4.04, rel_tol=1e-8)


def test_bubble_calculates_independent_axes_including_reference():
    from reportlab.graphics.shapes import Circle

    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "chart",
        "chart_kind": "bubble",
        "style": {},
        "points": [
            {"id": "a", "x": "-3.12", "ys": ["80"], "size": "4", "series": None},
            {"id": "b", "x": "1.03", "ys": ["86"], "size": "9", "series": None},
        ],
        "series_labels": ["의심률"],
        "x_label": "",
        "y_label": "",
    }
    policy = {
        "axis_contract": {"x": {"bounds": [-100, 100]}, "y": {"bounds": [0, 100]}},
        "y_reference_lines": [{"value": 93}],
        "show_legend": False,
    }
    picture = draw(block, 500, policy)
    labels = [item.text for item in picture.contents if isinstance(item, String)]
    assert {"-6", "4", "75", "100"}.issubset(labels)
    circles = [item for item in picture.contents if isinstance(item, Circle)]
    assert (
        len(circles) == 2
        and circles[0].cx < circles[1].cx
        and circles[0].cy < circles[1].cy
    )


def test_date_line_labels_primary_series_and_includes_percent_suffix():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "chart",
        "chart_kind": "line",
        "style": {},
        "points": [
            {"id": "a", "x": "2025-09-01", "ys": ["39.519469", "39.768019"]},
            {"id": "b", "x": "2025-09-02", "ys": ["39.627434", "38.526672"]},
        ],
        "series_labels": ["부스", "중앙값"],
        "x_label": "",
        "y_label": "",
    }
    policy = {
        "axis_contract": {"y": {"bounds": [0, 100]}},
        "show_value_labels": True,
        "value_label_series": [0],
        "value_suffix": "%",
        "show_legend": False,
    }
    picture = draw(block, 500, policy)
    labels = [item.text for item in picture.contents if isinstance(item, String)]
    assert {"09/01", "09/02", "39.5%", "39.6%"}.issubset(labels)
    assert "39.8%" not in labels and "38.5%" not in labels


def test_axis_tick_comma_preserves_exact_small_and_negative_values():
    from decimal import Decimal

    assert axis_tick_label(Decimal("1000")) == "1,000"
    assert axis_tick_label(Decimal("-12500.5")) == "-12,500.5"
    assert axis_tick_label(Decimal("0.000075")) == "0.000075"
    assert axis_tick_label(Decimal("-0")) == "0"
    assert axis_tick_label(Decimal("-0.5")) == "-0.5"
    assert axis_tick_label(Decimal("0.5")) == "0.5"
    assert axis_tick_label(Decimal("-0.05")) == "-0.05"
    assert axis_tick_label(Decimal("-1000")) == "-1,000"


def test_bubble_sqrt_size_policy_does_not_turn_missing_size_into_zero():
    from math import isclose

    from reportlab.graphics.shapes import Circle

    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "chart",
        "chart_kind": "bubble",
        "style": {},
        "points": [
            {"id": "zero", "x": "0", "ys": ["20"], "size": "0", "series": None},
            {"id": "four", "x": "1", "ys": ["30"], "size": "100", "series": None},
            {"id": "huge", "x": "2", "ys": ["40"], "size": "100000", "series": None},
            {"id": "missing", "x": "3", "ys": ["50"], "size": None, "series": None},
        ],
        "series_labels": ["값"],
        "x_label": "",
        "y_label": "",
    }
    picture = draw(
        block,
        500,
        {
            "bubble_radius_policy": "sqrt_starts",
            "size_label": "시작 수",
            "show_legend": False,
        },
    )
    circles = [item for item in picture.contents if isinstance(item, Circle)]
    assert len(circles) == 3
    assert all(
        isclose(actual, expected)
        for actual, expected in zip((c.r for c in circles), (1.8, 6.2, 12), strict=True)
    )


def test_interval_value_labels_use_declared_two_decimal_precision():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "chart",
        "chart_kind": "interval",
        "style": {},
        "points": [{"id": "a", "x": "분야", "ys": ["-1.3", "1.2", "0.78"]}],
        "series_labels": ["하한", "상한", "변화"],
        "x_label": "",
        "y_label": "",
    }
    picture = draw(
        block,
        500,
        {
            "render_mode": "horizontal_interval",
            "show_value_labels": True,
            "value_fixed_decimals": 2,
        },
    )
    assert "+0.78" in [
        item.text for item in picture.contents if isinstance(item, String)
    ]


def test_reference_label_uses_actual_value_and_declared_precision():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "chart",
        "chart_kind": "bubble",
        "style": {},
        "points": [{"id": "a", "x": "0", "ys": ["80"], "size": "4", "series": None}],
        "series_labels": ["의심률"],
        "x_label": "",
        "y_label": "",
    }
    policy = {
        "axis_contract": {"x": {"bounds": [-100, 100]}, "y": {"bounds": [0, 100]}},
        "y_reference_lines": [{"value": 89.964, "label": "전체"}],
        "show_reference_value": True,
        "value_suffix": "%",
        "value_fixed_decimals": 1,
    }
    picture = draw(block, 500, policy)
    assert "전체 90.0%" in [
        item.text for item in picture.contents if isinstance(item, String)
    ]


def test_composition_legend_can_show_share_before_count_including_zero():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "chart",
        "chart_kind": "composition",
        "style": {},
        "points": [
            {"id": "a", "x": "짧음", "ys": ["1"]},
            {"id": "b", "x": "김", "ys": ["3"]},
            {"id": "c", "x": "없음", "ys": ["0"]},
        ],
        "series_labels": [],
        "x_label": "",
        "y_label": "",
    }
    picture = draw(
        block,
        600,
        {
            "render_mode": "composition_bar",
            "show_legend": True,
            "legend_value_order": "percent_first",
            "value_fixed_decimals": 1,
            "value_suffix": "회",
        },
    )
    labels = [item.text for item in picture.contents if isinstance(item, String)]
    assert {"짧음 25.0% (1회)", "김 75.0% (3회)", "없음 0.0% (0회)"}.issubset(labels)


def test_relative_interval_padding_rounds_actual_range_without_fixed_maximum():
    values = ["1.3", "8.3", "4.1"]
    legacy = calculate_axis("interval", values, bounds=[0, 100])
    source_style = calculate_axis(
        "interval", values, bounds=[0, 100], padding_ratio="0.1"
    )
    assert legacy.maximum == 12
    assert source_style.minimum == 0 and source_style.maximum == 10
    larger = calculate_axis(
        "interval", ["10", "55", "30"], bounds=[0, 100], padding_ratio="0.1"
    )
    assert larger.maximum > 55 and larger.maximum != source_style.maximum
    assert calculate_axis("interval", [None], padding_ratio="0.1") is None


@pytest.mark.parametrize("value", [0, 100])
def test_relative_padding_keeps_flat_physical_boundary_visible(value):
    axis = calculate_axis(
        "interval", [value, value, value], bounds=[0, 100], padding_ratio="0.1"
    )
    assert 0 <= axis.minimum <= value <= axis.maximum <= 100
    assert axis.minimum < axis.maximum


@pytest.mark.parametrize("ratio", [-0.1, 1.1])
def test_relative_padding_rejects_invalid_ratio(ratio):
    with pytest.raises(ValueError, match="padding ratio"):
        calculate_axis("interval", [1, 2, 1.5], padding_ratio=ratio)
