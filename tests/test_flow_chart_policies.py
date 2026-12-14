import pytest
from reportlab.graphics.shapes import Circle, Drawing, Line, Rect, String

from app.core.exceptions import AppError
from app.modules.report.flow_charts import _glyph_text_box, _with_captions, draw
from app.modules.report.flow_pdf import _region_row
from app.modules.report.flow_pdf_regions import ParallelRegions, Region
from app.modules.report.flow_print_layout import project_profile, validate_profile
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def _chart_definition(chart_kind="line", y_fields=("first", "second")):
    return {
        "blocks": [
            {
                "id": "chart",
                "kind": "chart",
                "chart_kind": chart_kind,
                "y_fields": list(y_fields),
            }
        ]
    }


def _line_chart():
    return {
        "id": "chart",
        "kind": "chart",
        "chart_kind": "line",
        "style": {},
        "points": [
            {"id": "p1", "x": "01", "ys": ["1", "2"]},
            {"id": "p2", "x": "02", "ys": ["3", "4"]},
        ],
        "series_labels": ["현재", "비교"],
        "x_label": "기간",
        "y_label": "점수",
    }


def _cumulative_chart(chart_kind, points, series_labels):
    return {
        "id": "chart",
        "kind": "chart",
        "chart_kind": chart_kind,
        "style": {},
        "points": points,
        "series_labels": series_labels,
        "x_label": "",
        "y_label": "",
    }


def test_bottom_line_legend_preserves_series_colors_and_line_styles():
    from reportlab.lib.colors import HexColor

    PdfRenderer(*pdf_font_paths())
    chart = draw(
        _line_chart(),
        400,
        {
            "legend_position": "bottom",
            "palette": ["#006E70", "#8DA0AA"],
            "line_styles": ["solid", "dashed"],
        },
    )
    labels = {item.text: item for item in chart.contents if isinstance(item, String)}
    assert labels["현재"].y < labels["기간"].y < labels["01"].y
    markers = [
        item
        for item in chart.contents
        if isinstance(item, Line) and item.y1 == 6 and item.y2 == 6
    ]
    assert [item.strokeColor for item in markers] == [
        HexColor("#006E70"),
        HexColor("#8DA0AA"),
    ]
    assert markers[0].strokeDashArray is None
    assert list(markers[1].strokeDashArray) == [4, 3]


def test_default_line_legend_stays_above_plot():
    PdfRenderer(*pdf_font_paths())
    chart = draw(_line_chart(), 400, {})
    labels = {item.text: item for item in chart.contents if isinstance(item, String)}
    assert labels["현재"].y > labels["01"].y


def test_top_right_line_legend_uses_measured_line_swatches_and_plot_right_edge():
    from reportlab.lib.colors import HexColor

    PdfRenderer(*pdf_font_paths())
    policy = {
        "legend_position": "top_right",
        "line_legend_style": {"font_size_pt": 8.5},
        "line_styles": ["dashed", "dotted"],
        "palette": ["#006E70", "#8DA0AA"],
        "y_label_position": "top-left",
        "axis_title_style": {"font_size_pt": 8},
    }
    validate_profile(
        {"version": 1, "charts": {"chart": policy}},
        _chart_definition("line"),
    )
    chart = draw(_line_chart(), 400, policy)
    legend_labels = {
        item.text: item
        for item in chart.contents
        if isinstance(item, String) and item.text in {"현재", "비교"}
    }
    swatches = [
        item
        for item in chart.contents
        if isinstance(item, Line)
        and item.y1 == item.y2
        and item.y1 > chart.height * 0.7
        and item.strokeWidth == 1.5
    ]

    assert set(legend_labels) == {"현재", "비교"}
    assert len(swatches) == 2
    assert [item.strokeColor for item in swatches] == [
        HexColor("#006E70"),
        HexColor("#8DA0AA"),
    ]
    assert swatches[0].strokeDashArray == [4, 3]
    assert swatches[1].strokeDashArray == [1, 2]
    assert legend_labels["현재"].fontSize == 8.5
    assert legend_labels["현재"].fillColor == HexColor("#006E70")
    assert legend_labels["비교"].fillColor == HexColor("#8DA0AA")
    group_right = max(
        [item.getBounds()[2] for item in legend_labels.values()]
        + [item.x2 for item in swatches]
    )
    assert group_right == pytest.approx(385)
    assert legend_labels["현재"].getBounds()[0] > 2 + 8
    assert not any(isinstance(item, Rect) for item in chart.contents)

    explicit_color_chart = draw(
        _line_chart(),
        400,
        {
            **policy,
            "line_legend_style": {
                "font_size_pt": 8.5,
                "foreground": "#554477",
            },
        },
    )
    explicit_labels = {
        item.text: item
        for item in explicit_color_chart.contents
        if isinstance(item, String) and item.text in {"현재", "비교"}
    }
    assert all(
        item.fillColor == HexColor("#554477") for item in explicit_labels.values()
    )


def test_top_right_line_legend_rejects_overflow_and_unsupported_chart_modes():
    PdfRenderer(*pdf_font_paths())
    long_labels = _line_chart()
    long_labels["series_labels"] = ["현재" * 100, "비교" * 100]
    with pytest.raises(AppError) as error:
        draw(long_labels, 400, {"legend_position": "top_right"})
    assert error.value.status == 422


def test_partial_observation_shades_only_declared_partial_slots_and_dashes_incoming_line():
    from reportlab.lib.colors import HexColor

    PdfRenderer(*pdf_font_paths())
    block = _line_chart()
    block["points"] = [
        {
            "id": "complete",
            "x": "01",
            "ys": ["8"],
            "label": "완료 8%",
            "observation_state": "complete",
        },
        {
            "id": "partial",
            "x": "02",
            "ys": ["9"],
            "label": "부분 9%",
            "observation_state": "partial",
        },
        {
            "id": "unknown",
            "x": "03",
            "ys": ["7"],
            "label": "미확인 7%",
            "observation_state": None,
        },
    ]
    block["series_labels"] = ["관측"]
    policy = {
        "show_legend": False,
        "show_value_labels": True,
        "partial_observation_style": {
            "background": "#F5EDE4",
            "border_style": "dashed",
        },
        "palette": ["#376C91"],
    }

    chart = draw(block, 400, policy)

    shaded_slots = [
        (index, item)
        for index, item in enumerate(chart.contents)
        if isinstance(item, Rect) and item.fillColor == HexColor("#F5EDE4")
    ]
    assert len(shaded_slots) == 1
    circles = [
        (index, item)
        for index, item in enumerate(chart.contents)
        if isinstance(item, Circle)
    ]
    assert len(circles) == 3
    assert shaded_slots[0][0] < min(index for index, _ in circles)

    incoming_segments = [
        item
        for item in chart.contents
        if isinstance(item, Line)
        and item.strokeWidth == 1.5
        and item.x1 < item.x2
        and item.y1 != item.y2
    ]
    assert len(incoming_segments) == 2
    assert list(incoming_segments[0].strokeDashArray) == [4, 3]
    assert incoming_segments[1].strokeDashArray is None
    labels = {
        item.text: index
        for index, item in enumerate(chart.contents)
        if isinstance(item, String)
    }
    assert {"완료 8%", "부분 9%", "미확인 7%"} <= labels.keys()
    assert all(
        labels[label] > max(index for index, _ in circles)
        for label in labels
        if label in {"완료 8%", "부분 9%", "미확인 7%"}
    )


def test_partial_observation_rejects_unknown_state_and_unsupported_chart_policy():
    PdfRenderer(*pdf_font_paths())
    block = _line_chart()
    block["points"][0]["observation_state"] = "unknown"
    with pytest.raises(AppError) as error:
        draw(block, 400, {"show_legend": False})
    assert error.value.status == 422

    block = _line_chart()
    block["chart_kind"] = "waterfall"
    with pytest.raises(AppError) as error:
        draw(
            block,
            400,
            {
                "partial_observation_style": {
                    "background": "#F5EDE4",
                    "border_style": "dashed",
                }
            },
        )
    assert error.value.status == 422

    with pytest.raises(AppError) as error:
        validate_profile(
            {
                "version": 1,
                "charts": {"chart": {"legend_position": "bottom"}},
            },
            _chart_definition("bar", ("value",)),
        )
    assert error.value.status == 422


