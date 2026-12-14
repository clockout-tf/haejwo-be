"""Exercise the public BoundDocument chart renderer with typed decimal data."""

from copy import deepcopy
from math import isclose

import pytest
from reportlab.graphics.shapes import Circle, Line, Rect, String
from reportlab.lib import colors

from app.modules.report.flow_charts import draw


@pytest.fixture(autouse=True)
def registered_chart_fonts():
    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    PdfRenderer(*pdf_font_paths())


def block(kind, points, series_labels):
    return {
        "chart_kind": kind,
        "points": [
            {"id": str(index), "x": x, "ys": ys, "size": size, "series": None}
            for index, (x, ys, size) in enumerate(points)
        ],
        "x_label": "구간",
        "y_label": "관측값",
        "series_labels": series_labels,
    }


def test_bubble_uses_signed_decimal_coordinates_and_observed_size():
    drawing = draw(
        block(
            "bubble",
            [
                ("-8.0", ["1"], "4"),
                ("1.0", ["1"], "36"),
                ("2.0", ["1"], "196"),
                ("4", [None], "225"),
            ],
            ["rate"],
        ),
        440,
    )
    points = [shape for shape in drawing.contents if isinstance(shape, Circle)]
    assert [point.r for point in points] == [3, 6, 14]
    assert len({point.cy for point in points}) == 1
    assert isclose(points[1].cx - points[0].cx, 9 * (points[2].cx - points[1].cx))
    assert any(
        isinstance(shape, String) and shape.text == "구간" for shape in drawing.contents
    )


def test_short_chart_keeps_physical_space_for_ticks_unit_and_legend():
    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    PdfRenderer(*pdf_font_paths())
    chart = block(
        "line", [("06-01 09:00", ["1"], None), ("06-01 12:00", ["3"], None)], ["관측값"]
    )
    chart.update(x_label="KST", y_label="응답시간")
    picture = draw(chart, 420, {"height_pt": 80, "y_label_position": "top-left"})
    labels = {
        shape.text: shape for shape in picture.contents if isinstance(shape, String)
    }
    assert labels["06-01 09:00"].y - labels["KST"].y >= labels["KST"].fontSize + 2
    assert labels["응답시간"].y - labels["관측값"].y >= labels["관측값"].fontSize + 2


def test_source_reference_lines_use_the_numeric_axis_without_changing_observations():
    chart = block("line", [("09:00", ["1"], None), ("10:00", ["2"], None)], ["P95"])
    original = deepcopy(chart)
    policy = {
        "height_pt": 100,
        "y_reference_lines": [
            {
                "value": value,
                "label": f"{value}초 기준",
                "style": {
                    "foreground": "#C79950" if value == 3 else "#AC603A",
                    "border_style": "dashed",
                },
            }
            for value in (3, 5)
        ],
    }
    picture = draw(chart, 420, policy)
    references = [
        shape
        for shape in picture.contents
        if isinstance(shape, Line)
        and shape.strokeColor
        in {colors.HexColor("#C79950"), colors.HexColor("#AC603A")}
        and shape.x2 - shape.x1 > 300  # Plot rules, excluding short legend samples.
    ]
    assert len(references) == 2
    assert references[0].y1 < references[1].y1
    assert [line.strokeColor for line in references] == [
        colors.HexColor("#C79950"),
        colors.HexColor("#AC603A"),
    ]
    assert all(line.y1 == line.y2 and line.strokeDashArray for line in references)
    points = [shape for shape in picture.contents if isinstance(shape, Circle)]
    assert max(point.cy for point in points) < references[0].y1
    assert {"3초 기준", "5초 기준"} <= {
        shape.text for shape in picture.contents if isinstance(shape, String)
    }
    assert chart == original


@pytest.mark.parametrize("kind", ["line", "stacked_bar"])
def test_explicit_x_tick_stride_preserves_endpoints_and_partial_marker(kind):
    points = [
        ("06/01 09시", ["1", "0.4"] if kind == "stacked_bar" else ["1"], None),
        ("10시", ["1", "0.4"] if kind == "stacked_bar" else ["1"], None),
        ("11시", ["1", "0.4"] if kind == "stacked_bar" else ["1"], None),
        ("12시", ["1", "0.4"] if kind == "stacked_bar" else ["1"], None),
        ("13시", ["1", "0.4"] if kind == "stacked_bar" else ["1"], None),
        ("14시", ["1", "0.4"] if kind == "stacked_bar" else ["1"], None),
        ("15시", ["1", "0.4"] if kind == "stacked_bar" else ["1"], None),
        ("16시", ["1", "0.4"] if kind == "stacked_bar" else ["1"], None),
        ("17시", ["1", "0.4"] if kind == "stacked_bar" else ["1"], None),
    ]
    chart = block(
        kind, points, ["응답시간", "출력"] if kind == "stacked_bar" else ["P95"]
    )
    chart["points"][-1]["observation_state"] = "partial"

    drawing = draw(
        chart,
        440,
        {
            "height_pt": 96,
            "show_legend": False,
            "x_tick_stride": 3,
            "partial_observation_style": {
                "background": "#ECF0F4",
                "border_style": "solid",
            },
        },
    )

    tick_labels = {
        shape.text
        for shape in drawing.contents
        if isinstance(shape, String)
        and (shape.text.endswith("시") or shape.text.endswith("시*"))
    }
    assert tick_labels == {"06/01 09시", "12시", "15시", "17시*"}


def test_explicit_x_tick_stride_keeps_a_declared_calendar_boundary():
    points = [
        (f"06/01 {10 + index:02d}시", [str(index + 1)], None) for index in range(14)
    ] + [("06/02 00시", ["15"], None), ("01시", ["16"], None)]
    chart = block("line", points, ["관측값"])
    chart["points"][0]["x_tick_priority"] = True
    chart["points"][14]["x_tick_priority"] = True
    chart["points"][13]["x_tick_priority"] = False
    chart["points"][10]["x_tick_priority"] = None

    drawing = draw(
        chart,
        440,
        {"show_legend": False, "x_tick_stride": 3},
    )
    visible_ticks = {
        shape.text for shape in drawing.contents if isinstance(shape, String)
    }

    assert "06/01 10시" in visible_ticks
    assert "06/02 00시" in visible_ticks
    assert "01시" in visible_ticks
    assert "23시" not in visible_ticks
    assert "20시" not in visible_ticks


