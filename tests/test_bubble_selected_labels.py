"""Selected bubble labels must survive dense layouts without collisions."""

from reportlab.graphics.shapes import Drawing, Line, String
from reportlab.lib import colors
from reportlab.pdfbase.pdfmetrics import stringWidth

from app.modules.report.flow_charts import (
    _glyph_text_box,
    _label_bubbles,
    _line_crosses_box,
)
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def test_selected_label_does_not_cross_horizontal_reference_line():
    PdfRenderer(*pdf_font_paths())
    chart = Drawing(420, 170)
    labels = [
        (100, 76, 5, "데이터 분석 영상", colors.teal),
        (260, 83, 5, "클라우드 실습", colors.teal),
    ]
    _label_bubbles(
        chart, labels, 20, 400, 5, 165, selected_only=True, reference_lines=(80,)
    )
    text = [item for item in chart.contents if isinstance(item, String)]
    assert {item.text for item in text} == {item[3] for item in labels}
    assert all(not (item.y - 2 < 81 and item.y + 8 > 79) for item in text)


def test_selected_long_names_find_a_free_position_outside_nearby_candidates():
    PdfRenderer(*pdf_font_paths())
    names = [f"클라우드 인프라 아키텍처 실습 과정 {index}" for index in range(1, 6)]
    selected = [
        (120 + index * 10, 60 + index * 3, 5, name, colors.teal)
        for index, name in enumerate(names)
    ]
    obstacles = [
        (x, y, 3, "", colors.grey) for x in (80, 300) for y in (30, 60, 90, 120)
    ]
    chart = Drawing(420, 170)
    _label_bubbles(chart, selected + obstacles, 20, 400, 5, 165, selected_only=True)
    labels = [item for item in chart.contents if isinstance(item, String)]
    assert {item.text for item in labels} == set(names)
    boxes = [
        _glyph_text_box(item.x, item.y, item.text, item.fontName, item.fontSize)
        for item in labels
    ]
    for index, box in enumerate(boxes):
        assert 20 <= box[0] < box[2] <= 400 and 5 <= box[1] < box[3] <= 165
        for other in boxes[index + 1 :]:
            assert not (
                box[0] < other[2]
                and box[2] > other[0]
                and box[1] < other[3]
                and box[3] > other[1]
            )
    for line in (item for item in chart.contents if isinstance(item, Line)):
        for box in boxes:
            inner = (box[0] + 2, box[1] + 2, box[2] - 2, box[3] - 2)
            assert not _line_crosses_box((line.x1, line.y1), (line.x2, line.y2), inner)


def test_coincident_selected_points_use_an_expandable_complete_label_area():
    PdfRenderer(*pdf_font_paths())
    names = [f"클라우드 인프라 아키텍처 실습 과정 {index}" for index in range(1, 6)]
    selected = [(200, 80, 5, name, colors.teal) for name in names]
    obstacles = [
        (x, y, 3, "", colors.grey)
        for x in (100, 300)
        for y in (10, 26, 40, 52, 62, 70, 80, 90, 98, 108, 120, 134, 150)
    ]
    chart = Drawing(420, 170)
    _label_bubbles(chart, selected + obstacles, 20, 400, 5, 165, selected_only=True)
    labels = [
        item for item in chart.contents if isinstance(item, String) and item.y > 170
    ]
    assert chart.height > 170
    assert [item.text for item in labels] == [
        f"[{i}] {name}" for i, name in enumerate(names, 1)
    ]
    assert all(item.y > 170 and item.y + 8 < chart.height for item in labels)
    assert all(abs(a.y - b.y) >= 10 for a, b in zip(labels, labels[1:]))
    assert any(
        isinstance(item, String) and item.text == "1–5" and item.y < 170
        for item in chart.contents
    )
    assert any(
        isinstance(item, Line) and (item.x1, item.y1) == (200, 80)
        for item in chart.contents
    )


def test_label_wider_than_chart_wraps_without_losing_characters():
    PdfRenderer(*pdf_font_paths())
    label = "매우 긴  원문 강의명 " * 30
    chart = Drawing(240, 140)
    _label_bubbles(
        chart, [(80, 60, 5, label, colors.teal)], 20, 220, 5, 135, selected_only=True
    )
    lines = [
        item for item in chart.contents if isinstance(item, String) and item.y > 140
    ]
    assert len(lines) > 1
    assert "".join(item.text for item in lines) == "[1] " + label
    assert all(
        item.x + stringWidth(item.text, "NotoSansKR", 7) <= chart.width - 8
        for item in lines
    )


def test_selected_labels_are_retained_when_greedy_scatter_placement_fails():
    PdfRenderer(*pdf_font_paths())
    names = [f"클라우드 인프라 아키텍처 실습 과정 {index}" for index in range(1, 6)]
    points = [
        (120 + index * 40, 60 + index * 3, 5, name, colors.teal)
        for index, name in enumerate(names)
    ]
    chart = Drawing(420, 170)
    _label_bubbles(chart, points, 20, 400, 5, 165, selected_only=True)
    texts = [item.text for item in chart.contents if isinstance(item, String)]
    assert all(any(name in text for text in texts) for name in names)


def test_equal_display_values_do_not_merge_distinct_precise_coordinates():
    PdfRenderer(*pdf_font_paths())
    label = "정확한 좌표를 확인하는 매우 긴 원문 " * 15
    points = [
        (80, 60, 5, label + "A", colors.teal),
        (80, 60, 5, label + "B", colors.teal),
    ]
    coordinates = [
        ("0.00", "90.0%", "0.00000001", "90"),
        ("0.00", "90.0%", "0.00000002", "90"),
    ]
    chart = Drawing(240, 140)
    _label_bubbles(
        chart, points, 20, 220, 5, 135, selected_only=True, coordinates=coordinates
    )
    tags = [
        item.text
        for item in chart.contents
        if isinstance(item, String) and item.y < 140
    ]
    assert sorted(tags) == ["1", "2"]
