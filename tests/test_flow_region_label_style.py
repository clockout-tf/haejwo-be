"""Region labels use an optional style without changing theme defaults."""

from io import BytesIO

import pdfplumber
import pytest
from reportlab.platypus import SimpleDocTemplate

from app.modules.report.flow_pdf import _region_row, render
from app.modules.report.flow_print_layout import project_profile
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def render_label(style=None):
    renderer = PdfRenderer(*pdf_font_paths())
    block = {
        "id": "body",
        "kind": "field",
        "title": "",
        "text": "내용",
        "level": "paragraph",
        "style": {},
        "required_display": False,
    }
    region = {"width_pct": 100, "block_ids": ["body"], "label": "WEEK IN REVIEW"}
    if style is not None:
        region["label_style"] = style
    flowables = list(
        _region_row(
            renderer,
            {"body": block},
            400,
            {"theme": {"accent": "#007E78"}},
            {"regions": [region]},
        )
    )
    output = BytesIO()
    SimpleDocTemplate(output).build(flowables)
    with pdfplumber.open(BytesIO(output.getvalue())) as pdf:
        return next(char for char in pdf.pages[0].chars if char["text"] == "W")


def test_region_label_style_changes_only_opted_in_color():
    original = render_label()
    updated = render_label({"foreground": "#164C49"})
    assert original["non_stroking_color"] == pytest.approx((0, 126 / 255, 120 / 255))
    assert updated["non_stroking_color"] == pytest.approx(
        (22 / 255, 76 / 255, 73 / 255), abs=1e-6
    )
    assert updated["size"] == pytest.approx(original["size"])
    assert updated["fontname"] == original["fontname"]


def test_brand_style_keeps_header_suffix_and_projection():
    block = {
        "id": "body",
        "kind": "fixed",
        "title": "",
        "text": "내용",
        "level": "paragraph",
        "style": {},
        "required_display": False,
    }
    profile = {
        "version": 1,
        "header_text": "INVESTLENS   RESEARCH",
        "theme": {"accent": "#007E78", "muted": "#647675"},
        "header_brand_style": {"foreground": "#164C49"},
    }
    projected = project_profile(profile, [block], ordered=False)
    assert projected["header_brand_style"] == profile["header_brand_style"]
    doc = {
        "page": {
            "size": "A4",
            "orientation": "portrait",
            "margin_pt": 42,
            "header": "",
            "footer": "",
            "page_numbers": False,
        },
        "blocks": [block],
        "print_layout": projected,
    }
    pdf = render(PdfRenderer(*pdf_font_paths()), "title", doc)
    with pdfplumber.open(BytesIO(pdf)) as document:
        chars = document.pages[0].chars
        brand = next(char for char in chars if char["text"] == "I")
        suffix = next(char for char in chars if char["text"] == "R")
    assert brand["size"] == pytest.approx(11)
    assert brand["non_stroking_color"] == pytest.approx(
        (22 / 255, 76 / 255, 73 / 255), abs=1e-6
    )
    assert suffix["size"] == pytest.approx(8)
    assert suffix["non_stroking_color"] == pytest.approx(
        (100 / 255, 118 / 255, 117 / 255), abs=1e-6
    )

    del doc["print_layout"]["header_brand_style"]
    original = render(PdfRenderer(*pdf_font_paths()), "title", doc)
    with pdfplumber.open(BytesIO(original)) as document:
        chars = document.pages[0].chars
        previous_brand = next(char for char in chars if char["text"] == "I")
        previous_suffix = next(char for char in chars if char["text"] == "R")
    assert previous_brand["size"] == pytest.approx(brand["size"])
    assert previous_brand["non_stroking_color"] == pytest.approx(
        (0, 126 / 255, 120 / 255), abs=1e-6
    )
    assert previous_suffix["size"] == pytest.approx(suffix["size"])
    assert previous_suffix["non_stroking_color"] == pytest.approx(
        suffix["non_stroking_color"]
    )
