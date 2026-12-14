from copy import deepcopy
from decimal import Decimal
from io import BytesIO
from xml.etree import ElementTree as ET

import pytest
from reportlab.graphics import renderPDF
from reportlab.graphics.shapes import Drawing, Line, Rect, String
from reportlab.lib.colors import HexColor
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from app.core.exceptions import AppError
from app.modules.report.chart_svg import drawing_to_svg
from app.modules.report.flow_charts import draw
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def chart(values):
    return dict(
        chart_kind="inline_bars",
        style={},
        x_label="과정 ID",
        y_label="세션(건)",
        points=[
            dict(
                id=f"r_{i}",
                x="원자료 과정 식별자 " + str(i),
                ys=[value],
                series=None,
                size=None,
            )
            for i, value in enumerate(values)
        ],
    )


def strings(drawing):
    return [item.text for item in drawing.contents if isinstance(item, String)]


def test_source_identity_lines_survive_shared_pdf_and_svg_chart():
    PdfRenderer(*pdf_font_paths())
    block = chart(["1234.565"])
    block["points"][0]["x"] = "resource-001\nproject-alpha · standard"
    original = deepcopy(block)
    picture = draw(
        block,
        500,
        {"render_mode": "magnitude_track", "value_fixed_decimals": 2},
    )
    labels = strings(picture)
    assert "resource-001" in labels
    assert "project-alpha · standard" in labels
    assert "1,234.57" in labels
    assert not any("\n" in label for label in labels)
    assert drawing_to_svg(picture, pdf_font_paths()).startswith("<svg")
    assert block == original


@pytest.mark.parametrize("values", [("-30", "-15"), ("-30", "15"), ("-0.5", "0")])
def test_unsigned_magnitude_axis_keeps_negative_values_inside_tracks(values):
    PdfRenderer(*pdf_font_paths())
    block = chart(values)
    original = deepcopy(block)
    picture = draw(
        block,
        500,
        {
            "render_mode": "magnitude_track",
            "axis_contract": {"x": {"bounds": [None, None]}},
            "palette": ["#007E83"],
            "track_color": "#F4F7F9",
            "value_fixed_decimals": 2,
            "value_suffix": "%",
        },
    )
    tracks = [
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#F4F7F9")
    ]
    bars = [
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#007E83")
    ]
    magnitudes = [abs(Decimal(value)) for value in values if Decimal(value)]
    assert len(tracks) == len(values)
    assert len(bars) == len(magnitudes)
    for bar in bars:
        assert bar.x == pytest.approx(tracks[0].x)
        assert bar.x + bar.width < tracks[0].x + tracks[0].width
    for bar, magnitude in zip(bars, magnitudes, strict=True):
        assert bar.width / bars[0].width == pytest.approx(
            float(magnitude / magnitudes[0])
        )
    assert {f"{Decimal(value):.2f}%" for value in values} <= set(strings(picture))
    assert block == original


def overlaps(first, second):
    return (
        first[0] < second[2]
        and first[2] > second[0]
        and first[1] < second[3]
        and first[3] > second[1]
    )


def bounds(item):
    if isinstance(item, String):
        return item.getBounds()
    return item.x, item.y, item.x + item.width, item.y + item.height


def assert_value_labels_avoid_bars_and_canvas_edges(picture, suffix, bar_colors):
    labels = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.text.endswith(suffix)
    ]
    bars = [
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor in bar_colors
    ]

    assert labels
    assert bars
    for label in labels:
        label_bounds = bounds(label)
        assert label_bounds[0] >= 0
        assert label_bounds[1] >= 0
        assert label_bounds[2] <= picture.width
        assert label_bounds[3] <= picture.height
        assert not any(overlaps(label_bounds, bounds(bar)) for bar in bars)
    for index, first in enumerate(labels):
        for second in labels[index + 1 :]:
            assert not overlaps(bounds(first), bounds(second))


def test_source_horizontal_plot_is_vector_with_axes_instead_of_a_table():
    PdfRenderer(*pdf_font_paths())
    block = chart(["12.25", "0", "-3.25", None])
    before = deepcopy(block)
    picture = draw(block, 420, dict(render_mode="horizontal_bar", height_pt=190))
    assert isinstance(picture, Drawing)
    assert picture.height == 190
    assert "12.3" in strings(picture) and "-3.3" in strings(picture)
    assert "0" in strings(picture) and "미관측" in strings(picture)
    assert "세션(건)" in strings(picture)
    assert block == before
    svg = ET.fromstring(drawing_to_svg(picture, pdf_font_paths()))
    assert not svg.findall(".//{http://www.w3.org/2000/svg}text")
    assert svg.findall(".//{http://www.w3.org/2000/svg}path")