def test_chart_caption_spacing_uses_source_values_and_keeps_legacy_defaults():
    PdfRenderer(*pdf_font_paths())

    def caption_texts(chart):
        return {item.text: item for item in chart.contents if isinstance(item, String)}

    content = {"inner_title": "차트 제목", "subtitle": "분석 캡션"}
    styles = {
        "inner_title_style": {"font_size_pt": 14},
        "subtitle_style": {"font_size_pt": 8},
    }
    legacy = _with_captions(Drawing(400, 100), 400, {**content, **styles})
    explicit_legacy = _with_captions(
        Drawing(400, 100),
        400,
        {
            **content,
            **styles,
            "caption_inset_pt": 7.5,
            "caption_top_pt": 6,
            "caption_bottom_pt": 4,
        },
    )
    legacy_texts = caption_texts(legacy)
    explicit_legacy_texts = caption_texts(explicit_legacy)
    assert legacy.height == explicit_legacy.height == pytest.approx(138.4)
    assert {
        text: (item.x, item.y, item.textAnchor) for text, item in legacy_texts.items()
    } == {
        text: (item.x, item.y, item.textAnchor)
        for text, item in explicit_legacy_texts.items()
    }
    assert legacy_texts["차트 제목"].x == 7.5

    daily = _with_captions(
        Drawing(400, 100),
        400,
        {
            "subtitle": "분석 캡션",
            "subtitle_style": {"font_size_pt": 9},
            "caption_inset_pt": 0,
            "caption_top_pt": 1.38,
            "caption_bottom_pt": 14.2,
        },
    )
    hourly = _with_captions(
        Drawing(400, 100),
        400,
        {
            "subtitle": "분석 캡션",
            "subtitle_style": {"font_size_pt": 9},
            "caption_inset_pt": 0,
            "caption_top_pt": 1.38,
            "caption_bottom_pt": 16.2,
        },
    )
    assert caption_texts(daily)["분석 캡션"].x == 0
    assert caption_texts(daily)["분석 캡션"].y - 100 == pytest.approx(16)
    assert caption_texts(hourly)["분석 캡션"].y - 100 == pytest.approx(18)
    assert daily.height - 100 == pytest.approx(1.38 + 14.2 + 10.8)
    assert hourly.height - 100 == pytest.approx(1.38 + 16.2 + 10.8)


def test_calendar_line_ticks_use_day_multiples_and_explicit_source_style():
    from reportlab.graphics.shapes import Circle
    from reportlab.lib.colors import HexColor

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "series_labels": ["위험 점수"],
        "points": [
            {
                "id": f"day-{day}",
                "x": f"2025-06-{day:02}",
                "ys": [str(day)],
            }
            for day in range(1, 31)
        ],
    }
    policy = {
        "show_legend": False,
        "y_scale": {"min": 0, "max": 100},
        "x_date_presentation": "month_day_slash",
        "x_tick_calendar_days": 5,
        "x_tick_style": {
            "font_size_pt": 7,
            "foreground": "#536C7C",
            "bold": False,
        },
    }

    chart = draw(block, 500, policy)
    date_labels = [
        item
        for item in chart.contents
        if isinstance(item, String) and item.text.startswith("06/")
    ]
    assert [item.text for item in date_labels] == [
        "06/01",
        "06/05",
        "06/10",
        "06/15",
        "06/20",
        "06/25",
        "06/30",
    ]
    assert all(
        item.fontSize == 7
        and item.fontName == "NotoSansKR"
        and item.fillColor == HexColor("#536C7C")
        for item in date_labels
    )
    assert len([item for item in chart.contents if isinstance(item, Circle)]) == 30


def test_bar_padded_day_ticks_keep_iso_date_rows_order_and_values():
    from copy import deepcopy

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "chart_kind": "bar",
        "x_label": "일",
        "y_label": "관측 수",
        "series_labels": ["관측 수"],
        "points": [
            {"id": f"day-{day}", "x": f"2025-07-{day:02}", "ys": [str(day)]}
            for day in range(1, 32)
        ],
    }
    original = deepcopy(block)
    policy = {
        "show_legend": False,
        "x_date_presentation": "day_of_month_padded",
        "x_tick_stride": 5,
    }
    validate_profile(
        {"version": 1, "charts": {"chart": policy}},
        _chart_definition("bar", ("value",)),
    )
    chart = draw(block, 500, policy)

    expected_ticks = ["01", "06", "11", "16", "21", "26", "31"]
    date_ticks = [
        item.text
        for item in chart.contents
        if isinstance(item, String) and item.text in expected_ticks and item.x > 48
    ]
    bars = [item for item in chart.contents if isinstance(item, Rect)]

    assert date_ticks == expected_ticks
    assert len(bars) == len(block["points"])
    assert [bar.x for bar in bars] == sorted(bar.x for bar in bars)
    assert [bar.height for bar in bars] == sorted(bar.height for bar in bars)
    assert block == original


def test_calendar_month_ticks_use_year_month_labels_and_keep_all_points():
    from reportlab.graphics.shapes import Circle

    PdfRenderer(*pdf_font_paths())
    dates = [
        f"{year:04d}-{month:02d}" for year in (2024, 2025) for month in range(1, 13)
    ]
    block = {
        **_line_chart(),
        "series_labels": ["거래액"],
        "points": [
            {"id": f"month-{index}", "x": value, "ys": [str(index)]}
            for index, value in enumerate(dates)
        ],
    }
    chart = draw(
        block,
        500,
        {
            "show_legend": False,
            "y_scale": {"min": 0, "max": 24},
            "x_date_presentation": "year_month_short",
            "x_tick_calendar_months": 3,
        },
    )
    date_labels = [
        item.text
        for item in chart.contents
        if isinstance(item, String) and len(item.text) == 5 and item.text[2] == "-"
    ]

    assert date_labels == [
        "24-01",
        "24-04",
        "24-07",
        "24-10",
        "25-01",
        "25-04",
        "25-07",
        "25-10",
        "25-12",
    ]
    assert len([item for item in chart.contents if isinstance(item, Circle)]) == 24


def test_calendar_month_ticks_keep_actual_partial_months_and_label_each_bucket_once():
    from reportlab.graphics.shapes import Circle

    PdfRenderer(*pdf_font_paths())
    dates = [
        "2023-11-30",
        "2024-01-01",
        "2024-05-02",
        "2024-05-24",
        "2024-07-31",
        "2025-04-15",
    ]
    block = {
        **_line_chart(),
        "series_labels": ["거래액"],
        "points": [
            {"id": f"date-{index}", "x": value, "ys": [str(index)]}
            for index, value in enumerate(dates)
        ],
    }
    chart = draw(
        block,
        500,
        {
            "show_legend": False,
            "y_scale": {"min": 0, "max": 6},
            "x_date_presentation": "year_month_short",
            "x_tick_calendar_months": 4,
        },
    )
    date_labels = [
        item.text
        for item in chart.contents
        if isinstance(item, String) and len(item.text) == 5 and item.text[2] == "-"
    ]

    assert date_labels == ["23-11", "24-01", "24-05", "25-04"]
    assert len([item for item in chart.contents if isinstance(item, Circle)]) == len(
        dates
    )


def test_year_month_presentation_rejects_invalid_month_and_calendar_option_combinations():
    profile = {
        "version": 1,
        "charts": {
            "chart": {
                "x_date_presentation": "year_month_short",
                "x_tick_calendar_months": 3,
            }
        },
    }
    validate_profile(profile, _chart_definition("line", ("value",)))

    for invalid_policy in (
        {"x_date_presentation": "month_day_slash", "x_tick_calendar_months": 3},
        {"x_date_presentation": "year_month_short", "x_tick_calendar_days": 3},
        {"x_date_presentation": "year_month_short", "x_tick_calendar_months": 0},
    ):
        with pytest.raises(AppError):
            validate_profile(
                {"version": 1, "charts": {"chart": invalid_policy}},
                _chart_definition("line", ("value",)),
            )

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "points": [{"id": "bad-month", "x": "2024-13", "ys": [1]}],
    }
    with pytest.raises(AppError) as error:
        draw(
            block,
            400,
            {
                "x_date_presentation": "year_month_short",
                "x_tick_calendar_months": 3,
            },
        )
    assert error.value.status == 422


def test_hidden_line_x_title_keeps_ticks_and_points_without_reserved_title_space():
    from reportlab.graphics.shapes import Circle
    from reportlab.pdfbase.pdfmetrics import stringWidth

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "series_labels": ["위험 점수"],
        "points": [
            {"id": f"day-{day}", "x": f"2025-06-{day:02}", "ys": [str(day)]}
            for day in range(1, 31)
        ],
    }
    policy = {
        "height_pt": 166,
        "show_legend": False,
        "y_scale": {"min": 0, "max": 100},
        "x_date_presentation": "month_day_slash",
        "x_tick_calendar_days": 5,
        "x_tick_style": {"font_size_pt": 7, "foreground": "#536C7C"},
        "plot_margins_pt": {"left": 30, "right": 5, "top": 14, "bottom": 32},
        "line_point_inset_pt": 3,
    }
    visible = draw(block, 525.2756, policy)
    hidden = draw(block, 525.2756, {**policy, "show_x_label": False})

    visible_labels = [
        item
        for item in visible.contents
        if isinstance(item, String) and item.text.startswith("06/")
    ]
    hidden_labels = [
        item
        for item in hidden.contents
        if isinstance(item, String) and item.text.startswith("06/")
    ]
    visible_text = [item.text for item in visible.contents if isinstance(item, String)]
    hidden_text = [item.text for item in hidden.contents if isinstance(item, String)]
    assert block["x_label"] in visible_text
    assert block["x_label"] not in hidden_text
    assert [item.text for item in hidden_labels] == [
        item.text for item in visible_labels
    ]
    assert hidden_labels[0].x == pytest.approx(33)
    right_margin = max(
        5,
        stringWidth("06/30", "NotoSansKR", 7) / 2 - 3 + 0.34,
    )
    right_plot = 525.2756 - right_margin
    last_center = right_plot - 3
    assert hidden_labels[-1].x == pytest.approx(last_center)
    circles = [item for item in hidden.contents if isinstance(item, Circle)]
    assert len(circles) == 30
    assert circles[0].cx == pytest.approx(33)
    assert circles[-1].cx == pytest.approx(last_center)
    plot_gridlines = [
        item
        for item in hidden.contents
        if isinstance(item, Line)
        and item.x1 == pytest.approx(30)
        and item.x2 == pytest.approx(right_plot)
        and item.y1 == pytest.approx(item.y2)
    ]
    assert sorted(item.y1 for item in plot_gridlines) == pytest.approx(
        [32, 62, 92, 122, 152]
    )
    assert block["x_label"] == "기간"


