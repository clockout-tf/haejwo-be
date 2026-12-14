"""Exercise row-to-column PDF layout without changing bound editable cells."""

from copy import deepcopy
from io import BytesIO

import pdfplumber
import pytest
from pypdf import PdfReader
from reportlab.platypus import SimpleDocTemplate

from app.core.exceptions import AppError
from app.modules.report.flow_pdf import _table, render
from app.modules.report.flow_print_layout import project_profile, validate_profile
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def table(size):
    columns = [
        dict(id="rating", title="정격 Gbps"),
        dict(id="value", title="실측 Gbps"),
        dict(id="rate", title="달성률"),
    ]
    rows = [f"row_{index}" for index in range(size)]
    cells = []
    for index, row in enumerate(rows):
        for column, text in (
            ("rating", f"{10 + index}"),
            ("value", f"{index}.23"),
            ("rate", f"{index}.5%"),
        ):
            cells.append(
                {
                    "row_id": row,
                    "column_id": column,
                    "text": text,
                    "style": {
                        "font_size_pt": 9,
                        "text_align": "center",
                        "vertical_align": "middle",
                    },
                    "editable": True,
                    "edit_target": {
                        "kind": "row_cell",
                        "field_id": "network",
                        "row_id": row,
                        "cell_field_id": column,
                    },
                }
            )
    return {
        "id": "network",
        "kind": "table",
        "title": "",
        "style": {"font_size_pt": 9},
        "columns": columns,
        "row_ids": rows,
        "cells": cells,
        "repeat_header": True,
        "empty_policy": "empty_message",
    }


def doc(block):
    return {
        "page": {
            "size": "A4",
            "orientation": "portrait",
            "margin_pt": 42,
            "header": "",
            "footer": "",
            "page_numbers": True,
        },
        "blocks": [block],
        "print_layout": {
            "version": 1,
            "tables": {"network": {"transpose_header_column": "rating"}},
        },
    }


def test_transpose_real_pdf_keeps_original_cells_styles_and_row_ids():
    block = table(3)
    original = deepcopy(block)
    renderer = PdfRenderer(*pdf_font_paths())
    pdf = render(renderer, "전치 표", doc(block))
    assert block == original
    with pdfplumber.open(BytesIO(pdf)) as document:
        page = document.pages[0]
        words = {word["text"]: word for word in page.extract_words()}
        assert words["정격"]["top"] < words["실측"]["top"] < words["달성률"]["top"]
        assert words["10"]["top"] == pytest.approx(words["정격"]["top"], abs=1)
        assert words["0.23"]["top"] == pytest.approx(words["실측"]["top"], abs=1)
        assert words["10"]["x0"] == pytest.approx(words["0.23"]["x0"], abs=12)
    transposed = _table(renderer, block, 400, {"transpose_header_column": "rating"})
    assert transposed[0]._cellvalues[1][1].style.alignment == 1
    assert original["cells"][0]["edit_target"]["row_id"] == "row_0"


@pytest.mark.parametrize("mixed", [False, True])
def test_transpose_shared_column_highlight_covers_label_only_when_uniform(mixed):
    block = table(3)
    for cell in block["cells"]:
        if cell["column_id"] == "value":
            cell["style"]["background"] = (
                "#FFFFFF" if mixed and cell["row_id"] == "row_1" else "#FCEDEB"
            )
    renderer = PdfRenderer(*pdf_font_paths())
    document = doc(block)
    document["print_layout"]["tables"]["network"][
        "transpose_inherit_column_background"
    ] = True
    with pdfplumber.open(BytesIO(render(renderer, "전치 표", document))) as pdf:
        page = pdf.pages[0]
        label = next(word for word in page.extract_words() if word["text"] == "실측")
        highlighted = any(
            rect.get("non_stroking_color")
            == pytest.approx((252 / 255, 237 / 255, 235 / 255), abs=0.001)
            and rect["x0"] <= label["x0"] < label["x1"] <= rect["x1"]
            and rect["top"] <= label["top"] < label["bottom"] <= rect["bottom"]
            for rect in page.rects
        )
        assert highlighted is (not mixed)