@pytest.mark.parametrize("track_color", [None, "#E0F0EA"])
def test_signed_track_keeps_negative_direction_and_respects_explicit_background(
    track_color,
):
    PdfRenderer(*pdf_font_paths())
    policy = {
        "render_mode": "magnitude_track",
        "zero_line": {"color": "#A4AFBA", "width_pt": 0.6},
        "axis_contract": {"x": {"bounds": [None, None]}},
        "point_colors": {"r_0": "#138778", "r_1": "#C34C48"},
    }
    if track_color is not None:
        policy["track_color"] = track_color
    picture = draw(chart(["-2591.2", "118.37"]), 300, policy)
    zero = next(
        item
        for item in picture.contents
        if isinstance(item, Line) and item.strokeColor == HexColor("#A4AFBA")
    )
    negative = next(
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#138778")
    )
    assert negative.x < zero.x1
    assert negative.x + negative.width == pytest.approx(zero.x1)
    assert any(
        isinstance(item, Rect) and item.fillColor == HexColor(track_color or "#FFFFFF")
        for item in picture.contents
    )


def test_explicit_text_padding_restores_row_pitch_without_shrinking_fonts():
    PdfRenderer(*pdf_font_paths())
    block = chart(["1", "2", "3", "4"])
    for point in block["points"]:
        point["x"] = point["id"]
    base_policy = {
        "render_mode": "magnitude_track",
        "height_pt": 65,
        "row_min_height_pt": 14.75,
        "plot_margins_pt": {"left": 50, "right": 40, "top": 8, "bottom": 5},
        "label_style": {"font_size_pt": 8},
        "value_style": {"font_size_pt": 8.2},
    }
    compact_policy = deepcopy(base_policy)
    compact_policy["label_style"]["padding_pt"] = 2
    compact_policy["value_style"]["padding_pt"] = 2
    default = draw(block, 300, base_policy)
    compact = draw(block, 300, compact_policy)
    assert default.height > compact.height
    assert compact.height == 65
    labels = [item for item in compact.contents if isinstance(item, String)]
    assert {item.fontSize for item in labels if item.text.startswith("r_")} == {8}
    assert {item.fontSize for item in labels if item.text == "1"} == {8.2}

    long = deepcopy(block)
    long["points"][0]["x"] = "독립적으로 확인할 긴 과정 이름 " * 8
    assert draw(long, 300, compact_policy).height > compact.height
    compact_policy["value_style"]["padding_pt"] = -1
    with pytest.raises(AppError):
        draw(block, 300, compact_policy)


def test_source_magnitude_track_keeps_signed_value_suffix_and_source_fonts():
    PdfRenderer(*pdf_font_paths())
    picture = draw(
        chart(["-1.25", "2.25"]),
        420,
        dict(
            render_mode="magnitude_track",
            value_suffix="%",
            domain_step=5,
            value_style=dict(font_size_pt=10, bold=True, foreground="#172F43"),
        ),
    )
    assert "-1.3%" in strings(picture) and "2.3%" in strings(picture)
    assert any(
        isinstance(item, String) and item.fontName == "NotoSansKRBold"
        for item in picture.contents
    )
    assert "세션(건)" not in strings(picture)
    legacy_track = next(
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#F2F6FA")
    )
    value_labels = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.text.endswith("%")
    ]
    widest_value = max(
        stringWidth(item.text, item.fontName, item.fontSize) for item in value_labels
    )
    legacy_right = picture.width - widest_value - 16
    assert legacy_track.x + legacy_track.width == pytest.approx(legacy_right)
    assert value_labels[0].x == pytest.approx(legacy_right + 8)