def test_calendar_line_ticks_follow_partial_multi_month_dates():
    from reportlab.graphics.shapes import Circle

    PdfRenderer(*pdf_font_paths())
    dates = [
        "2025-05-29",
        "2025-05-30",
        "2025-05-31",
        "2025-06-01",
        "2025-06-05",
        "2025-06-30",
        "2025-07-01",
        "2025-07-05",
        "2025-07-10",
        "2025-07-31",
        "2025-08-01",
    ]
    block = {
        **_line_chart(),
        "series_labels": ["위험 점수"],
        "points": [
            {"id": f"date-{index}", "x": value, "ys": [str(index)]}
            for index, value in enumerate(dates)
        ],
    }

    chart = draw(
        block,
        500,
        {
            "show_legend": False,
            "y_scale": {"min": 0, "max": 100},
            "x_date_presentation": "month_day_slash",
            "x_tick_calendar_days": 5,
        },
    )
    date_labels = [
        item.text
        for item in chart.contents
        if isinstance(item, String) and "/" in item.text
    ]
    assert date_labels == [
        "05/29",
        "05/30",
        "06/05",
        "06/30",
        "07/05",
        "07/10",
        "08/01",
    ]
    assert len([item for item in chart.contents if isinstance(item, Circle)]) == len(
        dates
    )


def test_calendar_line_rejects_invalid_iso_dates():
    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "points": [{"id": "invalid", "x": "2025-06-31", "ys": [42]}],
    }

    with pytest.raises(AppError) as error:
        draw(
            block,
            400,
            {
                "x_date_presentation": "month_day_slash",
                "x_tick_calendar_days": 5,
            },
        )

    assert error.value.status == 422


@pytest.mark.parametrize(
    ("minimum", "maximum", "expected"),
    [
        (-1.6, 1.6, ["-1.6", "-0.8", "0", "0.8", "1.6"]),
        (-0.08, 0.08, ["-0.08", "-0.04", "0", "0.04", "0.08"]),
    ],
)
def test_fixed_axis_labels_preserve_unique_tick_precision(minimum, maximum, expected):
    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "points": [
            {"id": "a", "x": "A", "ys": [str(minimum)]},
            {"id": "b", "x": "B", "ys": [str(maximum)]},
        ],
        "series_labels": ["관측"],
    }
    chart = draw(
        block, 400, {"y_scale": {"min": minimum, "max": maximum}, "show_legend": False}
    )
    texts = [item.text for item in chart.contents if isinstance(item, String)]
    assert texts[:5] == expected


def test_horizontal_axis_labels_preserve_unique_small_ticks():
    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "chart_kind": "bar",
        "points": [
            {"id": "a", "x": "A", "ys": ["0.08"]},
            {"id": "b", "x": "B", "ys": ["0.04"]},
        ],
        "series_labels": ["관측"],
    }
    chart = draw(block, 400, {"render_mode": "horizontal_bar", "show_legend": False})
    texts = [item.text for item in chart.contents if isinstance(item, String)]
    assert texts[:5] == ["0", "0.02", "0.04", "0.06", "0.08"]


def test_bar_category_suffix_is_measured_and_x_title_can_be_hidden():
    import re

    from reportlab.graphics.shapes import Rect

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "chart_kind": "bar",
        "x_label": "시간대",
        "points": [
            {"id": f"hour-{hour}", "x": str(hour), "ys": ["0.5"]}
            for hour in range(10, 20)
        ],
        "series_labels": ["방문 수"],
    }
    base_policy = {"show_legend": False, "show_x_label": False}
    plain = draw(block, 150, base_policy)
    suffixed = draw(block, 150, {**base_policy, "x_value_suffix": "시"})

    def category_ticks(chart):
        return [
            item.text
            for item in chart.contents
            if isinstance(item, String) and re.fullmatch(r"\d{2}(?:시)?", item.text)
        ]

    plain_ticks = category_ticks(plain)
    suffixed_ticks = category_ticks(suffixed)
    assert plain_ticks and all(label.isdigit() for label in plain_ticks)
    assert suffixed_ticks and all(label.endswith("시") for label in suffixed_ticks)
    assert len(suffixed_ticks) < len(plain_ticks)
    assert all(
        item.text != block["x_label"]
        for item in suffixed.contents
        if isinstance(item, String)
    )
    assert len([item for item in suffixed.contents if isinstance(item, Rect)]) == len(
        block["points"]
    )
    assert [point["x"] for point in block["points"]] == [
        str(hour) for hour in range(10, 20)
    ]


def test_explicit_source_line_plot_uses_full_grid_width_and_edge_point_centers():
    from reportlab.graphics.shapes import Circle, Line

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "series_labels": ["기기 점유율"],
        "points": [
            {"id": f"day-{day}", "x": f"06/{day:02}", "ys": [str(day)]}
            for day in range(1, 8)
        ],
    }
    chart = draw(
        block,
        515.2756,
        {
            "height_pt": 149,
            "show_legend": False,
            "show_x_label": False,
            "plot_margins_pt": {
                "left": 36,
                "right": 12,
                "top": 12,
                "bottom": 23,
            },
            "line_point_inset_pt": 0,
        },
    )
    grid_lines = [
        item
        for item in chart.contents
        if isinstance(item, Line) and abs(item.y1 - item.y2) < 1e-6
    ]
    markers = [item for item in chart.contents if isinstance(item, Circle)]

    assert chart.height == pytest.approx(149)
    assert min(item.x1 for item in grid_lines) == pytest.approx(36)
    assert max(item.x2 for item in grid_lines) == pytest.approx(503.2756)
    assert [item.cx for item in markers] == pytest.approx(
        [36 + index * (467.2756 / 6) for index in range(7)]
    )


def test_explicit_edge_line_ticks_grow_only_the_margin_needed_for_glyph_ink():
    from reportlab.graphics.shapes import Line
    from reportlab.pdfbase.pdfmetrics import stringWidth

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "series_labels": ["위험 점수"],
        "points": [
            {"id": f"day-{day}", "x": f"2025-06-{day:02}", "ys": [str(day)]}
            for day in range(1, 31)
        ],
    }
    width = 525.2756
    tick_size = 7
    inset = 3
    chart = draw(
        block,
        width,
        {
            "height_pt": 166,
            "show_legend": False,
            "show_x_label": False,
            "plot_margins_pt": {"left": 30, "right": 5, "top": 14, "bottom": 32},
            "line_point_inset_pt": inset,
            "x_date_presentation": "month_day_slash",
            "x_tick_calendar_days": 5,
            "x_tick_style": {"font_size_pt": tick_size},
        },
    )
    right_edge = max(
        item.x2
        for item in chart.contents
        if isinstance(item, Line) and abs(item.y1 - item.y2) < 1e-6
    )
    final_tick = next(
        item
        for item in chart.contents
        if isinstance(item, String) and item.text == "06/30"
    )
    expected_margin = stringWidth("06/30", "NotoSansKR", tick_size) / 2 - inset + 0.34

    assert expected_margin > 5
    assert width - right_edge == pytest.approx(expected_margin)
    assert final_tick.x == pytest.approx(right_edge - inset)
    assert width - (
        final_tick.x + stringWidth("06/30", "NotoSansKR", tick_size) / 2
    ) == pytest.approx(0.34)


def test_explicit_source_bar_ratio_centers_bar_ticks_and_values_without_changing_default():
    from reportlab.graphics.shapes import Rect

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "chart_kind": "bar",
        "x_label": "시간대",
        "series_labels": ["방문 수"],
        "points": [
            {"id": f"hour-{hour}", "x": str(hour), "ys": [str(value)]}
            for hour, value in zip(range(10, 19), (1, 3, 5, 7, 9, 11, 13, 15, 17))
        ],
    }
    policy = {
        "height_pt": 139,
        "show_legend": False,
        "show_x_label": False,
        "show_value_labels": True,
        "x_value_suffix": "시",
        "y_tick_style": {"font_size_pt": 7.7},
        "plot_margins_pt": {"left": 28, "right": 0, "top": 9, "bottom": 20},
        "bar_width_ratio": 0.62,
    }
    chart = draw(block, 515.2756, policy)
    legacy = draw(block, 515.2756, {"show_legend": False})
    bars = [item for item in chart.contents if isinstance(item, Rect)]
    legacy_bars = [item for item in legacy.contents if isinstance(item, Rect)]
    category_ticks = [
        item
        for item in chart.contents
        if isinstance(item, String) and item.text.endswith("시")
    ]
    data_values = {str(value) for value in (1, 3, 5, 7, 9, 11, 13, 15, 17)}
    value_labels = [
        item
        for item in chart.contents
        if (
            isinstance(item, String)
            and item.text in data_values
            and item.y > 20
            and item.x > 28
        )
    ]
    source_slot_width = 487.2756 / 9
    expected_centers = [28 + source_slot_width * (index + 0.5) for index in range(9)]

    assert chart.height == pytest.approx(139)
    assert [item.width for item in bars] == pytest.approx(
        [source_slot_width * 0.62] * 9
    )
    assert [item.x + item.width / 2 for item in bars] == pytest.approx(expected_centers)
    assert [item.x for item in category_ticks] == pytest.approx(expected_centers)
    assert [item.x for item in value_labels] == pytest.approx(expected_centers)
    assert [item.width for item in legacy_bars] == pytest.approx([18] * 9)