def test_partial_stacked_bar_shades_slot_and_forces_starred_tick():
    from reportlab.lib.colors import HexColor
    from reportlab.pdfbase.pdfmetrics import stringWidth

    points = [(f"{hour:02d}:00", ["0.4", "0.2"], None) for hour in range(16)]
    chart = block("stacked_bar", points, ["입력", "출력"])
    chart["points"][-1]["observation_state"] = "partial"

    drawing = draw(
        chart,
        400,
        {
            "height_pt": 96,
            "show_legend": False,
            "palette": ["#40659C", "#91ACBF"],
            "partial_observation_style": {
                "background": "#ECF0F4",
                "border_style": "solid",
            },
        },
    )

    partial_bands = [
        (index, shape)
        for index, shape in enumerate(drawing.contents)
        if isinstance(shape, Rect) and shape.fillColor == HexColor("#ECF0F4")
    ]
    bars = [
        (index, shape)
        for index, shape in enumerate(drawing.contents)
        if isinstance(shape, Rect)
        and shape.fillColor in {HexColor("#40659C"), HexColor("#91ACBF")}
    ]
    tick_labels = [
        shape.text for shape in drawing.contents if isinstance(shape, String)
    ]

    assert len(partial_bands) == 1
    assert len(bars) == len(points) * 2
    assert partial_bands[0][0] < min(index for index, _ in bars)
    assert "15:00*" in tick_labels
    assert "15:00" not in tick_labels
    tick_nodes = sorted(
        (
            shape
            for shape in drawing.contents
            if isinstance(shape, String)
            and (shape.text.endswith(":00") or shape.text.endswith(":00*"))
        ),
        key=lambda shape: shape.x,
    )
    tick_bounds = [
        (
            shape.x - stringWidth(shape.text, shape.fontName, shape.fontSize) / 2,
            shape.x + stringWidth(shape.text, shape.fontName, shape.fontSize) / 2,
        )
        for shape in tick_nodes
    ]
    assert all(
        left[1] + 2 <= right[0] for left, right in zip(tick_bounds, tick_bounds[1:])
    )


def test_partial_line_tick_does_not_duplicate_an_existing_marker():
    chart = block("line", [("09:00", ["1"], None), ("10:00*", ["2"], None)], ["P95"])
    chart["points"][-1]["observation_state"] = "partial"

    drawing = draw(
        chart,
        400,
        {
            "show_legend": False,
            "partial_observation_style": {
                "background": "#ECF0F4",
                "border_style": "solid",
            },
        },
    )

    tick_labels = [
        shape.text for shape in drawing.contents if isinstance(shape, String)
    ]
    assert tick_labels.count("10:00*") == 1
    assert "10:00**" not in tick_labels


def test_missing_series_band_shades_null_runs_but_keeps_zero_observed():
    chart = block(
        "line",
        [
            ("start", ["0"], None),
            ("missing-1", [None], None),
            ("missing-2", [None], None),
            ("observed", ["2"], None),
            ("missing-end", [None], None),
        ],
        ["기준선"],
    )
    drawing = draw(
        chart,
        400,
        {
            "show_legend": False,
            "missing_series_band": {
                "series_field": "baseline",
                "series_index": 0,
                "fill_color": "#F5EDE4",
                "label": "미관측",
            },
        },
    )

    bands = [
        (index, shape)
        for index, shape in enumerate(drawing.contents)
        if isinstance(shape, Rect) and shape.fillColor == colors.HexColor("#F5EDE4")
    ]
    markers = [
        index
        for index, shape in enumerate(drawing.contents)
        if isinstance(shape, Circle)
    ]
    labels = [shape for shape in drawing.contents if isinstance(shape, String)]
    expected_slot = (400 - 15 - 48) / len(chart["points"])

    assert len(bands) == 2
    assert bands[0][1].x == pytest.approx(48 + expected_slot)
    assert bands[0][1].width == pytest.approx(expected_slot * 2)
    assert bands[1][1].x + bands[1][1].width == pytest.approx(400 - 15)
    assert markers and bands[-1][0] < min(markers)
    band_label = next(label for label in labels if label.text == "미관측")
    assert band_label.fillColor == colors.HexColor("#536B7E")
    assert band_label.fontSize == 8
    assert band_label.x == pytest.approx(bands[0][1].x + 9)


def test_missing_series_band_covers_full_plot_for_all_null_series():
    chart = block(
        "line",
        [
            ("a", [None, "1"], None),
            ("b", [None, "2"], None),
            ("c", [None, "3"], None),
        ],
        ["기준선", "관측값"],
    )
    drawing = draw(
        chart,
        400,
        {
            "show_legend": False,
            "missing_series_band": {
                "series_field": "baseline",
                "series_index": 0,
                "fill_color": "#F5EDE4",
            },
        },
    )

    bands = [
        shape
        for shape in drawing.contents
        if isinstance(shape, Rect) and shape.fillColor == colors.HexColor("#F5EDE4")
    ]
    markers = [shape for shape in drawing.contents if isinstance(shape, Circle)]

    assert len(bands) == 1
    assert bands[0].x == pytest.approx(48)
    assert bands[0].x + bands[0].width == pytest.approx(385)
    assert len(markers) == 3


def test_missing_series_band_renders_when_every_series_is_null():
    chart = block("line", [("a", [None], None), ("b", [None], None)], ["기준선"])
    drawing = draw(
        chart,
        400,
        {
            "show_legend": False,
            "missing_series_band": {
                "series_field": "baseline",
                "series_index": 0,
                "fill_color": "#F5EDE4",
            },
        },
    )

    assert any(
        isinstance(shape, Rect) and shape.fillColor == colors.HexColor("#F5EDE4")
        for shape in drawing.contents
    )
    assert not any(isinstance(shape, Circle) for shape in drawing.contents)