def test_signed_magnitude_track_draws_zero_origin_and_plus_for_numeric_values():
    PdfRenderer(*pdf_font_paths())
    block = chart(["2", "-3"])
    picture = draw(
        block,
        420,
        {
            "render_mode": "magnitude_track",
            "value_fixed_decimals": 2,
            "value_show_positive_sign": True,
            "value_style": {"font_size_pt": 8.2},
            "value_sign_colors": {
                "positive": "#C34C48",
                "negative": "#138778",
            },
            "point_colors": {"r_0": "#C34C48", "r_1": "#138778"},
            "zero_line": {"color": "#A4AFBA", "width_pt": 0.6},
            "track_color": "#FFFFFF",
        },
    )

    assert isinstance(picture, Drawing)
    value_labels = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.text in {"+2.00", "-3.00"}
    ]
    assert [item.text for item in value_labels] == ["+2.00", "-3.00"]

    bars = [
        item
        for item in picture.contents
        if isinstance(item, Rect)
        and item.fillColor in {HexColor("#C34C48"), HexColor("#138778")}
    ]
    assert [item.fillColor for item in bars] == [
        HexColor("#C34C48"),
        HexColor("#138778"),
    ]
    zero_lines = [
        item
        for item in picture.contents
        if isinstance(item, Line) and item.strokeColor == HexColor("#A4AFBA")
    ]
    assert len(zero_lines) == 1
    zero = zero_lines[0]
    assert bars[0].x == pytest.approx(zero.x1)
    assert bars[1].x + bars[1].width == pytest.approx(zero.x1)
    assert picture.contents.index(zero) < min(
        picture.contents.index(label) for label in value_labels
    )


def test_horizontal_track_restores_source_margins_row_pitch_and_value_anchor():
    PdfRenderer(*pdf_font_paths())
    block = chart(["4.04", "2.83", "2.07", "1.92", "1.12"])
    for point, label in zip(
        block["points"], ["디스크 쓰기", "디스크 읽기", "메모리", "네트워크", "CPU"]
    ):
        point["x"] = label

    width = 511.276
    picture = draw(
        block,
        width,
        {
            "render_mode": "magnitude_track",
            "height_pt": 128,
            "plot_margins_pt": {
                "left": 95,
                "right": 66,
                "top": 10.353,
                "bottom": 4.647,
            },
            "row_min_height_pt": 25,
            "bar_height_pt": 13,
            "track_color": "#F4F7F9",
            "track_radius_pt": 3,
            "value_suffix": "%",
            "value_fixed_decimals": 2,
            "label_style": {"font_size_pt": 9.8, "foreground": "#516575"},
            "value_style": {
                "font_size_pt": 10,
                "bold": True,
                "foreground": "#172F43",
                "text_align": "right",
            },
        },
    )

    assert isinstance(picture, Drawing)
    assert picture.height == 128
    tracks = [
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#F4F7F9")
    ]
    assert len(tracks) == 5
    assert all(item.x == 95 for item in tracks)
    assert all(item.x + item.width == pytest.approx(width - 66) for item in tracks)
    assert all(item.height == 13 for item in tracks)
    assert all(item.rx == 3 and item.ry == 3 for item in tracks)
    assert [tracks[index].y - tracks[index + 1].y for index in range(4)] == [25] * 4

    values = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.text.endswith("%")
    ]
    assert len(values) == 5
    assert all(item.x == width and item.textAnchor == "end" for item in values)


def test_cpu_track_uses_its_source_height_and_integer_value_labels():
    PdfRenderer(*pdf_font_paths())
    block = chart(["2546", "3957", "5263", "7946", "10626"])
    for point, label in zip(
        block["points"], ["16코어", "24코어", "32코어", "48코어", "64코어"]
    ):
        point["x"] = label

    width = 511.276
    picture = draw(
        block,
        width,
        {
            "render_mode": "magnitude_track",
            "height_pt": 127,
            "plot_margins_pt": {
                "left": 95,
                "right": 66,
                "top": 11.18,
                "bottom": 2.82,
            },
            "row_min_height_pt": 25,
            "bar_height_pt": 13,
            "track_color": "#F4F7F9",
            "track_radius_pt": 3,
            "value_fixed_decimals": 0,
            "label_style": {"font_size_pt": 9.8, "foreground": "#516575"},
            "value_style": {
                "font_size_pt": 10,
                "bold": True,
                "foreground": "#172F43",
                "text_align": "right",
            },
        },
    )

    assert isinstance(picture, Drawing)
    assert picture.height == 127
    tracks = [
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#F4F7F9")
    ]
    assert len(tracks) == 5
    assert all(item.x == 95 for item in tracks)
    assert all(item.x + item.width == pytest.approx(width - 66) for item in tracks)
    assert all(item.height == 13 for item in tracks)
    assert all(item.rx == 3 and item.ry == 3 for item in tracks)
    assert [tracks[index].y - tracks[index + 1].y for index in range(4)] == [25] * 4

    values = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.x == width and item.textAnchor == "end"
    ]
    assert [item.text for item in values] == [
        "2,546",
        "3,957",
        "5,263",
        "7,946",
        "10,626",
    ]