def test_explicit_source_bar_margins_grow_for_long_axis_ticks():
    from reportlab.graphics.shapes import Line

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "chart_kind": "bar",
        "points": [{"id": "large", "x": "10", "ys": ["1234567"]}],
        "series_labels": ["방문 수"],
    }
    chart = draw(
        block,
        515.2756,
        {
            "height_pt": 139,
            "show_legend": False,
            "show_x_label": False,
            "plot_margins_pt": {"left": 28, "right": 0, "top": 9, "bottom": 20},
            "bar_width_ratio": 0.62,
            "axis_contract": {"y": {"bounds": [0, None], "integral": True}},
        },
    )
    left_edge = min(
        item.x1
        for item in chart.contents
        if isinstance(item, Line) and abs(item.y1 - item.y2) < 1e-6
    )

    assert left_edge > 28
    assert chart.width - left_edge > 100


def test_stacked_bar_axis_uses_signed_cumulative_endpoints():
    from reportlab.graphics.shapes import String

    PdfRenderer(*pdf_font_paths())
    chart = _cumulative_chart(
        "stacked_bar",
        [{"id": "mixed", "x": "묶음", "ys": ["70", "30", "-20", "-30"]}],
        ["양수1", "양수2", "음수1", "음수2"],
    )
    policy = {
        "show_legend": False,
        "axis_contract": {"y": {"target_intervals": 6}},
    }
    validate_profile(
        {"version": 1, "charts": {"chart": policy}},
        _chart_definition("stacked_bar", ("first", "second", "third", "fourth")),
    )

    drawing = draw(chart, 440, policy)
    labels = {item.text for item in drawing.contents if isinstance(item, String)}

    assert {"-75", "-50", "100", "125"} <= labels
    assert "-60" not in labels and "80" not in labels


def test_waterfall_axis_uses_running_levels_not_delta_magnitudes():
    from reportlab.graphics.shapes import String

    PdfRenderer(*pdf_font_paths())
    chart = _cumulative_chart(
        "waterfall",
        [
            {"id": "opening", "x": "시작", "ys": ["0", "80", "80"]},
            {"id": "change", "x": "변경", "ys": ["80", "-20", "-100"]},
            {"id": "closing", "x": "종료", "ys": ["0", "-20", "-20"]},
        ],
        ["시작", "끝", "변화"],
    )
    policy = {
        "show_legend": False,
        "axis_contract": {"y": {"target_intervals": 6}},
    }
    validate_profile(
        {"version": 1, "charts": {"chart": policy}},
        _chart_definition("waterfall", ("start", "end", "amount")),
    )

    drawing = draw(chart, 440, policy)
    labels = {item.text for item in drawing.contents if isinstance(item, String)}

    assert {"-40", "0", "80", "100"} <= labels
    assert "-150" not in labels and "150" not in labels


def test_waterfall_value_labels_use_profile_precision_and_grouping():
    chart = _cumulative_chart(
        "waterfall",
        [
            {
                "id": "start",
                "x": "당월 비용",
                "ys": ["0", "134607.6429", "134607.6429"],
            },
            {
                "id": "storage",
                "x": "스토리지 절감",
                "ys": ["134607.6429", "128629.28932", "-5978.35358"],
            },
            {
                "id": "compute",
                "x": "컴퓨팅 절감",
                "ys": ["128629.28932", "126701.97932", "-1927.31"],
            },
            {
                "id": "end",
                "x": "가정 적용 후",
                "ys": ["0", "126701.97932", "126701.97932"],
            },
        ],
        ["시작", "끝", "변화"],
    )
    policy = {
        "value_fixed_decimals": 2,
        "value_thousands_separator": True,
        "axis_contract": {"y": {"bounds": [0, None]}},
    }
    validate_profile(
        {"version": 1, "charts": {"chart": policy}},
        _chart_definition("waterfall", ("start", "end", "amount")),
    )

    drawing = draw(chart, 440, policy)
    labels = {item.text for item in drawing.contents if isinstance(item, String)}

    assert {"134,607.64", "-5,978.35", "-1,927.31", "126,701.98"} <= labels


@pytest.mark.parametrize("chart_kind", ["composition", "heatmap"])
def test_cumulative_axis_contract_stays_rejected_for_unsupported_chart_kinds(
    chart_kind,
):
    with pytest.raises(AppError) as error:
        validate_profile(
            {
                "version": 1,
                "charts": {"chart": {"axis_contract": {"y": {}}}},
            },
            _chart_definition(chart_kind),
        )

    assert error.value.status == 422


def test_inline_bars_accepts_only_an_explicit_x_axis_contract():
    validate_profile(
        {
            "version": 1,
            "charts": {"chart": {"axis_contract": {"x": {"bounds": [None, None]}}}},
        },
        _chart_definition("inline_bars"),
    )

    with pytest.raises(AppError) as error:
        validate_profile(
            {"version": 1, "charts": {"chart": {"axis_contract": {"y": {}}}}},
            _chart_definition("inline_bars"),
        )

    assert error.value.status == 422


@pytest.mark.parametrize(
    "policy",
    [
        {"line_styles": ["solid"]},
        {"line_styles": ["solid", "dashed"], "render_mode": "bar"},
    ],
)
def test_chart_profile_rejects_mismatched_or_non_line_series_styles(policy):
    with pytest.raises(AppError) as error:
        validate_profile(
            {"version": 1, "charts": {"chart": policy}}, _chart_definition()
        )

    assert error.value.status == 422


@pytest.mark.parametrize(
    "policy",
    [
        {"y_bands": [{"min": 0, "max": 50, "color": "#EEEEEE"}]},
        {
            "y_scale": {"min": 0, "max": 100},
            "y_bands": [
                {"min": 0, "max": 60, "color": "#EEEEEE"},
                {"min": 50, "max": 75, "color": "#DDDDDD"},
            ],
        },
        {
            "y_scale": {"min": 0, "max": 100},
            "y_bands": [{"min": -1, "max": 20, "color": "#EEEEEE"}],
        },
    ],
)
def test_chart_profile_rejects_unscaled_overlapping_or_out_of_range_bands(policy):
    with pytest.raises(AppError) as error:
        validate_profile(
            {"version": 1, "charts": {"chart": policy}}, _chart_definition()
        )

    assert error.value.status == 422


def test_chart_draws_y_bands_before_series_and_uses_declared_dash_styles():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    policy = {
        "height_pt": 100,
        "palette": ["#006E70", "#8DA0AA"],
        "line_styles": ["solid", "dashed"],
        "y_scale": {"min": 0, "max": 10},
        "y_bands": [
            {"min": 0, "max": 5, "color": "#EEF6F3"},
            {"min": 5, "max": 10, "color": "#F7E7EC"},
        ],
        "show_legend": False,
    }

    chart = draw(_line_chart(), 400, policy)

    assert isinstance(chart.contents[0], Rect)
    assert isinstance(chart.contents[1], Rect)
    assert any(
        isinstance(item, Line) and item.strokeDashArray == [4, 3]
        for item in chart.contents
    )


def test_composition_bar_legend_uses_verified_counts_and_half_up_shares():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    block = {
        "id": "composition",
        "kind": "chart",
        "chart_kind": "composition",
        "style": {},
        "points": [
            {"id": "lt2", "x": "2분 미만", "ys": ["1"]},
            {"id": "2_5", "x": "2~5분 미만", "ys": ["1"]},
            {"id": "5_10", "x": "5~10분 미만", "ys": ["1"]},
            {"id": "10_plus", "x": "10분 이상", "ys": ["3"]},
        ],
        "series_labels": [],
        "x_label": "",
        "y_label": "",
    }

    chart = draw(
        block,
        500,
        {
            "height_pt": 20,
            "render_mode": "composition_bar",
            "show_legend": True,
            "palette": ["#8DA0AA", "#436F9A", "#526F70", "#007F83"],
        },
    )

    labels = [item.text for item in chart.contents if isinstance(item, String)]
    assert "2분 미만 1건 · 16.7%" in labels
    assert "2~5분 미만 1건 · 16.7%" in labels
    assert "10분 이상 3건 · 50%" in labels
    assert chart.height > 20


def test_profile_projects_only_visible_footer_blocks_and_new_masthead_fields():
    profile = {
        "version": 1,
        "header_right_text": "02 / INSIGHT",
        "header_right_style": {"font_size_pt": 8},
        "page_number_format": "padded_page_total",
        "footer_block_ids": ["source", "hidden"],
        "rows": [
            {
                "page_break_before": True,
                "header_right_text": "02 / INSIGHT",
                "regions": [{"width_pct": 100, "block_ids": ["body", "hidden"]}],
            }
        ],
    }
    blocks = [
        {"id": "body", "kind": "fixed"},
        {"id": "source", "kind": "field"},
    ]

    result = project_profile(profile, blocks, ordered=False)

    assert result["footer_block_ids"] == ["source"]
    assert result["header_right_text"] == "02 / INSIGHT"
    assert result["header_right_style"] == {"font_size_pt": 8}
    assert result["page_number_format"] == "padded_page_total"
    assert result["rows"][0]["header_right_text"] == "02 / INSIGHT"
    assert result["rows"][0]["regions"][0]["block_ids"] == ["body"]
    hidden_footer = project_profile(
        {**profile, "footer_block_ids": ["hidden"]}, blocks, ordered=False
    )
    assert "footer_block_ids" not in hidden_footer