def test_missing_series_band_labels_narrow_runs_without_blocking_long_series():
    chart = block(
        "line",
        [
            (str(index), [None if index in {0, 28, 55} else "1"], None)
            for index in range(56)
        ],
        ["기준선"],
    )
    drawing = draw(
        chart,
        400,
        {
            "show_legend": False,
            "missing_series_band": {
                "series_field": "baseline",
                "series_index": 0,
                "fill_color": "#F5EDE4",
                "label": "미관측",
            },
        },
    )

    bands = [
        shape
        for shape in drawing.contents
        if isinstance(shape, Rect) and shape.fillColor == colors.HexColor("#F5EDE4")
    ]
    labels = [shape for shape in drawing.contents if isinstance(shape, String)]
    marker_indexes = [
        index
        for index, shape in enumerate(drawing.contents)
        if isinstance(shape, Circle)
    ]
    band_label_indexes = [
        index
        for index, shape in enumerate(drawing.contents)
        if isinstance(shape, String) and shape.text == "미관측"
    ]

    assert len(bands) == 3
    assert len([label for label in labels if label.text == "미관측"]) == 1
    assert marker_indexes and band_label_indexes[0] > max(marker_indexes)


def test_missing_series_band_rejects_boolean_or_out_of_range_series_index():
    from app.core.exceptions import AppError

    chart = block("line", [("a", [None], None)], ["기준선"])
    for series_index in (True, -1, 1, 8):
        with pytest.raises(AppError):
            draw(
                chart,
                400,
                {
                    "show_legend": False,
                    "missing_series_band": {
                        "series_field": "baseline",
                        "series_index": series_index,
                        "fill_color": "#F5EDE4",
                    },
                },
            )


def test_missing_series_band_profile_index_must_match_the_declared_y_field():
    from app.core.exceptions import AppError
    from app.modules.report.flow_print_layout import validate_profile

    specification = {
        "blocks": [
            {
                "id": "chart",
                "kind": "chart",
                "chart_kind": "line",
                "y_fields": ["actual", "baseline"],
                "series_field": None,
            }
        ]
    }

    def profile_for(series_index, series_field):
        return {
            "version": 1,
            "charts": {
                "chart": {
                    "missing_series_band": {
                        "series_field": series_field,
                        "series_index": series_index,
                        "fill_color": "#F5EDE4",
                    }
                }
            },
        }

    validate_profile(profile_for(1, "baseline"), specification)
    for series_index, series_field in (
        (1, "actual"),
        (-1, "actual"),
        (8, "actual"),
        (True, "baseline"),
    ):
        with pytest.raises(AppError):
            validate_profile(profile_for(series_index, series_field), specification)


def test_bar_point_labels_preserve_text_null_and_omitted_semantics():
    chart = block(
        "bar",
        [
            ("explicit", ["1"], None),
            ("hidden", ["2"], None),
            ("fallback", ["3"], None),
        ],
        ["관측값"],
    )
    chart["points"][0]["label"] = "4.1% (7/170)"
    chart["points"][1]["label"] = None
    drawing = draw(
        chart,
        440,
        {
            "show_value_labels": True,
            "value_fixed_decimals": 1,
            "palette": ["#276C9F"],
        },
    )

    labels = [
        shape
        for shape in drawing.contents
        if isinstance(shape, String) and shape.text in {"4.1% (7/170)", "3.0"}
    ]
    assert {label.text for label in labels} == {"4.1% (7/170)", "3.0"}
    explicit = next(label for label in labels if label.text == "4.1% (7/170)")
    assert explicit.fillColor == colors.HexColor("#276C9F")


def test_short_chart_keeps_reference_labels_clear_of_data_and_each_other():
    chart = block("line", [("09:00", ["7.6"], None), ("10:00", ["4"], None)], ["P95"])
    picture = draw(
        chart,
        420,
        {
            "height_pt": 51.54,
            "y_reference_lines": [
                {"value": value, "label": f"{value}초 기준"} for value in (3, 5)
            ],
        },
    )
    labels = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.text.endswith("초 기준")
    ]
    assert len(labels) == 2
    points = [item for item in picture.contents if isinstance(item, Circle)]
    assert min(label.y for label in labels) > max(p.cy + p.r for p in points)
    assert labels[0].getBounds()[2] < labels[1].getBounds()[0]


def test_interval_draws_bounds_and_optional_marker_and_leaves_missing_gap():
    drawing = draw(
        block(
            "interval",
            [
                ("관측 1", ["-5", "12", "2"], None),
                ("미관측", [None, "5", "1"], None),
                ("관측 3", ["8", "10", None], None),
            ],
            ["하한", "상한", "중앙값"],
        ),
        440,
    )
    whiskers = [
        line
        for line in drawing.contents
        if isinstance(line, Line) and line.x1 == line.x2
    ]
    dots = [shape for shape in drawing.contents if isinstance(shape, Circle)]
    assert len(whiskers) == 2 and len(dots) == 1
    assert whiskers[0].x1 == dots[0].cx < whiskers[1].x1
    assert whiskers[0].y1 < dots[0].cy < whiskers[0].y2
    assert whiskers[0].y1 < whiskers[1].y1 < whiskers[1].y2 < whiskers[0].y2
    empty = block(
        "interval",
        [("not observed", [None, "5", None], None)],
        ["low", "high", "estimate"],
    )
    assert draw(empty, 440) is None


def test_inline_bars_pdf_paginates_signed_cumulative_series_and_preserves_row_labels():
    from io import BytesIO

    from pypdf import PdfReader

    from app.modules.report.flow_pdf import render
    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    chart = block(
        "inline_bars",
        [
            (f"관측순위 {index:03}", ["-15.35", "-1.22", "7.5"], None)
            for index in range(80)
        ],
        ["A 비용", "B 비용", "C 비용"],
    )
    chart.update(
        kind="chart",
        style={},
        title="부호가 있는 비용 순증감",
        empty_policy="empty_message",
    )
    document = {
        "page": {
            "size": "A4",
            "orientation": "portrait",
            "margin_pt": 42,
            "header": "",
            "footer": "",
            "page_numbers": False,
        },
        "blocks": [chart],
    }
    pdf = PdfReader(
        BytesIO(render(PdfRenderer(*pdf_font_paths()), "비용 검증", document))
    )
    pages = [text for page in pdf.pages if "관측순위" in (text := page.extract_text())]
    assert len(pages) >= 2
    assert all("구간" in page and "관측값" in page for page in pages)
    assert "관측순위 000" in pages[0] and "관측순위 079" in pages[-1]
    assert "A 비용 -15.4" in pages[0]
    assert "B 비용 -1.2" in pages[0]
    assert "C 비용 7.5" in pages[0]
    assert sum(page.count("관측순위") for page in pages) == 80