def test_horizontal_track_grows_for_long_labels_and_value_width():
    PdfRenderer(*pdf_font_paths())
    block = chart(["12345678901234567890", "2", "3", "4", "5"])
    long_label = "긴 원자료 식별자 " * 30
    block["points"][0]["x"] = long_label
    policy = {
        "render_mode": "magnitude_track",
        "height_pt": 128,
        "plot_margins_pt": {
            "left": 95,
            "right": 66,
            "top": 10.353,
            "bottom": 4.647,
        },
        "row_min_height_pt": 25,
        "bar_height_pt": 13,
        "value_fixed_decimals": 0,
        "label_style": {"font_size_pt": 9.8},
        "value_style": {"font_size_pt": 10, "text_align": "right"},
    }

    picture = draw(block, 320, policy)
    assert isinstance(picture, Drawing)
    assert picture.height > 128

    track = next(
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#F2F6FA")
    )
    assert track.x == 95
    assert track.x + track.width < 320 - 66
    values = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.x == 320 and item.textAnchor == "end"
    ]
    assert len(values) == 5
    assert long_label.replace(" ", "") in "".join(strings(picture)).replace(" ", "")


def test_zero_and_narrow_track_bars_keep_values_and_clamp_pdf_corner_radius():
    PdfRenderer(*pdf_font_paths())
    block = chart(["0", "0.01", "100"])
    policy = {
        "render_mode": "magnitude_track",
        "height_pt": 128,
        "plot_margins_pt": {
            "left": 95,
            "right": 66,
            "top": 10.353,
            "bottom": 4.647,
        },
        "axis_contract": {"x": {"bounds": [0, 100]}},
        "row_min_height_pt": 25,
        "bar_height_pt": 13,
        "track_color": "#F4F7F9",
        "track_radius_pt": 3,
        "value_fixed_decimals": 2,
        "value_style": {"font_size_pt": 10, "text_align": "right"},
    }
    picture = draw(block, 511.276, policy)
    assert isinstance(picture, Drawing)
    assert "0.00" in strings(picture)

    class RadiusRecordingCanvas(Canvas):
        def __init__(self, buffer):
            super().__init__(buffer, pagesize=(620, 900))
            self.rounded_rectangles = []

        def roundRect(self, x, y, width, height, radius, stroke=1, fill=0):
            self.rounded_rectangles.append((x, y, width, height, radius))
            return super().roundRect(x, y, width, height, radius, stroke, fill)

    buffer = BytesIO()
    canvas = RadiusRecordingCanvas(buffer)
    renderPDF.draw(picture, canvas, 0, 0)
    canvas.save()

    narrow_rectangles = [
        values for values in canvas.rounded_rectangles if 0 < values[2] < 6
    ]
    assert len(narrow_rectangles) == 1
    assert narrow_rectangles[0][4] == pytest.approx(narrow_rectangles[0][2] / 2)
    assert len(canvas.rounded_rectangles) == 5


def test_all_unobserved_stays_unobserved_but_observed_zero_is_drawn():
    PdfRenderer(*pdf_font_paths())
    assert draw(chart([None]), 420, dict(render_mode="horizontal_bar")) is None
    assert isinstance(
        draw(chart(["0"]), 420, dict(render_mode="horizontal_bar")), Drawing
    )