@pytest.mark.parametrize(
    ("footer_ids", "title_block_id", "regions"),
    [
        (["chart"], None, []),
        (["footer"], "footer", []),
        (["footer"], None, [{"width_pct": 100, "block_ids": ["footer"]}]),
    ],
)
def test_footer_blocks_must_be_fixed_or_field_and_not_duplicated(
    footer_ids, title_block_id, regions
):
    definition = {
        "blocks": [
            *(_chart_definition()["blocks"]),
            {"id": "footer", "kind": "fixed"},
        ]
    }
    profile = {"version": 1, "footer_block_ids": footer_ids}
    if title_block_id:
        profile["title_block_id"] = title_block_id
    if regions:
        profile["rows"] = [{"regions": regions}]

    with pytest.raises(AppError) as error:
        validate_profile(profile, definition)

    assert error.value.status == 422


def test_inline_region_requires_only_fixed_or_field_blocks():
    profile = {
        "version": 1,
        "rows": [
            {"regions": [{"width_pct": 100, "block_ids": ["chart"], "flow": "inline"}]}
        ],
    }

    with pytest.raises(AppError) as error:
        validate_profile(profile, _chart_definition())

    assert error.value.status == 422


class _RecordingCanvas:
    def __init__(self):
        self.round_rects = []
        self.rects = []

    def saveState(self):
        pass

    def restoreState(self):
        pass

    def setFillColor(self, color):
        pass

    def setStrokeColor(self, color):
        pass

    def setLineWidth(self, width):
        pass

    def setDash(self, dash):
        pass

    def roundRect(self, *args, **kwargs):
        self.round_rects.append((args, kwargs))

    def rect(self, *args, **kwargs):
        self.rects.append((args, kwargs))


def test_region_decoration_defaults_to_unframed_and_draws_explicit_source_style():
    canvas = _RecordingCanvas()
    regions = ParallelRegions(
        (
            Region(
                width=200,
                content=(),
                background="#EEF6F3",
                border_color="#D5E0E5",
                border_width=0.65,
                corner_radius=5,
                left_rule_color="#177D85",
                left_rule_width=3.5,
            ),
        ),
        gap=0,
    )
    regions.canv = canvas
    regions.height = 60

    regions.draw()

    assert [kwargs["stroke"] for _, kwargs in canvas.round_rects] == [0, 1]
    assert len(canvas.rects) == 1
    assert canvas.rects[0][0] == pytest.approx((0.325, 0.325, 3.5, 59.35))

    plain_canvas = _RecordingCanvas()
    plain = ParallelRegions(
        (Region(200, (), border_color="#D5E0E5", left_rule_color="#177D85"),),
        gap=0,
    )
    plain.canv = plain_canvas
    plain.height = 60
    plain.draw()
    assert not plain_canvas.round_rects and not plain_canvas.rects


def test_bounded_left_rule_uses_top_origin_without_changing_region_height():
    mapped = list(
        _region_row(
            PdfRenderer(*pdf_font_paths()),
            {
                "caption": {
                    "id": "caption",
                    "kind": "fixed",
                    "title": "",
                    "text": "Section",
                    "level": "paragraph",
                    "style": {},
                }
            },
            200,
            {"theme": {"default_font_size_pt": 9}},
            {
                "regions": [
                    {
                        "width_pct": 100,
                        "block_ids": ["caption"],
                        "left_rule_width_pt": 3,
                        "left_rule_height_pt": 12,
                        "left_rule_top_pt": 3.84,
                    }
                ]
            },
        )
    )[0].regions[0]
    assert mapped.left_rule_height == 12
    assert mapped.left_rule_top == pytest.approx(3.84)

    canvas = _RecordingCanvas()
    regions = ParallelRegions(
        (
            Region(
                width=200,
                content=(),
                minimum_height=60,
                left_rule_color="#177D85",
                left_rule_width=3,
                left_rule_height=12,
                left_rule_top=3.84,
            ),
        ),
        gap=0,
    )
    regions.canv = canvas

    assert regions.wrap(200, 100) == (200, 60)
    regions.draw()

    assert canvas.rects[0][0] == pytest.approx((0, 44.16, 3, 12))


def test_bounded_left_rule_clamps_to_region_inset_and_rejects_invalid_bounds():
    canvas = _RecordingCanvas()
    regions = ParallelRegions(
        (
            Region(
                width=200,
                content=(),
                minimum_height=10,
                border_width=2,
                corner_radius=2,
                left_rule_color="#177D85",
                left_rule_width=3,
                left_rule_height=12,
                left_rule_top=3,
            ),
        ),
        gap=0,
    )
    regions.canv = canvas
    regions.wrap(200, 100)
    regions.draw()

    assert canvas.rects[0][0] == pytest.approx((1, 1, 3, 5))


@pytest.mark.parametrize(("height", "top"), [(1, 0), (700, 700)])
def test_region_accepts_documented_left_rule_boundaries(height, top):
    region = Region(
        width=200,
        content=(),
        left_rule_width=3,
        left_rule_height=height,
        left_rule_top=top,
    )

    assert region.left_rule_height == height
    assert region.left_rule_top == top


@pytest.mark.parametrize(
    ("height", "top"),
    [
        (0, None),
        (701, None),
        (float("nan"), None),
        (float("inf"), None),
        (True, None),
        (12, -1),
        (12, 701),
        (12, float("nan")),
        (12, float("inf")),
        (12, True),
    ],
)
def test_region_rejects_invalid_left_rule_bounds(height, top):
    with pytest.raises(AppError) as error:
        Region(
            width=200,
            content=(),
            left_rule_width=3,
            left_rule_height=height,
            left_rule_top=top,
        )

    assert error.value.status == 422


def test_inline_bars_remain_a_paginated_table():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    block = {
        "id": "inline",
        "kind": "chart",
        "chart_kind": "inline_bars",
        "style": {},
        "points": [{"id": "p", "x": "a", "ys": ["1"]}],
        "series_labels": ["값"],
        "x_label": "항목",
        "y_label": "값",
    }
    assert draw(block, 400, {}) is not None


def test_labeled_inline_bars_render_as_compact_source_style_chart():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "inline",
        "kind": "chart",
        "chart_kind": "inline_bars",
        "style": {},
        "points": [
            {
                "id": "conservative",
                "x": "보수",
                "ys": ["2989.17679", "1284.87388"],
                "series": "5% / 10%",
                "label": "4,274.05",
                "secondary_label": "3.18%",
            },
            {
                "id": "basic",
                "x": "기본",
                "ys": ["5978.35358", "1927.31082"],
                "series": "10% / 15%",
                "label": "7,905.66",
                "secondary_label": "5.87%",
            },
            {
                "id": "aggressive",
                "x": "공격",
                "ys": ["8967.53037", "2569.74776"],
                "series": "15% / 20%",
                "label": "11,537.28",
                "secondary_label": "8.57%",
            },
        ],
        "series_labels": ["standard", "Dev·Stage EC2·DB"],
        "x_label": "시나리오",
        "y_label": "원본 cost 단위",
    }
    policy = {
        "height_pt": 90,
        "show_legend": True,
        "palette": ["#2869A9", "#008B80"],
        "axis_contract": {"x": {"bounds": [None, None]}},
    }

    compact = draw(block, 519, policy)

    assert isinstance(compact, Drawing)
    texts = [shape.text for shape in compact.contents if isinstance(shape, String)]
    assert {
        "보수",
        "5% / 10%",
        "4,274.05",
        "3.18%",
        "기본",
        "10% / 15%",
        "7,905.66",
        "5.87%",
        "공격",
        "15% / 20%",
        "11,537.28",
        "8.57%",
        "standard",
        "Dev·Stage EC2·DB",
    } <= set(texts)

    def text_box(label):
        shape = next(
            item
            for item in compact.contents
            if isinstance(item, String) and item.text == label
        )
        return _glyph_text_box(
            shape.x,
            shape.y,
            shape.text,
            shape.fontName,
            shape.fontSize,
            anchor=shape.textAnchor,
        )

    last_row_boxes = [
        text_box(label) for label in ("공격", "15% / 20%", "11,537.28", "8.57%")
    ]
    legend_boxes = [text_box(label) for label in ("standard", "Dev·Stage EC2·DB")]
    assert all(
        row_box[3] <= legend_box[1]
        or legend_box[3] <= row_box[1]
        or row_box[2] <= legend_box[0]
        or legend_box[2] <= row_box[0]
        for row_box in last_row_boxes
        for legend_box in legend_boxes
    )

    legacy = draw(block, 519, {"height_pt": 90})
    assert not isinstance(legacy, Drawing)