def test_profiled_inline_bars_pdf_paginates_with_a_target_height():
    from io import BytesIO

    from pypdf import PdfReader

    from app.modules.report.flow_pdf import render
    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    chart = block(
        "inline_bars",
        [
            (f"원본 행 {index:03}", ["-15.35", "-1.22", "7.5"], None)
            for index in range(80)
        ],
        ["A 비용", "B 비용", "C 비용"],
    )
    chart.update(
        id="cost_chart",
        kind="chart",
        style={},
        title="원본 순비용 변화",
        empty_policy="empty_message",
    )
    document = {
        "page": {
            "size": "A4",
            "orientation": "portrait",
            "margin_pt": 42,
            "header": "",
            "footer": "",
            "page_numbers": False,
        },
        "blocks": [chart],
        "print_layout": {
            "rows": [{"regions": [{"width_pct": 100, "block_ids": ["cost_chart"]}]}],
            "charts": {"cost_chart": {"height_pt": 36}},
            "show_section_rule": False,
        },
    }
    pdf = PdfReader(
        BytesIO(render(PdfRenderer(*pdf_font_paths()), "비용 검증", document))
    )
    pages = [page.extract_text() for page in pdf.pages]
    content_pages = [page for page in pages if "원본 행" in page]

    assert len(content_pages) >= 2
    assert "원본 행 000" in content_pages[0]
    assert "원본 행 079" in content_pages[-1]
    assert sum(page.count("원본 행") for page in content_pages) == 80


def test_profiled_labeled_inline_bars_keep_scenario_amount_and_share_labels_in_pdf():
    from io import BytesIO

    from pypdf import PdfReader

    from app.modules.report.flow_pdf import render
    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    chart = block(
        "inline_bars",
        [
            ("보수", ["2989.17679", "1284.87388"], None),
            ("기본", ["5978.35358", "1927.31082"], None),
            ("공격", ["8967.53037", "2569.74776"], None),
        ],
        ["standard", "Dev·Stage EC2·DB"],
    )
    point_labels = [
        ("5% / 10%", "4,274.05", "3.18%"),
        ("10% / 15%", "7,905.66", "5.87%"),
        ("15% / 20%", "11,537.28", "8.57%"),
    ]
    for point, (series, label, secondary_label) in zip(
        chart["points"], point_labels, strict=True
    ):
        point.update(
            series=series,
            label=label,
            secondary_label=secondary_label,
        )
    chart.update(
        id="scenario",
        kind="chart",
        style={},
        title="절감률 시나리오별 월 절감액 그래픽",
        empty_policy="empty_message",
    )
    document = {
        "page": {
            "size": "A4",
            "orientation": "portrait",
            "margin_pt": 42,
            "header": "",
            "footer": "",
            "page_numbers": False,
        },
        "blocks": [chart],
        "print_layout": {
            "rows": [{"regions": [{"width_pct": 100, "block_ids": ["scenario"]}]}],
            "charts": {
                "scenario": {
                    "height_pt": 90,
                    "show_legend": True,
                    "suppress_title": True,
                    "palette": ["#2869A9", "#008B80"],
                    "value_fixed_decimals": 2,
                    "value_thousands_separator": True,
                }
            },
            "show_section_rule": False,
        },
    }

    pdf = PdfReader(
        BytesIO(render(PdfRenderer(*pdf_font_paths()), "비용 검증", document))
    )
    text = "\n".join(page.extract_text() for page in pdf.pages)

    assert all(label in text for _, label, _ in point_labels)
    assert all(share in text for _, _, share in point_labels)
    assert all(rate in text for rate, _, _ in point_labels)
    assert "standard" in text and "Dev·Stage EC2·DB" in text
    assert "비례 막대" not in text
    assert "standard 2,989.18" not in text
    assert "절감률 시나리오별 월 절감액 그래픽" not in text


def test_profiled_empty_chart_with_inner_title_uses_empty_policy():
    from io import BytesIO

    from pypdf import PdfReader

    from app.modules.report.flow_charts import draw
    from app.modules.report.flow_pdf import render
    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    chart = block("line", [("week", [None], None)], ["sessions"])
    chart.update(
        id="weekly",
        kind="chart",
        style={},
        title="주간 추이",
        empty_policy="empty_message",
    )
    policy = {"height_pt": 80, "inner_title": "이용량 차트"}
    assert draw(chart, 440, policy) is None

    document = {
        "page": {
            "size": "A4",
            "orientation": "portrait",
            "margin_pt": 42,
            "header": "",
            "footer": "",
            "page_numbers": False,
        },
        "blocks": [chart],
        "print_layout": {
            "rows": [{"regions": [{"width_pct": 100, "block_ids": ["weekly"]}]}],
            "charts": {"weekly": policy},
            "show_section_rule": False,
        },
    }
    text = (
        PdfReader(
            BytesIO(render(PdfRenderer(*pdf_font_paths()), "비용 검증", document))
        )
        .pages[0]
        .extract_text()
    )

    assert "주간 추이" in text
    assert "표시할 관측값이 없습니다." in text
    assert "이용량 차트" not in text