@pytest.mark.parametrize("size", [0, 1, 9])
def test_transpose_empty_single_and_many_rows(size):
    block = table(size)
    block_before = deepcopy(block)
    renderer = PdfRenderer(*pdf_font_paths())
    pdf = render(renderer, "전치 표", doc(block))
    text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
    assert block == block_before
    if not size:
        assert "표시할 행이 없습니다." in text
    else:
        assert text.count("정격 Gbps") >= 1
        for row in range(size):
            assert f"{row}.23" in text
        assert (
            text.count("정격 Gbps") > 1 if size == 9 else text.count("정격 Gbps") == 1
        )


def test_transpose_long_cells_wrap_within_page():
    block = table(3)
    block["cells"][1]["text"] = "아주긴측정값" * 40
    pdf = render(PdfRenderer(*pdf_font_paths()), "전치 표", doc(block))
    with pdfplumber.open(BytesIO(pdf)) as document:
        for page in document.pages:
            assert all(
                0 <= char["x0"] and char["x1"] <= page.width for char in page.chars
            )
        assert "아주긴측정값" in "".join(
            page.extract_text() or "" for page in document.pages
        )


def test_transpose_profile_validates_column_and_conflicts():
    specification = {
        "blocks": [
            {
                "id": "network",
                "kind": "table",
                "columns": [{"id": "rating"}, {"id": "value"}],
            }
        ]
    }
    valid = {"version": 1, "tables": {"network": {"transpose_header_column": "rating"}}}
    validate_profile(valid, specification)
    assert (
        project_profile(valid, specification["blocks"], ordered=False)["tables"][
            "network"
        ]["transpose_header_column"]
        == "rating"
    )
    for policy in (
        {"transpose_header_column": "missing"},
        {"transpose_header_column": "rating", "hidden_column_ids": ["rating"]},
        {"transpose_header_column": "rating", "suppress_header": True},
    ):
        with pytest.raises(AppError):
            validate_profile(
                {"version": 1, "tables": {"network": policy}}, specification
            )


def test_transpose_policy_is_not_exposed_when_header_is_hidden_from_audience():
    profile = {
        "version": 1,
        "tables": {"network": {"transpose_header_column": "rating"}},
    }
    visible = [{"id": "network", "kind": "table", "columns": [{"id": "value"}]}]
    assert (
        "transpose_header_column"
        not in project_profile(profile, visible, ordered=False)["tables"]["network"]
    )


def test_transposed_header_and_body_keep_cell_style_commands():
    block = table(1)
    block["cells"][0]["style"].update(background="#CCEEFF", padding_pt=7)
    block["cells"][1]["style"].update(background="#FFEECC", min_row_height_pt=32)
    rendered = _table(
        PdfRenderer(*pdf_font_paths()),
        block,
        400,
        {"transpose_header_column": "rating"},
    )[0]
    assert any(
        command[0] == "BACKGROUND" and command[1] == (1, 0)
        for command in rendered._bkgrndcmds
    )
    assert any(
        command[0] == "BACKGROUND" and command[1] == (1, 1)
        for command in rendered._bkgrndcmds
    )
    assert rendered._minRowHeights[1] == 32


@pytest.mark.parametrize(
    "label_style,expected_font", [(None, "Bold"), ({"bold": False}, "Regular")]
)
def test_transposed_row_label_style_changes_only_body_labels(
    label_style, expected_font
):
    block = table(1)
    block["cells"][1]["style"]["bold"] = True
    original = deepcopy(block)
    policy = {"transpose_header_column": "rating"}
    if label_style is not None:
        policy["transpose_row_label_style"] = label_style
    tables = _table(PdfRenderer(*pdf_font_paths()), block, 400, policy)
    stream = BytesIO()
    SimpleDocTemplate(stream).build(tables)
    with pdfplumber.open(BytesIO(stream.getvalue())) as document:
        chars = document.pages[0].chars
        assert expected_font in next(c["fontname"] for c in chars if c["text"] == "실")
        assert "Bold" in next(c["fontname"] for c in chars if c["text"] == "정")
        assert "Bold" in next(c["fontname"] for c in chars if c["text"] == "0")
    assert block == original