def test_labeled_inline_bars_keep_compact_mode_for_missing_labels_and_more_rows():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "inline",
        "kind": "chart",
        "chart_kind": "inline_bars",
        "style": {},
        "points": [
            {
                "id": "observed",
                "x": "상대적으로 아주 긴 범주 이름을 설명하는 레이블",
                "ys": ["4", "3"],
                "series": "5% / 10%",
                "label": None,
                "secondary_label": "",
            },
            {
                "id": "second",
                "x": "두 번째",
                "ys": ["2", "1"],
                "series": "10% / 15%",
                "label": "3.00",
                "secondary_label": "0.3%",
            },
            {
                "id": "third",
                "x": "세 번째",
                "ys": ["2", "1"],
                "series": "15% / 20%",
                "label": "3.00",
                "secondary_label": "0.3%",
            },
            {
                "id": "fourth",
                "x": "네 번째",
                "ys": ["2", "1"],
                "series": "20% / 25%",
                "label": "3.00",
                "secondary_label": "0.3%",
            },
        ],
        "series_labels": ["standard", "비운영 EC2 및 데이터베이스"],
        "x_label": "시나리오",
        "y_label": "비용",
    }

    compact = draw(block, 360, {"height_pt": 70, "show_legend": True})

    assert isinstance(compact, Drawing)
    assert compact.height > 70
    texts = [shape.text for shape in compact.contents if isinstance(shape, String)]
    assert "미관측" in texts
    assert "비율 미관측" in texts
    assert "상대적으로 아주 긴 범주" in texts
    assert "이름을 설명하는 레이블" in texts
    assert "네 번째" in texts
    assert "비운영 EC2 및 데이터베이스" in texts


def test_inline_bar_axis_contract_adds_headroom_without_changing_default_scale():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "inline",
        "kind": "chart",
        "chart_kind": "inline_bars",
        "style": {},
        "points": [
            {"id": "largest", "x": "largest", "ys": ["750"]},
            {"id": "smaller", "x": "smaller", "ys": ["250"]},
        ],
        "series_labels": ["count"],
        "x_label": "item",
        "y_label": "count",
    }

    def track_and_bar(policy):
        table = draw(block, 400, policy)
        drawing = table._cellvalues[1][1]
        bars = [shape for shape in drawing.contents if isinstance(shape, Rect)]
        return bars[0], bars[1]

    default_track, default_bar = track_and_bar({})
    assert default_bar.width == default_track.width

    contract_track, contract_bar = track_and_bar(
        {"axis_contract": {"x": {"bounds": [0, None], "integral": True}}}
    )

    assert contract_bar.width == pytest.approx(contract_track.width * 0.75)


def test_inline_bars_use_profile_palette_and_keep_default_palette():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "inline",
        "kind": "chart",
        "chart_kind": "inline_bars",
        "style": {},
        "points": [{"id": "stacked", "x": "stacked", "ys": ["10", "5"]}],
        "series_labels": ["standard", "nonprod"],
        "x_label": "item",
        "y_label": "amount",
    }
    table = draw(
        block,
        400,
        {"palette": ["#2869A9", "#008B80"]},
    )
    profile_drawing = table._cellvalues[1][1]
    profile_bars = [
        shape for shape in profile_drawing.contents if isinstance(shape, Rect)
    ][1:]

    assert [bar.fillColor.hexval() for bar in profile_bars] == [
        "0x2869a9",
        "0x008b80",
    ]

    default_table = draw(block, 400, {})
    default_drawing = default_table._cellvalues[1][1]
    default_bars = [
        shape for shape in default_drawing.contents if isinstance(shape, Rect)
    ][1:]

    assert [bar.fillColor.hexval() for bar in default_bars] == [
        "0x276c9f",
        "0x568557",
    ]


def test_inline_bar_value_labels_use_numeric_display_policy_and_keep_legacy_default():
    PdfRenderer(*pdf_font_paths())
    chart = _cumulative_chart(
        "inline_bars",
        [{"id": "cost", "x": "합계", "ys": ["134607.6429", "-5978.35358"]}],
        ["기준", "변화"],
    )
    policy = {
        "value_fixed_decimals": 2,
        "value_thousands_separator": True,
    }

    table = draw(chart, 420, policy)
    label_text = table._cellvalues[1][2].getPlainText()

    assert "134,607.64" in label_text
    assert "-5,978.35" in label_text

    signed_table = draw(
        chart,
        420,
        {**policy, "value_show_positive_sign": True},
    )
    signed_label_text = signed_table._cellvalues[1][2].getPlainText()
    assert "+134,607.64" in signed_label_text

    legacy_chart = _cumulative_chart(
        "inline_bars",
        [{"id": "legacy", "x": "합계", "ys": ["+1000.00", "-2.00"]}],
        ["기준", "변화"],
    )
    legacy_table = draw(legacy_chart, 420)
    legacy_text = legacy_table._cellvalues[1][2].getPlainText()
    assert "+1000" in legacy_text
    assert "-2" in legacy_text
    assert "1,000" not in legacy_text


def test_profiled_inline_bars_and_waterfall_accept_grouped_value_labels():
    policy = {
        "value_fixed_decimals": 2,
        "value_thousands_separator": True,
    }
    validate_profile(
        {"version": 1, "charts": {"chart": policy}},
        _chart_definition("inline_bars", ("value",)),
    )
    validate_profile(
        {"version": 1, "charts": {"chart": policy}},
        _chart_definition("waterfall", ("start", "end", "amount")),
    )


def test_signed_inline_bar_axis_contract_keeps_values_inside_both_sides_of_zero():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "inline",
        "kind": "chart",
        "chart_kind": "inline_bars",
        "style": {},
        "points": [{"id": "signed", "x": "signed", "ys": ["-750", "250"]}],
        "series_labels": ["cost down", "cost up"],
        "x_label": "item",
        "y_label": "amount",
    }
    table = draw(
        block,
        400,
        {"axis_contract": {"x": {"bounds": [None, None]}}},
    )
    drawing = table._cellvalues[1][1]
    bars = [shape for shape in drawing.contents if isinstance(shape, Rect)]
    zero_line = next(
        shape
        for shape in drawing.contents
        if isinstance(shape, Line) and shape.x1 == shape.x2
    )
    track = bars[0]

    assert len(bars) == 3
    assert bars[1].x > track.x
    assert bars[1].x + bars[1].width == zero_line.x1
    assert bars[2].x == zero_line.x1
    assert bars[2].x + bars[2].width < track.x + track.width


def test_horizontal_interval_draws_observed_bounds_and_median_in_rows():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "interval",
        "kind": "chart",
        "chart_kind": "interval",
        "style": {},
        "points": [
            {"id": "a", "x": "A", "ys": ["-3", "4", "1"]},
            {"id": "b", "x": "B", "ys": ["0", "2", "1"]},
        ],
        "series_labels": ["하한", "상한", "중앙값"],
        "x_label": "분야",
        "y_label": "변화 (%p)",
    }
    chart = draw(block, 400, {"render_mode": "horizontal_interval"})
    from reportlab.graphics.shapes import Circle

    dots = [item for item in chart.contents if isinstance(item, Circle)]
    assert len(dots) == 2 and dots[0].cy != dots[1].cy
    assert {item.text for item in chart.contents if isinstance(item, String)} >= {
        "A",
        "B",
        "변화 (%p)",
    }
    assert (
        draw({**block, "points": []}, 400, {"render_mode": "horizontal_interval"})
        is None
    )


def test_bubble_zero_x_keeps_numeric_axis_and_uses_labels_and_size_legend():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "bubble",
        "kind": "chart",
        "chart_kind": "bubble",
        "style": {},
        "points": [{"id": "a", "x": "0", "ys": ["4"], "size": "9", "series": "강의 A"}],
        "series_labels": ["중단율"],
        "x_label": "변화 (%p)",
        "y_label": "중단율 (%)",
    }
    chart = draw(block, 400, {"size_label": "시작수"})
    labels = [item.text for item in chart.contents if isinstance(item, String)]
    assert {"강의 A", "변화 (%p)", "중단율 (%)", "크기: 시작수", "0"} <= set(labels)


def test_composition_legend_uses_declared_value_unit():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "c",
        "kind": "chart",
        "chart_kind": "composition",
        "style": {},
        "points": [{"id": "a", "x": "비용", "ys": ["5"]}],
        "series_labels": [],
        "x_label": "",
        "y_label": "",
    }
    chart = draw(
        block,
        400,
        {"render_mode": "composition_bar", "show_legend": True, "value_suffix": "원"},
    )
    assert "비용 5원 · 100%" in [
        item.text for item in chart.contents if isinstance(item, String)
    ]


def test_bubble_large_observed_sizes_remain_visibly_distinct():
    from reportlab.graphics.shapes import Circle

    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "bubble",
        "kind": "chart",
        "chart_kind": "bubble",
        "style": {},
        "points": [
            {"id": "a", "x": "1", "ys": ["4"], "size": "1000", "series": "A"},
            {"id": "b", "x": "2", "ys": ["5"], "size": "4000", "series": "B"},
        ],
        "series_labels": ["rate"],
        "x_label": "x",
        "y_label": "y",
    }
    chart = draw(block, 400, {})
    radii = [item.r for item in chart.contents if isinstance(item, Circle)]
    assert radii == pytest.approx([8, 16])


