"""Oversized selected-name lists remain searchable across PDF pages."""

from io import BytesIO

import pdfplumber
import pytest

from app.modules.report.flow_pdf import render
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths
from tests.test_flow_print_layout import _document


@pytest.mark.parametrize(("count", "repeat"), [(1, 1200), (5, 150)])
def test_oversized_bubble_names_split_without_loss_or_duplication(count, repeat):
    document = _document()
    points = [
        {
            "id": str(index),
            "x": "0",
            "ys": ["90"],
            "size": "10",
            "series": (f"TOKEN{index} " * repeat).strip(),
        }
        for index in range(count)
    ]
    document["blocks"][2] = {
        "id": "records",
        "kind": "chart",
        "chart_kind": "bubble",
        "title": "Chart",
        "style": {},
        "points": points,
        "series_labels": ["rate"],
        "x_label": "x",
        "y_label": "y",
        "empty_policy": "empty_message",
    }
    document["print_layout"]["charts"] = {
        "records": {
            "size_label": "count",
            "point_colors": {str(index): "#008878" for index in range(count)},
            "show_legend": True,
        }
    }
    pdf = pdfplumber.open(
        BytesIO(render(PdfRenderer(*pdf_font_paths()), "Test", document))
    )
    texts = [page.extract_text() or "" for page in pdf.pages]
    assert len(texts) > 1
    assert ("1–5" if count == 5 else "[1]") in "\n".join(texts)
    assert all(
        sum(text.count(f"TOKEN{index}") for text in texts) == repeat
        for index in range(count)
    )
    assert all(text.strip() for text in texts)
