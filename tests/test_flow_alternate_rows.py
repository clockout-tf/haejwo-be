"""Check alternate row backgrounds in rendered PDF tables."""

from io import BytesIO

import pdfplumber
import pytest
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import SimpleDocTemplate, Spacer

from app.modules.report.flow_pdf import _continuation_table_policies, _table
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def _block():
    columns = [{"id": "name", "title": "Name"}, {"id": "value", "title": "Value"}]
    rows = ["one", "two", "three"]
    return {
        "id": "items",
        "kind": "table",
        "title": "",
        "style": {},
        "columns": columns,
        "row_ids": rows,
        "cells": [
            {
                "row_id": row,
                "column_id": col["id"],
                "text": f"{row}-{col['id']}",
                "style": {},
            }
            for row in rows
            for col in columns
        ],
        "repeat_header": True,
    }


@pytest.mark.parametrize(
    "start, expected", [(None, [2]), ("even", [2]), ("odd", [1, 3])]
)
@pytest.mark.parametrize("suppress_header", [False, True])
def test_rendered_rows_have_requested_background(start, expected, suppress_header):
    policy = {"alternate_background": "#F1F5F7", "suppress_header": suppress_header}
    if start is not None:
        policy["alternate_start"] = start
    flowable = _table(PdfRenderer(*pdf_font_paths()), _block(), 400, policy)
    output = BytesIO()
    SimpleDocTemplate(output).build([flowable])
    page = pdfplumber.open(BytesIO(output.getvalue())).pages[0]
    backgrounds = [
        rect
        for rect in page.rects
        if rect.get("non_stroking_color")
        and tuple(round(c * 255) for c in rect["non_stroking_color"]) == (241, 245, 247)
    ]
    for index, name in enumerate(("one", "two", "three"), 1):
        word = next(w for w in page.extract_words() if w["text"] == f"{name}-name")
        assert any(
            bg["top"] <= word["top"] and bg["bottom"] >= word["bottom"]
            for bg in backgrounds
        ) == (index in expected)


def test_continuation_inherits_alternate_start():
    profile = {
        "tables": {
            "items": {"alternate_start": "odd", "alternate_background": "#F1F5F7"},
            "next": {"continuation_of": "items"},
        }
    }
    policies = _continuation_table_policies(profile, [_block()])["tables"]
    assert policies["next"]["alternate_start"] == "odd"
    assert policies["next"]["alternate_background"] == "#F1F5F7"


def test_transposed_first_body_row_uses_odd_background():
    policy = {
        "transpose_header_column": "name",
        "alternate_start": "odd",
        "alternate_background": "#F1F5F7",
    }
    tables = _table(PdfRenderer(*pdf_font_paths()), _block(), 400, policy)
    output = BytesIO()
    SimpleDocTemplate(output).build(tables)
    page = pdfplumber.open(BytesIO(output.getvalue())).pages[0]
    background = next(
        rect
        for rect in page.rects
        if rect.get("non_stroking_color")
        and tuple(round(c * 255) for c in rect["non_stroking_color"]) == (241, 245, 247)
    )
    value = next(word for word in page.extract_words() if word["text"] == "one-value")
    assert background["top"] <= value["top"] and background["bottom"] >= value["bottom"]


def test_split_table_never_leaves_header_and_empty_row_fragment():
    block = _block()
    block["row_ids"] = [f"row{index:02}" for index in range(24)]
    block["cells"] = [
        {
            "row_id": row,
            "column_id": column["id"],
            "text": f"{row} " + "Long explanatory content and context. " * 7,
            "style": {},
        }
        for row in block["row_ids"]
        for column in block["columns"]
    ]
    flowable = _table(PdfRenderer(*pdf_font_paths()), block, 400, {})
    output = BytesIO()
    SimpleDocTemplate(output).build([Spacer(1, 300), flowable])
    pdf = pdfplumber.open(BytesIO(output.getvalue()))
    all_text = ""
    for page in pdf.pages:
        text = page.extract_text() or ""
        all_text += text
        if "Name Value" in text:
            assert all(part.strip() for part in text.split("Name Value")[1:])
    assert all(row in all_text for row in block["row_ids"])


def test_repeated_header_is_not_split_with_an_empty_body_fragment():
    block = _block()
    block["columns"] = [
        {"id": name, "title": name} for name in ("title", "basis", "composition")
    ]
    block["style"] = {
        "font_size_pt": 9,
        "line_height": 1.3,
        "padding_pt": 4,
        "min_row_height_pt": 21,
        "vertical_align": "middle",
    }
    block["cells"] = [
        {
            "row_id": row,
            "column_id": column["id"],
            "text": "긴 문장으로 편성 근거와 후속 계획을 검토합니다. " * 4,
            "style": dict(block["style"]),
        }
        for row in block["row_ids"]
        for column in block["columns"]
    ]
    policy = {"header_style": {"vertical_align": "middle", "min_row_height_pt": 21}}
    table = _table(PdfRenderer(*pdf_font_paths()), block, 493, policy)
    canvas = Canvas(BytesIO())
    table.wrapOn(canvas, 493, 1000)
    assert table.splitOn(canvas, 493, 25) == []