def test_profiled_axis_charts_keep_the_declared_x_label_in_pdf_and_svg():
    from io import BytesIO
    from xml.etree import ElementTree as ET

    from pypdf import PdfReader

    from app.modules.report.chart_svg import drawing_to_svg
    from app.modules.report.flow_pdf import render
    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    fonts = pdf_font_paths()
    renderer = PdfRenderer(*fonts)
    for chart_kind in ("bar", "line", "stacked_bar"):
        chart = block(chart_kind, [("week-1", ["1.25"], None)], ["sessions"])
        chart["x_label"] = "주간 기간"
        chart.update(
            id="weekly",
            kind="chart",
            style={},
            title="주간 이용량",
            empty_policy="empty_message",
        )
        chart_policy = {"height_pt": 120, "show_legend": False}
        document = {
            "page": {
                "size": "A4",
                "orientation": "portrait",
                "margin_pt": 42,
                "header": "",
                "footer": "",
                "page_numbers": False,
            },
            "blocks": [chart],
            "print_layout": {
                "rows": [{"regions": [{"width_pct": 100, "block_ids": ["weekly"]}]}],
                "charts": {"weekly": chart_policy},
                "show_section_rule": False,
            },
        }

        drawing = draw(chart, 440, chart_policy)
        assert drawing is not None
        svg = ET.fromstring(drawing_to_svg(drawing, fonts))
        assert "주간 기간" in svg.find("{http://www.w3.org/2000/svg}title").text

        pdf = PdfReader(BytesIO(render(renderer, "비용 검증", document)))
        assert "주간 기간" in pdf.pages[0].extract_text()


def test_waterfall_preserves_opening_running_cost_saving_and_closing_total():
    drawing = draw(
        block(
            "waterfall",
            [
                ("기존 총비용", ["0", "100", "100"], None),
                ("저장 비용 절감", ["100", "70", "-30"], None),
                ("인프라 비용 증가", ["70", "75", "+5"], None),
                ("적용 후 비용", ["0", "75", "75"], None),
            ],
            ["시작", "끝", "변화"],
        ),
        440,
    )
    opening, decrease, increase, closing = [
        shape for shape in drawing.contents if isinstance(shape, Rect)
    ]
    assert opening.fillColor == closing.fillColor
    assert decrease.fillColor != increase.fillColor
    assert isclose(opening.y + opening.height, decrease.y + decrease.height)
    assert isclose(decrease.y, increase.y)
    assert isclose(increase.y + increase.height, closing.y + closing.height)
    labels = {shape.text for shape in drawing.contents if isinstance(shape, String)}
    assert {"저장 비용 절감", "100", "-30", "+5", "75"} <= labels


def test_profiled_waterfall_source_precision_is_kept_in_svg_and_pdf():
    from copy import deepcopy
    from io import BytesIO

    from pypdf import PdfReader

    from app.modules.report.chart_svg import drawing_to_svg
    from app.modules.report.flow_pdf import render
    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    fonts = pdf_font_paths()
    chart = block(
        "waterfall",
        [
            ("당월 비용", ["0", "134607.6429", "134607.6429"], None),
            (
                "스토리지 절감",
                ["134607.6429", "128629.28932", "-5978.35358"],
                None,
            ),
            (
                "컴퓨팅 절감",
                ["128629.28932", "126701.97932", "-1927.31"],
                None,
            ),
            ("가정 적용 후", ["0", "126701.97932", "126701.97932"], None),
        ],
        ["시작", "끝", "변화"],
    )
    chart.update(
        id="cost_chart",
        kind="chart",
        style={},
        title="비용 워터폴",
        empty_policy="empty_message",
    )
    original_points = deepcopy(chart["points"])
    policy = {
        "height_pt": 147,
        "axis_contract": {"y": {"bounds": [0, None]}},
        "value_fixed_decimals": 2,
        "value_thousands_separator": True,
    }
    drawing = draw(chart, 440, policy)
    svg = drawing_to_svg(drawing, fonts)

    assert "134,607.64" in svg
    assert "-5,978.35" in svg
    assert "-1,927.31" in svg
    assert "126,701.98" in svg

    document = {
        "page": {
            "size": "A4",
            "orientation": "portrait",
            "margin_pt": 42,
            "header": "",
            "footer": "",
            "page_numbers": False,
        },
        "blocks": [chart],
        "print_layout": {
            "rows": [{"regions": [{"width_pct": 100, "block_ids": ["cost_chart"]}]}],
            "charts": {"cost_chart": policy},
            "show_section_rule": False,
        },
    }
    pdf_text = (
        PdfReader(BytesIO(render(PdfRenderer(*fonts), "비용 검증", document)))
        .pages[0]
        .extract_text()
    )

    assert "134,607.64" in pdf_text
    assert "-5,978.35" in pdf_text
    assert "-1,927.31" in pdf_text
    assert "126,701.98" in pdf_text
    assert chart["points"] == original_points


def test_stacked_bars_use_separate_negative_and_positive_totals():
    drawing = draw(
        block(
            "stacked_bar", [("월", ["7", "3", "-2", "-3"], None)], ["a", "b", "c", "d"]
        ),
        440,
    )
    a, b, c, d = [
        shape
        for shape in drawing.contents
        if isinstance(shape, Rect) and shape.height > 8
    ]
    assert a.x == b.x == c.x == d.x
    assert isclose(a.y + a.height, b.y)
    assert isclose(c.y + c.height, a.y)
    assert isclose(d.y + d.height, c.y)
    assert isclose(b.height, d.height)


def test_axis_labels_group_thousands_without_scientific_notation():
    drawing = draw(block("bar", [("week", ["3080"], None)], ["sessions"]), 440)

    labels = {shape.text for shape in drawing.contents if isinstance(shape, String)}
    assert "1,540" in labels
    assert not any("e+" in label for label in labels)