def test_maximum_bar_highlights_all_ties():
    from reportlab.lib.colors import HexColor

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "chart_kind": "bar",
        "points": [
            {"id": "a", "x": "A", "ys": ["1"]},
            {"id": "b", "x": "B", "ys": ["3"]},
            {"id": "c", "x": "C", "ys": ["3"]},
        ],
        "series_labels": ["건수"],
    }
    chart = draw(block, 400, {"highlight_max_color": "#FF0000", "show_legend": False})
    bars = [shape for shape in chart.contents if isinstance(shape, Rect)]
    assert sum(shape.fillColor == HexColor("#FF0000") for shape in bars) == 2


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([1, 3, 3], [False, True, False]),
        ([0, 0], [False, False]),
        ([-2, -1], [False, False]),
        ([0, 1], [False, True]),
    ],
)
def test_first_positive_peak_highlight(values, expected):
    from reportlab.lib.colors import HexColor

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "chart_kind": "bar",
        "points": [
            {"id": str(index), "x": str(index), "ys": [str(value)]}
            for index, value in enumerate(values)
        ],
        "series_labels": ["건수"],
    }
    chart = draw(
        block,
        400,
        {
            "highlight_max_color": "#FF0000",
            "highlight_max_policy": "first_positive",
            "show_legend": False,
        },
    )
    bars = [shape for shape in chart.contents if isinstance(shape, Rect)]
    assert [shape.fillColor == HexColor("#FF0000") for shape in bars] == expected


def test_interval_color_uses_median_sign_not_interval_bound():
    from reportlab.graphics.shapes import Circle
    from reportlab.lib.colors import HexColor

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "chart_kind": "interval",
        "points": [
            {"id": "a", "x": "A", "ys": ["-3", "4", "-1"]},
            {"id": "b", "x": "B", "ys": ["-3", "4", "1"]},
            {"id": "c", "x": "C", "ys": ["-3", "4", "0"]},
        ],
        "series_labels": ["low", "high", "point"],
    }
    chart = draw(
        block,
        400,
        {
            "render_mode": "horizontal_interval",
            "interval_negative_color": "#AA0000",
            "interval_positive_color": "#0000AA",
        },
    )
    points = [shape for shape in chart.contents if isinstance(shape, Circle)]
    assert [shape.fillColor for shape in points[:2]] == [
        HexColor("#AA0000"),
        HexColor("#0000AA"),
    ]
    assert points[2].fillColor not in [HexColor("#AA0000"), HexColor("#0000AA")]


def test_point_bands_respect_thresholds_and_bubble_reference_highlight():
    from reportlab.graphics.shapes import Circle
    from reportlab.lib.colors import HexColor

    PdfRenderer(*pdf_font_paths())
    block = {
        **_line_chart(),
        "points": [
            {"id": "a", "x": "1", "ys": ["24"]},
            {"id": "b", "x": "2", "ys": ["25"]},
            {"id": "c", "x": "3", "ys": ["100"]},
        ],
        "series_labels": ["위험"],
    }
    bands = [
        {"min": 0, "max": 25, "color": "#00AA00"},
        {"min": 25, "max": 100, "color": "#AA0000"},
    ]
    chart = draw(
        block,
        400,
        {"y_scale": {"min": 0, "max": 100}, "point_bands": bands, "show_legend": False},
    )
    assert [
        shape.fillColor for shape in chart.contents if isinstance(shape, Circle)
    ] == [HexColor("#00AA00"), HexColor("#AA0000"), HexColor("#AA0000")]
    bubble = {
        **block,
        "chart_kind": "bubble",
        "points": [{**p, "size": "4"} for p in block["points"]],
    }
    chart = draw(
        bubble,
        400,
        {
            "y_reference_lines": [{"value": 25}],
            "reference_above_color": "#AA0000",
            "show_legend": False,
        },
    )
    assert [
        shape.fillColor == HexColor("#AA0000")
        for shape in chart.contents
        if isinstance(shape, Circle)
    ] == [False, True, True]


def test_point_bands_require_complete_nonoverlapping_scale():
    definition = _chart_definition("line", ("value",))
    for bands in (
        [
            {"min": 0, "max": 49, "color": "#000000"},
            {"min": 50, "max": 100, "color": "#FFFFFF"},
        ],
        [
            {"min": 0, "max": 75, "color": "#000000"},
            {"min": 50, "max": 100, "color": "#FFFFFF"},
        ],
    ):
        with pytest.raises(AppError):
            validate_profile(
                {
                    "version": 1,
                    "charts": {
                        "chart": {
                            "y_scale": {"min": 0, "max": 100},
                            "point_bands": bands,
                        }
                    },
                },
                definition,
            )


def test_reference_binding_projects_fact_without_exposing_internal_field():
    from uuid import uuid4

    from app.core.template_payload import FLOW_PRINT_LAYOUT
    from app.modules.report.bound_document import bind
    from app.modules.report.flow_body import empty_layout

    definition = {
        "fields": [
            {
                "field_id": "overall_numeric",
                "origin": "facts",
                "meaning": "overall",
                "value_type": "decimal",
                "unit": "percent",
                "required_for_completion": False,
            }
        ],
        "document_spec": {
            "page": {
                "size": "A4",
                "orientation": "portrait",
                "margin_pt": 36,
                "header": "",
                "footer": "",
                "page_numbers": False,
            },
            "default_style": {},
            "groups": [{"id": "main", "title": "Main"}],
            "blocks": [
                {
                    "id": "chart",
                    "kind": "chart",
                    "style": {},
                    "chart_kind": "bubble",
                    "visibility_group": "main",
                    "required_display": True,
                    "row_source": {"origin": "facts", "field_id": "points"},
                    "x_field": "x",
                    "y_fields": ["value"],
                    "size_field": "size",
                    "series_field": "series",
                    "series_labels": ["Value"],
                }
            ],
        },
    }
    definition[FLOW_PRINT_LAYOUT] = {
        "version": 1,
        "charts": {
            "chart": {
                "y_reference_binding": {"field_id": "overall_numeric", "label": "전체"}
            }
        },
    }
    data = {
        "facts": {
            "overall_numeric": 31.25,
            "points": {
                "order": ["point-1"],
                "rows": {
                    "point-1": {"x": "1", "value": 80, "size": 16, "series": "A"}
                },
            },
        },
        "authored": {},
        "authored_evidence": {},
    }
    args = {"revision_id": str(uuid4()), "template_id": str(uuid4()), "editable": True}
    document = bind(definition, {"layout_patch": empty_layout(), "data": data}, **args)
    policy = document["print_layout"]["charts"]["chart"]
    assert "y_reference_binding" not in policy
    assert policy["y_reference_lines"] == [{"value": 31.25, "label": "전체"}]
    assert (
        "y_reference_binding"
        in definition[FLOW_PRINT_LAYOUT]["charts"]["chart"]
    )
    data["facts"]["overall_numeric"] = None
    with pytest.raises(AppError):
        bind(definition, {"layout_patch": empty_layout(), "data": data}, **args)


def test_sized_bubble_uses_observed_domain_and_limits_overlapping_labels():
    from reportlab.graphics.shapes import Circle
    from reportlab.lib.colors import HexColor

    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "bubble",
        "kind": "chart",
        "chart_kind": "bubble",
        "style": {},
        "points": [
            {
                "id": str(i),
                "x": str(i - 4),
                "ys": [str(88 + i / 2)],
                "size": str(100 + i * 100),
                "series": f"course-{i}",
            }
            for i in range(8)
        ],
        "series_labels": ["rate"],
        "x_label": "change",
        "y_label": "rate (%)",
    }
    chart = draw(
        block,
        400,
        {
            "size_label": "starts",
            "y_reference_lines": [{"value": 90, "label": "overall"}],
        },
    )
    marks = [item for item in chart.contents if isinstance(item, Circle)]
    assert len(marks) == 8
    assert max(item.r for item in marks) <= 7
    assert max(item.cy for item in marks) - min(item.cy for item in marks) > 45
    labels = [
        item.text
        for item in chart.contents
        if isinstance(item, String) and item.text.startswith("course-")
    ]
    assert 0 < len(labels) <= 3
    assert any(
        isinstance(item, Line)
        and item.strokeColor == HexColor("#C46B2D")
        and item.y1 == item.y2
        for item in chart.contents
    )
    assert {"change", "rate (%)", "크기: starts"} <= {
        item.text for item in chart.contents if isinstance(item, String)
    }


def test_sized_bubble_single_zero_and_empty_observations():
    from reportlab.graphics.shapes import Circle

    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "bubble",
        "kind": "chart",
        "chart_kind": "bubble",
        "style": {},
        "points": [{"id": "a", "x": "0", "ys": ["0"], "size": "0", "series": "A"}],
        "series_labels": ["rate"],
        "x_label": "x",
        "y_label": "y",
    }
    chart = draw(block, 400, {"size_label": "starts"})
    assert len([item for item in chart.contents if isinstance(item, Circle)]) == 1
    assert draw({**block, "points": []}, 400, {"size_label": "starts"}) is None


def test_line_missing_marker_distinguishes_zero_and_breaks_line():
    from reportlab.graphics.shapes import Circle

    PdfRenderer(*pdf_font_paths())
    block = _line_chart()
    block["series_labels"] = ["위험도"]
    block["points"] = [
        {"id": "p1", "x": "01", "ys": [5]},
        {"id": "p2", "x": "02", "ys": [None]},
        {"id": "p3", "x": "03", "ys": [0]},
        {"id": "p4", "x": "04", "ys": [3]},
    ]
    policy = {"y_scale": {"min": 0, "max": 10}, "show_legend": False}
    plain = draw(block, 400, policy)
    marked = draw(block, 400, {**policy, "missing_value_marker": "cross"})
    marks = [
        item
        for item in marked.contents
        if isinstance(item, Line) and item.strokeWidth == 0.8
    ]
    assert len(marks) == 2
    assert all(
        abs(item.x2 - item.x1) == 4 and abs(item.y2 - item.y1) == 4 for item in marks
    )
    assert len([item for item in marked.contents if isinstance(item, Circle)]) == 3
    assert len(marked.contents) == len(plain.contents) + 2
    assert (
        len(
            [
                item
                for item in marked.contents
                if isinstance(item, Line) and item.strokeWidth == 1.5
            ]
        )
        == 1
    )