def test_magnitude_track_colors_prefer_point_then_category_then_palette():
    PdfRenderer(*pdf_font_paths())
    block = chart(["11", "22", "33"])
    block["points"][0]["x"] = "정상"
    block["points"][1]["x"] = "이상"
    block["points"][2]["x"] = "기타"
    policy = {
        "render_mode": "magnitude_track",
        "value_fixed_decimals": 0,
        "value_style": {"font_size_pt": 10},
        "palette": ["#808080"],
        "category_colors": {"정상": "#555555", "이상": "#CC2222"},
        "point_colors": {"r_0": "#007F83"},
    }

    picture = draw(block, 420, policy)
    bars = [
        item
        for item in picture.contents
        if isinstance(item, Rect)
        and item.fillColor
        in {
            HexColor("#007F83"),
            HexColor("#CC2222"),
            HexColor("#808080"),
        }
    ]
    values = [
        item
        for item in picture.contents
        if isinstance(item, String)
        and item.fontSize == 10
        and item.text in {"11", "22", "33"}
    ]

    assert [item.fillColor for item in bars] == [
        HexColor("#007F83"),
        HexColor("#CC2222"),
        HexColor("#808080"),
    ]
    assert [item.text for item in values] == ["11", "22", "33"]
    assert [bar.y + bar.height / 2 for bar in bars] == pytest.approx(
        [label.y + label.fontSize * 0.4 for label in values]
    )


def test_long_source_labels_grow_height_and_keep_all_characters():
    PdfRenderer(*pdf_font_paths())
    block = chart(["1234567890123456789"])
    label = "긴 원자료 식별자 한글 이름" * 9
    block["points"][0]["x"] = label
    picture = draw(block, 320, dict(render_mode="horizontal_bar", height_pt=80))
    assert picture.height > 80
    assert label in "".join(strings(picture))
    assert any(
        value.replace(",", "") == "1234567890123456789" for value in strings(picture)
    )


def test_nonfinite_or_multiseries_does_not_silently_change_source_semantics():
    PdfRenderer(*pdf_font_paths())
    for block in (chart(["Infinity"]), chart(["1"])):
        if block["points"][0]["ys"] == ["1"]:
            block["points"][0]["ys"].append("2")
        with pytest.raises(AppError):
            draw(block, 420, dict(render_mode="horizontal_bar"))


def test_secondary_value_column_has_its_declared_font_and_stays_separate():
    PdfRenderer(*pdf_font_paths())
    block = chart(["8", "2"])
    for point, primary, secondary in zip(
        block["points"], ("8회", "2회"), ("80%", "20%")
    ):
        point.update(label=primary, secondary_label=secondary)
    policy = {
        "render_mode": "magnitude_track",
        "value_label_position": "column",
        "plot_margins_pt": {"left": 123, "right": 207, "top": 8, "bottom": 8},
        "value_style": {"font_size_pt": 9.5, "bold": True},
        "secondary_value_style": {"font_size_pt": 9, "foreground": "#637487"},
    }
    picture = draw(block, 515, policy)
    primary = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.text in {"8회", "2회"}
    ]
    secondary = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.text in {"80%", "20%"}
    ]
    assert len(primary) == len(secondary) == 2
    assert primary[0].x == primary[1].x
    assert all(
        item.fontName == "NotoSansKRBold" and item.fontSize == 9.5 for item in primary
    )
    assert all(
        item.fontName == "NotoSansKR"
        and item.fontSize == 9
        and item.fillColor == HexColor("#637487")
        for item in secondary
    )
    for first, second in zip(primary, secondary):
        assert first.x + stringWidth(first.text, first.fontName, first.fontSize) < (
            second.x - stringWidth(second.text, second.fontName, second.fontSize)
        )


def test_bar_end_label_moves_to_a_lane_only_when_it_overlaps_a_full_bar():
    PdfRenderer(*pdf_font_paths())
    block = chart(["20", "50"])
    policy = {
        "render_mode": "magnitude_track",
        "value_label_position": "bar_end",
        "axis_contract": {"x": {"bounds": [0, 100]}},
        "value_fixed_decimals": 0,
        "value_suffix": "%",
        "value_style": {"font_size_pt": 10},
        "height_pt": 72,
    }

    picture = draw(block, 500, policy)
    bars = [
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#276C9F")
    ]
    labels = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.text.endswith("%")
    ]

    assert len(bars) == len(labels) == 2
    assert [label.text for label in labels] == ["20%", "50%"]
    assert [label.y + label.fontSize * 0.4 for label in labels] == pytest.approx(
        [bar.y + bar.height / 2 for bar in bars]
    )
    assert [bar.height for bar in bars] == pytest.approx([13, 13])
    assert picture.height == 72