@pytest.mark.parametrize("chart_kind", ["line", "bar"])
@pytest.mark.parametrize(
    ("y_tick_style", "expected_y_size", "expected_y_color"),
    [
        (None, 8, "#123456"),
        ({"font_size_pt": 7.7, "foreground": "#516674"}, 7.7, "#516674"),
    ],
)
def test_y_tick_style_only_changes_numeric_y_axis_ticks(
    chart_kind, y_tick_style, expected_y_size, expected_y_color
):
    from reportlab.lib.colors import HexColor

    points = [
        (str(hour), [str(value)], None)
        for hour, value in (
            (10, 178),
            (11, 414),
            (12, 573),
            (13, 699),
        )
    ]
    policy = {
        "label_style": {"font_size_pt": 8, "foreground": "#123456"},
        "value_style": {"font_size_pt": 8.4, "foreground": "#172D3D"},
        "show_value_labels": True,
        "show_legend": False,
        "axis_contract": {"y": {"bounds": [0, None], "integral": True}},
    }
    if y_tick_style is not None:
        policy["y_tick_style"] = y_tick_style

    drawing = draw(block(chart_kind, points, ["누적 진입"]), 440, policy)
    labels = [shape for shape in drawing.contents if isinstance(shape, String)]
    y_ticks = {
        label.text: label
        for label in labels
        if label.x < 65 and label.text in {"400", "800"}
    }
    x_tick = next(label for label in labels if label.text == "10" and label.x > 65)
    value_label = next(
        label for label in labels if label.text == "178" and label.x > 65
    )

    assert set(y_ticks) == {"400", "800"}
    assert all(label.fontSize == expected_y_size for label in y_ticks.values())
    assert all(
        label.fillColor == HexColor(expected_y_color) for label in y_ticks.values()
    )
    assert x_tick.fontSize == 8
    assert x_tick.fillColor == HexColor("#123456")
    assert value_label.fontSize == 8.4
    assert value_label.fillColor == HexColor("#172D3D")


def test_numeric_chart_labels_use_one_decimal_half_up():
    from app.modules.report.flow_axis import axis_tick_labels
    from app.modules.report.flow_charts import _heatmap

    assert axis_tick_labels([-1.25, 1.25]) == ["-1.3", "1.3"]
    heatmap = _heatmap(
        [
            {
                "id": "point-1",
                "x": "월요일",
                "ys": ["1.25"],
                "size": None,
                "series": "유형 A",
            }
        ],
        240,
    )
    assert heatmap is not None
    assert "1.3" in {
        shape.text for shape in heatmap.contents if isinstance(shape, String)
    }


def test_heatmap_value_suffix_applies_to_zero_but_not_missing_values():
    from app.modules.report.flow_charts import _heatmap

    points = [
        {
            "id": "zero",
            "x": "월요일",
            "ys": ["0"],
            "size": None,
            "series": "유형 A",
        },
        {
            "id": "missing",
            "x": "화요일",
            "ys": [None],
            "size": None,
            "series": "유형 A",
        },
    ]
    plain = _heatmap(points, 240)
    suffixed = _heatmap(points, 240, policy={"value_suffix": "%"})

    assert plain is not None and suffixed is not None
    plain_labels = {shape.text for shape in plain.contents if isinstance(shape, String)}
    suffixed_labels = {
        shape.text for shape in suffixed.contents if isinstance(shape, String)
    }
    assert "0" in plain_labels
    assert "0%" in suffixed_labels
    assert "-" in plain_labels and "-" in suffixed_labels
    styled = _heatmap(
        points,
        240,
        policy={
            "label_style": {"font_size_pt": 9.5, "foreground": "#516674"},
            "value_style": {"font_size_pt": 9},
        },
    )
    labels = {
        shape.text: shape for shape in styled.contents if isinstance(shape, String)
    }
    assert labels["유형 A"].fontSize == labels["월요일"].fontSize == 9.5
    assert labels["0"].fontSize == labels["-"].fontSize == 9
    assert (
        next(shape for shape in plain.contents if isinstance(shape, String)).fontSize
        == 8
    )


def test_quarter_chart_retains_active_days_across_empty_dates():
    rows = [
        (f"2026-Q1-{index:02}", [None if index % 3 == 0 else str(index)], None)
        for index in range(90)
    ]
    drawing = draw(block("line", rows, ["risk"]), 440)
    dots = [shape for shape in drawing.contents if isinstance(shape, Circle)]
    assert len(dots) == 60


def test_composition_labels_share_of_the_actual_total_for_cost_inputs():
    drawing = draw(
        block(
            "composition",
            [("완전 분류", ["700"], None), ("둘 다 누락", ["300"], None)],
            ["비용"],
        ),
        440,
    )
    labels = {shape.text for shape in drawing.contents if isinstance(shape, String)}
    assert {"완전 분류  70%", "둘 다 누락  30%"} <= labels


def test_composition_bar_uses_source_point_colors_and_profiled_height():
    chart = block(
        "composition",
        [
            ("lt2", [50], None),
            ("2_5", [30], None),
            ("5_10", [20], None),
        ],
        ["share"],
    )
    chart["points"] = [{**point, "id": point["x"]} for point in chart["points"]]
    drawing = draw(
        chart,
        400,
        {
            "height_pt": 20,
            "render_mode": "composition_bar",
            "point_colors": {
                "lt2": "#8DA0AA",
                "2_5": "#436F9A",
                "5_10": "#006E70",
            },
        },
    )
    segments = [shape for shape in drawing.contents if isinstance(shape, Rect)]

    assert drawing.height == 20
    assert [segment.fillColor for segment in segments] == [
        colors.HexColor("#8DA0AA"),
        colors.HexColor("#436F9A"),
        colors.HexColor("#006E70"),
    ]
    assert all(
        isclose(segment.width, expected)
        for segment, expected in zip(segments, [192, 115.2, 76.8], strict=True)
    )
    assert len({segment.y for segment in segments}) == 1


def test_chart_profile_applies_series_palette_fixed_scale_and_point_radius():
    drawing = draw(
        block(
            "line",
            [("first", [20, 40], None), ("second", [50, 70], None)],
            ["primary", "peer"],
        ),
        440,
        {
            "render_mode": "line",
            "palette": ["#007F83", "#8DA0AA"],
            "y_scale": {"min": 0, "max": 100},
            "point_radius_pt": 2.4,
        },
    )
    dots = [shape for shape in drawing.contents if isinstance(shape, Circle)]

    assert [dot.r for dot in dots] == [2.4, 2.4, 2.4, 2.4]
    assert [dot.fillColor for dot in dots] == [
        colors.HexColor("#007F83"),
        colors.HexColor("#8DA0AA"),
        colors.HexColor("#007F83"),
        colors.HexColor("#8DA0AA"),
    ]
    assert min(dot.cy for dot in dots) > 0
    assert max(dot.cy for dot in dots) < drawing.height


