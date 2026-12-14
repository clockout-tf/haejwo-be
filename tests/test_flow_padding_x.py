"""Horizontal padding applies to normal and transposed table cells."""

from io import BytesIO

import pdfplumber
import pytest
from reportlab.platypus import SimpleDocTemplate

from app.modules.report.flow_pdf import _table
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def _render_table(
    horizontal,
    *,
    transpose=False,
    align="left",
    header_horizontal=None,
    return_table=False,
    padding=3.5,
    row_count=1,
    vertical_align="top",
    min_row_height=0,
):
    style = {
        "font_size_pt": 8.5,
        "line_height": 1.2,
        "padding_pt": padding,
        "text_align": align,
        "vertical_align": vertical_align,
        "min_row_height_pt": min_row_height,
    }
    if horizontal is not None:
        style["padding_x_pt"] = horizontal
    block = {
        "id": "records",
        "kind": "table",
        "title": "",
        "style": style,
        "columns": [{"id": "name", "title": "Name"}, {"id": "value", "title": "Value"}],
        "row_ids": ["one"],
        "cells": [
            {
                "row_id": "one",
                "column_id": "name",
                "text": "Alpha",
                "style": dict(style),
            },
            {
                "row_id": "one",
                "column_id": "value",
                "text": "Beta",
                "style": dict(style),
            },
        ],
        "repeat_header": True,
    }
    if row_count > 1:
        block["row_ids"] = [str(index) for index in range(row_count)]
        block["cells"] = [
            {**cell, "row_id": row_id}
            for row_id in block["row_ids"]
            for cell in block["cells"]
        ]
    policy = {"transpose_header_column": "name"} if transpose else {}
    if header_horizontal is not None:
        policy["header_style"] = {"padding_x_pt": header_horizontal}
    table = _table(PdfRenderer(*pdf_font_paths()), block, 400, policy)
    if return_table:
        return table
    output = BytesIO()
    SimpleDocTemplate(output).build(table if isinstance(table, list) else [table])
    with pdfplumber.open(BytesIO(output.getvalue())) as pdf:
        return {word["text"]: word for word in pdf.pages[0].extract_words()}


@pytest.mark.parametrize("transpose", [False, True])
@pytest.mark.parametrize("horizontal", [0, 5.3])
def test_padding_x_changes_horizontal_and_applies_header_vertical_padding(
    transpose, horizontal
):
    baseline = _render_table(None, transpose=transpose)
    changed = _render_table(horizontal, transpose=transpose)
    for text in ("Name", "Alpha", "Value", "Beta"):
        previous = 6 if text in ("Name", "Value") else 3.5
        assert changed[text]["x0"] - baseline[text]["x0"] == pytest.approx(
            horizontal - previous, abs=0.05
        )
        expected_vertical = (
            (-0.5 if text == "Name" else 0)
            if transpose
            else (0.5 if text in ("Name", "Value") else 1)
        )
        assert changed[text]["top"] - baseline[text]["top"] == pytest.approx(
            expected_vertical, abs=0.05
        )


def test_opt_in_header_height_uses_declared_vertical_padding():
    previous = _render_table(None, return_table=True, padding=2.45)
    changed = _render_table(4.55, return_table=True, padding=2.45)
    previous.wrap(400, 1000)
    changed.wrap(400, 1000)
    assert previous._rowHeights[0] - changed._rowHeights[0] == pytest.approx(1.1)
    assert previous._cellStyles[0][0].topPadding == 3
    assert changed._cellStyles[0][0].topPadding == 2.45
    assert changed._cellStyles[0][0].bottomPadding == 2.45
    assert changed.repeatRows == 1


def test_repeated_header_preserves_opt_in_vertical_padding():
    table = _render_table(4.55, return_table=True, padding=2.45, row_count=8)
    pieces = table.split(400, 70)
    assert len(pieces) == 2
    for piece in pieces:
        piece.wrap(400, 1000)
        assert piece._rowHeights[0] == pytest.approx(15.1)
        assert piece._cellStyles[0][0].topPadding == 2.45
        assert piece._cellStyles[0][0].bottomPadding == 2.45


def test_normal_right_aligned_cells_respect_right_padding():
    baseline = _render_table(None, align="right")
    changed = _render_table(5.3, align="right")
    for text in ("Name", "Alpha", "Value", "Beta"):
        previous = 6 if text in ("Name", "Value") else 3.5
        assert changed[text]["x1"] - baseline[text]["x1"] == pytest.approx(
            previous - 5.3, abs=0.05
        )


def test_표의_가로_네_정렬이_실제_PDF_문자_위치에_적용된다():
    rendered = {
        alignment: _render_table(5.3, align=alignment)
        for alignment in ("left", "center", "right", "justify")
    }
    for text in ("Alpha", "Beta"):
        assert (
            rendered["left"][text]["x0"]
            < rendered["center"][text]["x0"]
            < rendered["right"][text]["x0"]
        )
        # A final, single line is left aligned in a justified paragraph.
        assert rendered["justify"][text]["x0"] == pytest.approx(
            rendered["left"][text]["x0"], abs=0.05
        )
        for words in rendered.values():
            assert words[text]["x1"] - words[text]["x0"] == pytest.approx(
                rendered["left"][text]["x1"] - rendered["left"][text]["x0"],
                abs=0.05,
            )


def test_표의_세로_세_정렬이_실제_PDF_문자_위치에_적용된다():
    rendered = {
        alignment: _render_table(5.3, vertical_align=alignment, min_row_height=48)
        for alignment in ("top", "middle", "bottom")
    }
    for text in ("Alpha", "Beta"):
        assert (
            rendered["top"][text]["top"]
            < rendered["middle"][text]["top"]
            < rendered["bottom"][text]["top"]
        )
        assert (
            rendered["middle"][text]["top"] - rendered["top"][text]["top"]
        ) == pytest.approx(
            rendered["bottom"][text]["top"] - rendered["middle"][text]["top"],
            abs=0.05,
        )


@pytest.mark.parametrize("transpose", [False, True])
def test_header_override_does_not_change_body_padding(transpose):
    baseline = _render_table(5.3, transpose=transpose)
    changed = _render_table(5.3, transpose=transpose, header_horizontal=2)
    assert changed["Name"]["x0"] - baseline["Name"]["x0"] == pytest.approx(
        -3.3, abs=0.05
    )
    if not transpose:
        assert changed["Alpha"]["x0"] == pytest.approx(
            baseline["Alpha"]["x0"], abs=0.05
        )
        assert changed["Beta"]["x0"] == pytest.approx(baseline["Beta"]["x0"], abs=0.05)