def test_full_bar_end_label_stays_in_its_reserved_column_when_it_fits():
    PdfRenderer(*pdf_font_paths())
    block = chart(["100"])
    block["points"][0]["x"] = "전체"
    picture = draw(
        block,
        500,
        {
            "render_mode": "magnitude_track",
            "value_label_position": "bar_end",
            "axis_contract": {"x": {"bounds": [0, 100]}},
            "value_fixed_decimals": 2,
            "value_suffix": "%",
            "value_style": {
                "font_size_pt": 9,
                "bold": True,
                "foreground": "#9D4B1F",
            },
            "plot_margins_pt": {"left": 47.26, "right": 2.41, "top": 8, "bottom": 5},
            "height_pt": 85.2,
            "row_min_height_pt": 28.8,
            "bar_height_pt": 15.69,
        },
    )

    bar = next(
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#276C9F")
    )
    label = next(
        item
        for item in picture.contents
        if isinstance(item, String) and item.text == "100.00%"
    )

    assert label.y + label.fontSize * 0.4 == pytest.approx(bar.y + bar.height / 2)
    assert not overlaps(bounds(label), bounds(bar))
    assert label.x - bounds(bar)[2] == pytest.approx(8)


def test_bar_end_labels_for_full_zero_and_signed_values_use_safe_lanes():
    PdfRenderer(*pdf_font_paths())
    block = chart(["100", "0", "-100"])
    for point, label in zip(block["points"], ("전체", "없음", "음수")):
        point["x"] = label
    block["points"][0]["secondary_label"] = "n=100"
    block["points"][1]["secondary_label"] = "n=0"
    block["points"][2]["secondary_label"] = "n=100"
    colors_by_id = {
        "r_0": "#B36B31",
        "r_1": "#167F82",
        "r_2": "#356A9A",
    }
    picture = draw(
        block,
        500,
        {
            "render_mode": "magnitude_track",
            "value_label_position": "bar_end",
            "axis_contract": {"x": {"bounds": [-100, 100]}},
            "zero_line": {"color": "#8995A1", "width_pt": 0.6},
            "value_fixed_decimals": 0,
            "value_suffix": "%",
            "plot_margins_pt": {"left": 25, "right": 100, "top": 8, "bottom": 5},
            "row_min_height_pt": 20,
            "bar_height_pt": 10,
            "value_style": {"font_size_pt": 10, "bold": True},
            "secondary_value_style": {"font_size_pt": 8.5, "foreground": "#637487"},
            "point_colors": colors_by_id,
        },
    )

    assert isinstance(picture, Drawing)
    assert picture.height > 72
    assert {"100%", "0%", "-100%"}.issubset(strings(picture))
    tracks = [
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#FFFFFF")
    ]
    zero_label = next(
        item
        for item in picture.contents
        if isinstance(item, String) and item.text == "0%"
    )
    assert zero_label.y + zero_label.fontSize * 0.4 == pytest.approx(
        tracks[1].y + tracks[1].height / 2
    )
    assert_value_labels_avoid_bars_and_canvas_edges(
        picture,
        "%",
        {HexColor(color) for color in colors_by_id.values()},
    )


def test_long_bar_end_label_lane_expands_rows_without_shrinking_value_text():
    PdfRenderer(*pdf_font_paths())
    block = chart(["100", "100"])
    for point, label in zip(block["points"], ("첫 번째 기준", "두 번째 기준")):
        point["x"] = label
        point["secondary_label"] = "n=100"
    colors_by_id = {"r_0": "#B36B31", "r_1": "#356A9A"}
    picture = draw(
        block,
        420,
        {
            "render_mode": "magnitude_track",
            "value_label_position": "bar_end",
            "axis_contract": {"x": {"bounds": [0, 100]}},
            "value_fixed_decimals": 4,
            "value_suffix": "%",
            "plot_margins_pt": {"left": 50, "right": 100, "top": 8, "bottom": 5},
            "row_min_height_pt": 20,
            "bar_height_pt": 10,
            "value_style": {"font_size_pt": 12},
            "secondary_value_style": {"font_size_pt": 8.5, "foreground": "#637487"},
            "point_colors": colors_by_id,
        },
    )

    assert isinstance(picture, Drawing)
    assert picture.height > 72
    assert "100.0000%" in strings(picture)
    assert all(
        item.fontSize == 12
        for item in picture.contents
        if isinstance(item, String) and item.text.endswith("%")
    )
    assert_value_labels_avoid_bars_and_canvas_edges(
        picture,
        "%",
        {HexColor(color) for color in colors_by_id.values()},
    )