def test_source_chart_captions_expand_the_frame_without_shrinking_the_plot():
    from reportlab.graphics.shapes import Drawing, String

    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    PdfRenderer(*pdf_font_paths())
    chart = block("bar", [("week-1", ["2"], None)], ["sessions"])
    plain = draw(chart, 320, {"height_pt": 156, "show_legend": False})
    captioned = draw(
        chart,
        320,
        {
            "height_pt": 156,
            "show_legend": False,
            "inner_title": "주별 학습 이용량",
            "inner_title_style": {
                "font_size_pt": 8.5,
                "foreground": "#163B5C",
                "bold": True,
                "text_align": "left",
            },
            "subtitle": "주간 기간 기준으로 확인합니다.",
            "subtitle_style": {"font_size_pt": 7.5},
        },
    )

    assert isinstance(plain, Drawing) and isinstance(captioned, Drawing)
    assert captioned.width == plain.width == 320
    inner_chart = next(item for item in captioned.contents if isinstance(item, Drawing))
    assert inner_chart.height == plain.height == 156
    labels = [item for item in captioned.contents if isinstance(item, String)]
    assert [item.text for item in labels] == [
        "주별 학습 이용량",
        "주간 기간 기준으로 확인합니다.",
    ]
    assert captioned.height > plain.height


def test_source_chart_caption_wraps_korean_text_inside_available_width():
    from reportlab.graphics.shapes import Drawing, String

    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    PdfRenderer(*pdf_font_paths())
    title = "주별 학습 이용량을 한눈에 확인하는 운영 성과 그래프"
    captioned = draw(
        block("bar", [("week-1", ["2"], None)], ["sessions"]),
        100,
        {"height_pt": 156, "show_legend": False, "inner_title": title},
    )

    assert isinstance(captioned, Drawing)
    title_lines = [item.text for item in captioned.contents if isinstance(item, String)]
    assert len(title_lines) > 1
    assert "".join(line.replace(" ", "") for line in title_lines) == title.replace(
        " ", ""
    )


def test_quadrants_use_pairwise_observations_and_raw_medians():
    chart = block(
        "bubble",
        [("20", ["2"], "1"), ("40", ["8"], "1"), ("99", [None], "1")],
        ["체류"],
    )
    for point, label in zip(chart["points"], ("01", "02", "03"), strict=True):
        point["series"] = label
    policy = {"quadrant_labels": ["몰입형", "유입·체류형", "개선 검토형", "유입형"]}
    original = deepcopy(chart)
    drawing = draw(chart, 480, policy)
    labels = {item.text for item in drawing.contents if isinstance(item, String)}
    assert set(policy["quadrant_labels"]) | {"01", "02"} <= labels
    assert "03" not in labels
    dots = [item for item in drawing.contents if isinstance(item, Circle)]
    rules = [
        item
        for item in drawing.contents
        if isinstance(item, Line) and item.strokeDashArray
    ]
    assert len(dots) == len(rules) == 2
    vertical = next(rule for rule in rules if rule.x1 == rule.x2)
    horizontal = next(rule for rule in rules if rule.y1 == rule.y2)
    assert isclose(vertical.x1, (dots[0].cx + dots[1].cx) / 2)
    assert isclose(horizontal.y1, (dots[0].cy + dots[1].cy) / 2)
    assert chart == original


def test_quadrants_apply_each_declared_color_and_common_nice_axes():
    chart = block(
        "bubble",
        [
            ("10", ["1"], "1"),
            ("30", ["10"], "1"),
            ("10", ["10"], "1"),
            ("30", ["1"], "1"),
        ],
        ["체류"],
    )
    policy = {
        "quadrant_labels": ["좌상", "우상", "좌하", "우하"],
        "palette": ["#476E99", "#007F83", "#8DA0AA", "#8DA0AA"],
        "axis_contract": {
            "x": {"target_intervals": 6},
            "y": {"target_intervals": 6},
        },
    }

    drawing = draw(chart, 480, policy)
    dots = [shape for shape in drawing.contents if isinstance(shape, Circle)]
    x_labels = {
        item.text
        for item in drawing.contents
        if isinstance(item, String) and item.y < 24 and item.x > 35
    }

    assert [dot.fillColor for dot in dots] == [
        colors.HexColor("#8DA0AA"),
        colors.HexColor("#007F83"),
        colors.HexColor("#476E99"),
        colors.HexColor("#8DA0AA"),
    ]
    assert {"5", "10", "15", "20", "25", "30", "35"} <= x_labels


def test_scatter_overlay_lines_use_observed_fit_and_clip_identity_to_axes():
    from app.modules.report.flow_charts import _scatter_overlay_segments

    points = [
        {"x": "100", "ys": ["120"]},
        {"x": "200", "ys": ["210"]},
        {"x": "300", "ys": ["300"]},
        {"x": "400", "ys": [None]},
        {"x": "bad", "ys": ["900"]},
    ]
    scatter_lines = [
        {"kind": "linear_fit"},
        {"kind": "identity"},
    ]

    segments = _scatter_overlay_segments(points, scatter_lines, (150, 350), (180, 320))

    assert len(segments) == 2
    fit_start, fit_end, fit_style = segments[0]
    identity_start, identity_end, identity_style = segments[1]
    assert fit_start == pytest.approx((166.6666666667, 180))
    assert fit_end == pytest.approx((322.2222222222, 320))
    assert fit_style["foreground"] == "#91ACBF"
    assert (identity_start, identity_end) == ((180, 180), (320, 320))
    assert identity_style["foreground"] == "#E48338"


