"""Source table proportions remain readable without clipping longer content."""

from io import BytesIO

import pytest
from reportlab.pdfgen.canvas import Canvas

from app.modules.report.flow_pdf import _table
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def test_candidate_table_uses_source_column_widths_and_grows_for_long_cells():
    renderer = PdfRenderer(*pdf_font_paths())
    widths = [17.23, 6.04, 36.22, 7.75, 32.76]
    keys = ["source_grade", "type", "title", "length", "screen"]
    rows = ["short", "long"]
    style = {
        "font_size_pt": 8,
        "line_height": 1.2,
        "padding_pt": 3.5,
        "min_row_height_pt": 17.2,
    }
    block = {
        "columns": [{"id": key, "title": key} for key in keys],
        "row_ids": rows,
        "cells": [
            {
                "row_id": row,
                "column_id": key,
                "text": (
                    "매우 긴 설명 " * 20
                    if row == "long" and key == "screen"
                    else "짧은 내용"
                ),
                "style": style,
            }
            for row in rows
            for key in keys
        ],
        "style": style,
        "repeat_header": True,
    }
    table = _table(
        renderer,
        block,
        500,
        {"column_widths_pct": dict(zip(keys, widths, strict=True))},
    )
    table.wrapOn(Canvas(BytesIO()), 500, 10000)
    assert table._colWidths == pytest.approx([5 * value for value in widths])
    assert table._rowHeights[1] >= 17.2
    assert table._rowHeights[2] > table._rowHeights[1]
    assert table.repeatRows == 1
