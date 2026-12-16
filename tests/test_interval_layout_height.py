"""Respect interval chart heights while keeping all labels visible."""

from reportlab.graphics.shapes import String
from reportlab.pdfbase.pdfmetrics import stringWidth

from app.modules.report.flow_charts import draw
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def test_interval_uses_requested_height_without_changing_default():
    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": str(i), "x": f"분야 {i}", "ys": ["-1", "1", "0"]} for i in range(9)
    ]
    block = {
        "id": "interval",
        "chart_kind": "interval",
        "style": {},
        "points": points,
        "series_labels": [],
        "x_label": "",
        "y_label": "",
    }
    chart = draw(
        block, 493.104, {"render_mode": "horizontal_interval", "height_pt": 215.75}
    )
    assert chart.height == 215.75
    assert draw(block, 493.104, {"render_mode": "horizontal_interval"}).height == 248


def test_interval_expands_and_wraps_long_labels_without_clipping():
    PdfRenderer(*pdf_font_paths())
    name = "긴분야이름을확인하는항목" * 8
    points = [{"id": str(i), "x": name, "ys": ["-1", "1", "0"]} for i in range(2)]
    block = {
        "id": "interval",
        "chart_kind": "interval",
        "style": {},
        "points": points,
        "series_labels": [],
        "x_label": "",
        "y_label": "",
    }
    chart = draw(
        block, 493.104, {"render_mode": "horizontal_interval", "height_pt": 65}
    )
    labels = [
        item
        for item in chart.contents
        if isinstance(item, String) and item.text and all(c in name for c in item.text)
    ]
    assert chart.height > 65
    assert "".join(item.text for item in labels) == name * 2
    assert all(
        item.x - stringWidth(item.text, "NotoSansKR", 8) >= 0
        and 0 <= item.y < chart.height
        for item in labels
    )


def test_interval_wraps_long_axis_title_without_hiding_ticks():
    PdfRenderer(*pdf_font_paths())
    title = "긴축제목을표시합니다" * 12
    block = {
        "id": "interval",
        "chart_kind": "interval",
        "style": {},
        "points": [{"id": "a", "x": "분야", "ys": ["-1", "1", "0"]}],
        "series_labels": [],
        "x_label": "",
        "y_label": title,
    }
    chart = draw(block, 300, {"render_mode": "horizontal_interval", "height_pt": 65})
    parts = [
        item
        for item in chart.contents
        if isinstance(item, String) and item.text and all(c in title for c in item.text)
    ]
    assert len(parts) > 1
    assert "".join(item.text for item in parts) == title
    assert all(
        item.x - stringWidth(item.text, "NotoSansKR", 7) / 2 >= 0
        and item.x + stringWidth(item.text, "NotoSansKR", 7) / 2 <= chart.width
        for item in parts
    )
    assert min(item.y for item in parts) >= 0
    assert any(
        isinstance(item, String)
        and item.text == "0"
        and item.y > max(part.y for part in parts)
        for item in chart.contents
    )