def test_scatter_lines_render_before_points_and_share_category_legend():
    chart = block(
        "bubble",
        [("100", ["120"], "1"), ("200", ["210"], "1"), ("300", ["300"], "1")],
        ["관측값"],
    )
    for point in chart["points"]:
        point["series"] = "BOOTH"
    policy = {
        "axis_contract": {
            "x": {"target_intervals": 6},
            "y": {"target_intervals": 6},
        },
        "category_colors": {"BOOTH": "#007F83", "SPECIAL": "#476E99"},
        "category_labels": {"BOOTH": "일반 부스", "SPECIAL": "특별관"},
        "legend_position": "bottom",
        "scatter_lines": [
            {"kind": "linear_fit", "label": "선형 적합선"},
            {"kind": "identity", "label": "동일값 기준선"},
        ],
    }

    drawing = draw(chart, 480, policy)
    line = next(
        shape
        for shape in drawing.contents
        if isinstance(shape, Line) and shape.strokeColor == colors.HexColor("#91ACBF")
    )
    point = next(shape for shape in drawing.contents if isinstance(shape, Circle))
    legend_labels = {
        shape.text
        for shape in drawing.contents
        if isinstance(shape, String)
        and shape.text in {"일반 부스", "특별관", "선형 적합선", "동일값 기준선"}
    }

    assert drawing.contents.index(line) < drawing.contents.index(point)
    assert legend_labels == {"일반 부스", "특별관", "선형 적합선", "동일값 기준선"}
    legend_y = min(
        shape.y
        for shape in drawing.contents
        if isinstance(shape, String) and shape.text in legend_labels
    )
    tick_y = min(
        shape.y
        for shape in drawing.contents
        if isinstance(shape, String) and shape.text.isdigit()
    )
    assert legend_y < tick_y


def test_explicit_shared_time_axis_hides_only_upper_tick_text():
    chart = block(
        "stacked_bar",
        [("A-hour", ["2", "1"], None), ("B-hour", ["3", "1"], None)],
        ["입력", "출력"],
    )
    before = deepcopy(chart)
    picture = draw(
        chart,
        400,
        {
            "show_x_tick_labels": False,
            "show_x_label": False,
            "legend_position": "top_right",
            "legend_style": {"font_size_pt": 8.4},
            "legend_swatch": {"width_pt": 8.6, "height_pt": 5.5, "gap_pt": 6.4},
            "palette": ["#315D83", "#87B7C3"],
        },
    )
    labels = [item for item in picture.contents if isinstance(item, String)]
    assert not {"A-hour", "B-hour"} & {item.text for item in labels}
    assert {"입력", "출력"} <= {item.text for item in labels}
    swatches = [
        item
        for item in picture.contents
        if isinstance(item, Rect)
        and isclose(item.width, 8.6)
        and isclose(item.height, 5.5)
    ]
    assert len(swatches) == 2 and swatches[0].x > picture.width / 2
    assert all(
        isclose(item.fontSize, 8.4) for item in labels if item.text in {"입력", "출력"}
    )
    assert chart == before


@pytest.mark.parametrize("values", [("0", "0"), ("-4", "-2"), ("1", "3")])
def test_peak_marker_uses_first_actual_maximum_without_changing_line(values):
    chart = block(
        "line", [("first", [values[0]], None), ("last", [values[1]], None)], ["series"]
    )
    expected_index = 0 if float(values[0]) >= float(values[1]) else 1
    chart["points"][1]["x_tick_priority"] = True
    picture = draw(
        chart,
        400,
        {
            "show_legend": False,
            "peak_marker": {"radius_pt": 3.3, "color": "#A94E22"},
            "x_tick_priority_rule_style": {
                "border_color": "#B2C5D8",
                "border_width_pt": 0.8,
                "border_style": "dotted",
            },
        },
    )
    markers = [item for item in picture.contents if isinstance(item, Circle)]
    assert len(markers) == 2
    assert isclose(markers[expected_index].r, 3.3)
    assert markers[expected_index].fillColor == colors.HexColor("#A94E22")
    boundaries = [
        item
        for item in picture.contents
        if isinstance(item, Line) and item.strokeColor == colors.HexColor("#B2C5D8")
    ]
    assert len(boundaries) == 1
    assert isclose(boundaries[0].x1, (markers[0].cx + markers[1].cx) / 2)


def test_partial_data_opacity_survives_svg_without_dimming_labels():
    from xml.etree import ElementTree as ET

    from app.modules.report.chart_svg import drawing_to_svg
    from tests.fixtures.pdf_fonts import pdf_font_paths

    chart = block(
        "stacked_bar", [("complete", ["2"], None), ("partial", ["1"], None)], ["입력"]
    )
    chart["points"][0]["observation_state"] = "complete"
    chart["points"][1]["observation_state"] = "partial"
    picture = draw(
        chart,
        400,
        {"show_legend": False, "palette": ["#315D83"], "partial_value_opacity": 0.55},
    )
    marks = [
        item
        for item in picture.contents
        if isinstance(item, Rect)
        and item.fillColor
        and item.fillColor.rgb() == colors.HexColor("#315D83").rgb()
    ]
    assert len(marks) == 2
    assert marks[0].fillOpacity is None and marks[1].fillOpacity == 0.55
    assert all(
        item.fillColor.normalizedAlpha == 1
        for item in picture.contents
        if isinstance(item, String)
    )
    svg = ET.fromstring(drawing_to_svg(picture, pdf_font_paths()))
    assert any(
        node.get("fill-opacity") == "0.55"
        or "fill-opacity: 0.55" in node.get("style", "")
        or "fill-opacity:0.55" in node.get("style", "")
        for node in svg.iter()
    )


def test_selected_point_marker_preserves_line_and_other_series_and_adds_dot_legend():
    chart = block(
        "line",
        [("first", ["1", "2"], None), ("next", ["3", "4"], None)],
        ["actual", "baseline"],
    )
    before = deepcopy(chart)
    policy = {
        "legend_position": "bottom",
        "point_radius_pt": 0,
        "palette": ["#2365A7", "#138778"],
        "point_markers": {
            "1": {"series_index": 0, "color": "#C34C48", "radius_pt": 3.8}
        },
        "point_marker_legend": {
            "label": "탐지 후보",
            "color": "#C34C48",
            "radius_pt": 3,
        },
    }
    picture = draw(chart, 440, policy)
    red = colors.HexColor("#C34C48")
    dots = [
        item
        for item in picture.contents
        if isinstance(item, Circle) and item.fillColor == red
    ]
    assert sorted(item.r for item in dots) == [3, 3.8]
    assert not any(
        isinstance(item, Line) and item.strokeColor == red for item in picture.contents
    )
    assert not any(
        isinstance(item, Circle)
        and item.r > 0
        and item.fillColor == colors.HexColor("#138778")
        for item in picture.contents
    )
    assert any(
        isinstance(item, String) and item.text == "탐지 후보"
        for item in picture.contents
    )
    assert chart == before
