"""The optional bottom rule appears only after the last data row."""

from io import BytesIO

import pdfplumber
import pytest
from reportlab.platypus import SimpleDocTemplate

from app.modules.report.flow_pdf import _table
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def table_block(count):
    rows = [f"r{i}" for i in range(count)]
    return {
        "id": "table",
        "kind": "table",
        "style": {},
        "repeat_header": True,
        "columns": [{"id": "name", "title": "Name"}, {"id": "value", "title": "Value"}],
        "row_ids": rows,
        "cells": [
            {"row_id": row, "column_id": col, "text": f"{col}{row}", "style": {}}
            for row in rows
            for col in ("name", "value")
        ],
    }


def lines_for(count, mode, *, transpose=False, suppress_header=False, top_rule=False):
    policy = {"row_rule": mode, "border_color": "#123456", "border_width_pt": 0.7}
    if top_rule:
        policy["top_rule"] = True
    if suppress_header:
        policy["suppress_header"] = True
    if transpose:
        policy["transpose_header_column"] = "name"
    table = _table(PdfRenderer(*pdf_font_paths()), table_block(count), 220, policy)
    if table is None:
        return []
    stream = BytesIO()
    SimpleDocTemplate(
        stream,
        pagesize=(300, 200),
        leftMargin=20,
        rightMargin=20,
        topMargin=20,
        bottomMargin=20,
    ).build(table if isinstance(table, list) else [table])
    with pdfplumber.open(BytesIO(stream.getvalue())) as pdf:
        return [
            [
                line
                for line in page.lines
                if line.get("stroking_color")
                == pytest.approx((18 / 255, 52 / 255, 86 / 255), abs=1e-6)
            ]
            for page in pdf.pages
        ]


def test_bottom_rule_only_on_final_page_and_empty_table_has_none():
    assert lines_for(0, "bottom") == []
    one = lines_for(1, "bottom")
    assert [len(lines) for lines in one] == [1]
    many = lines_for(20, "bottom")
    assert len(many) > 1
    assert [len(lines) for lines in many[:-1]] == [0] * (len(many) - 1)
    assert len(many[-1]) == 1


def test_horizontal_policy_still_draws_each_row_rule():
    lines = lines_for(3, "horizontal")
    assert sum(map(len, lines)) == 4


def test_opt_in_top_rule_survives_repeated_headers_without_vertical_borders():
    one = lines_for(3, "horizontal", top_rule=True)
    assert sum(map(len, one)) == 5
    repeated = lines_for(20, "horizontal", top_rule=True)
    assert len(repeated) > 1
    assert all(lines for lines in repeated)
    # ReportLab repeats an existing coincident header-bottom line on split pages.
    # Count visible positions rather than duplicate drawing commands.
    assert sum(
        len({round(line["top"], 6) for line in lines}) for lines in repeated
    ) == 20 + 2 * len(repeated)
    assert all(
        abs(line["x1"] - line["x0"]) > 200 for lines in repeated for line in lines
    )
    assert sum(map(len, lines_for(2, "horizontal", transpose=True, top_rule=True))) == 3


def test_transposed_table_also_has_only_one_bottom_rule():
    lines = lines_for(2, "bottom", transpose=True)
    assert sum(map(len, lines)) == 1


def test_body_horizontal_excludes_header_and_preserves_data_rules_on_split():
    assert lines_for(0, "body_horizontal") == []
    assert sum(map(len, lines_for(3, "body_horizontal"))) == 3
    assert sum(map(len, lines_for(3, "body_horizontal", suppress_header=True))) == 3
    many = lines_for(20, "body_horizontal")
    assert len(many) > 1
    assert sum(map(len, many)) == 20


def test_transposed_body_horizontal_excludes_header():
    assert sum(map(len, lines_for(2, "body_horizontal", transpose=True))) == 1


def test_table_spacing_is_opt_in_and_continuations_remain_joined():
    renderer = PdfRenderer(*pdf_font_paths())
    assert _table(renderer, table_block(1), 220, {}).getSpaceAfter() == 8
    assert (
        _table(renderer, table_block(1), 220, {"space_after_pt": 0}).getSpaceAfter()
        == 0
    )
    assert (
        _table(renderer, table_block(1), 220, {"space_after_pt": 3}).getSpaceAfter()
        == 3
    )
    assert (
        _table(
            renderer,
            table_block(1),
            220,
            {"space_after_pt": 3, "_has_continuation": True},
        ).getSpaceAfter()
        == 0
    )
    transposed = _table(
        renderer,
        table_block(8),
        220,
        {"transpose_header_column": "name", "space_after_pt": 0},
    )
    assert [table.getSpaceAfter() for table in transposed] == [8, 8, 8, 0]