def test_line_all_missing_still_displays_missing_markers_when_enabled():
    PdfRenderer(*pdf_font_paths())
    block = _line_chart()
    block["series_labels"] = ["위험도"]
    block["points"] = [{"id": "p1", "x": "01", "ys": [None]}]
    assert draw(block, 400, {}) is None
    chart = draw(block, 400, {"missing_value_marker": "cross", "show_legend": False})
    assert (
        len(
            [
                item
                for item in chart.contents
                if isinstance(item, Line) and item.strokeWidth == 0.8
            ]
        )
        == 2
    )
    assert (
        draw(
            block,
            400,
            {
                "missing_value_marker": "cross",
                "show_value_labels": True,
                "y_scale": {"min": 10, "max": 20},
            },
        )
        is not None
    )


def test_missing_marker_is_accepted_only_for_line_charts():
    profile = {"version": 1, "charts": {"chart": {"missing_value_marker": "cross"}}}
    validate_profile(profile, _chart_definition())
    assert (
        project_profile(profile, _chart_definition()["blocks"], ordered=False)[
            "charts"
        ]["chart"]["missing_value_marker"]
        == "cross"
    )
    with pytest.raises(AppError):
        validate_profile(profile, _chart_definition("bar"))
    with pytest.raises(AppError):
        validate_profile(
            {"version": 1, "charts": {"chart": {"missing_value_marker": "circle"}}},
            _chart_definition(),
        )


def test_scatter_fit_and_identity_contract_requires_one_numeric_series():
    lines = [{"kind": "linear_fit"}, {"kind": "identity"}]
    profile = {"version": 1, "charts": {"chart": {"scatter_lines": lines}}}
    validate_profile(profile, _chart_definition("bubble", ("value",)))
    for kind, fields in [("line", ("value",)), ("bubble", ("a", "b"))]:
        with pytest.raises(AppError):
            validate_profile(profile, _chart_definition(kind, fields))
    profile["charts"]["chart"]["scatter_lines"] = [lines[0], lines[0]]
    with pytest.raises(AppError):
        validate_profile(profile, _chart_definition("bubble", ("value",)))


def test_quadrant_palette_cannot_be_used_as_an_ordinary_series_palette():
    policy = {
        "quadrant_labels": ["TL", "TR", "BL", "BR"],
        "palette": ["#4679A3", "#007F83", "#4679A3", "#4679A3"],
    }
    specification = _chart_definition("bubble", ("value",))
    specification["blocks"][0]["series_field"] = "label"
    profile = {"version": 1, "charts": {"chart": policy}}
    validate_profile(profile, specification)
    del policy["quadrant_labels"]
    with pytest.raises(AppError):
        validate_profile(profile, specification)


@pytest.mark.parametrize("render_mode", ["bar", "horizontal_bar", "magnitude_track"])
def test_signed_single_series_bar_accepts_status_override_without_scatter_reference(
    render_mode,
):
    policy = {
        "value_sign_colors": {"positive": "#2365A7", "negative": "#138778"},
        "selected_rows_binding": {
            "field_id": "daily_points",
            "direction_field": "status",
            "colors": {"candidate": "#C34C48"},
            "unmatched_policy": "preserve",
        },
    }
    if render_mode != "bar":
        policy["render_mode"] = render_mode
    chart_kind = "bar" if render_mode == "bar" else "inline_bars"
    profile = {"version": 1, "charts": {"chart": policy}}
    validate_profile(profile, _chart_definition(chart_kind, ("value",)))
    with pytest.raises(AppError):
        validate_profile(profile, _chart_definition(chart_kind, ("a", "b")))
    policy["y_reference_binding"] = {"field_id": "global_average"}
    with pytest.raises(AppError):
        validate_profile(profile, _chart_definition(chart_kind, ("value",)))


def test_padded_day_and_grouped_value_labels_are_explicit_without_changing_points():
    from copy import deepcopy

    PdfRenderer(*pdf_font_paths())
    block = _line_chart()
    block["points"][0].update(x="2025-03-01", ys=["1500", "2"])
    block["points"][1].update(x="2025-03-06", ys=["3500", "4"])
    original = deepcopy(block)
    drawing = draw(
        block,
        440,
        {
            "show_legend": False,
            "show_value_labels": True,
            "value_label_series": [0],
            "x_date_presentation": "day_of_month_padded",
            "value_thousands_separator": True,
        },
    )
    texts = {item.text for item in drawing.contents if isinstance(item, String)}
    assert {"01", "06", "1,500", "3,500"} <= texts
    assert block == original


def test_explicit_top_line_legend_uses_line_styles_and_caption_inset():
    PdfRenderer(*pdf_font_paths())
    drawing = draw(
        _line_chart(),
        440,
        {
            "line_styles": ["solid", "dashed"],
            "caption_inset_pt": 12,
            "line_legend_style": {"font_size_pt": 8, "foreground": "#637487"},
        },
    )
    segments = [
        x
        for x in drawing.contents
        if isinstance(x, Line) and x.y1 == x.y2 and x.x2 - x.x1 == 16
    ]
    assert len(segments) == 2 and segments[0].x1 == 12
    assert list(segments[1].strokeDashArray) == [4, 3]
    assert not any(isinstance(x, Rect) for x in drawing.contents)


@pytest.mark.parametrize("values", [("100", "300"), ("0", "0")])
def test_aligned_composition_legend_keeps_names_and_values_in_the_same_row(values):
    PdfRenderer(*pdf_font_paths())
    block = _cumulative_chart(
        "composition",
        [
            {"id": "a", "x": "CloudStorage", "ys": [values[0]]},
            {"id": "b", "x": "ManagedDB", "ys": [values[1]]},
        ],
        [],
    )
    drawing = draw(
        block,
        420,
        {
            "render_mode": "composition_bar",
            "height_pt": 18,
            "show_legend": True,
            "legend_columns": 1,
            "legend_detail": "aligned_columns",
            "legend_value_order": "percent_first",
            "value_suffix": "",
            "count_fixed_decimals": 2,
            "value_fixed_decimals": 1,
            "label_style": {"font_size_pt": 8.5, "min_row_height_pt": 18},
            "value_style": {"font_size_pt": 9, "bold": True},
        },
    )
    texts = [x for x in drawing.contents if isinstance(x, String)]
    names = [x for x in texts if x.text in {"CloudStorage", "ManagedDB"}]
    details = [x for x in texts if x.textAnchor == "end"]
    assert len(names) == len(details) == 2
    assert [x.y for x in names] == [x.y for x in details]
    assert names[0].y - names[1].y == 18
    for name, detail in zip(names, details, strict=True):
        from reportlab.pdfbase.pdfmetrics import stringWidth

        assert name.x + stringWidth(
            name.text, name.fontName, name.fontSize
        ) < detail.x - stringWidth(detail.text, detail.fontName, detail.fontSize)
    if values[0] == "0":
        assert all("비율 미관측" in x.text for x in details)
    else:
        assert [x.text for x in details] == ["25.0% | 100.00", "75.0% | 300.00"]


def test_explicit_percentage_axis_means_the_full_whole_and_rejects_bad_values():
    from app.modules.report.flow_axis import checked_axis

    options = {"bounds": [0, 100], "range_kind": "percentage"}
    axis = checked_axis("bar", ["4.94", "57.3", "41.04"], options=options)
    assert (axis.minimum, axis.maximum) == (0, 100)
    with pytest.raises(AppError):
        checked_axis("bar", ["100.01"], options=options)
    with pytest.raises(AppError):
        checked_axis("line", ["5"], refs=[101], options=options)
    with pytest.raises(AppError):
        checked_axis("bar", ["5"], options={**options, "bounds": [0, 80]})


def test_percentage_axis_requires_declared_percent_facts_not_rate_difference():
    from app.core.template_payload import FLOW_PRINT_LAYOUT
    from app.modules.report.flow_print_layout import validate_row_cell_bindings

    definition = {
        "facts_schema": {
            "properties": {
                "rows": {
                    "properties": {
                        "rows": {
                            "patternProperties": {
                                ".*": {
                                    "properties": {
                                        "share": {
                                            "properties": {"unit": {"const": "percent"}}
                                        }
                                    }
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
                    "id": "chart",
                    "kind": "chart",
                    "chart_kind": "bar",
                    "y_fields": ["share"],
                    "row_source": {"origin": "facts", "field_id": "rows"},
                }
            ]
        },
        FLOW_PRINT_LAYOUT: {
            "version": 1,
            "charts": {
                "chart": {
                    "render_mode": "magnitude_track",
                    "axis_contract": {"x": {"range_kind": "percentage"}},
                }
            },
        },
    }
    validate_row_cell_bindings(definition)
    row_schema = definition["facts_schema"]["properties"]["rows"]["properties"]["rows"][
        "patternProperties"
    ][".*"]
    row_schema["properties"]["share"]["properties"]["unit"]["const"] = (
        "percentage_point"
    )
    with pytest.raises(AppError):
        validate_row_cell_bindings(definition)
