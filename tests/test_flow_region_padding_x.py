"""Region horizontal padding stays independent from vertical spacing and page splits."""

from io import BytesIO

import pdfplumber
import pytest
from reportlab.platypus import SimpleDocTemplate

from app.modules.report.flow_pdf import _region_row
from app.modules.report.flow_pdf_regions import ParallelRegions
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def _render_region(*, padding, padding_x=None, text="Anchor"):
    renderer = PdfRenderer(*pdf_font_paths())
    block = {
        "id": "body",
        "kind": "fixed",
        "title": "",
        "text": text,
        "level": "paragraph",
        "style": {"font_size_pt": 9, "line_height": 1.2},
    }
    region = {
        "width_pct": 100,
        "padding_pt": padding,
        "block_ids": ["body"],
    }
    if padding_x is not None:
        region["padding_x_pt"] = padding_x
    flowables = list(
        _region_row(
            renderer,
            {"body": block},
            220,
            {"theme": {"default_font_size_pt": 9}},
            {"regions": [region]},
        )
    )
    region_row = flowables[0]
    output = BytesIO()
    SimpleDocTemplate(
        output,
        pagesize=(260, 150),
        leftMargin=20,
        rightMargin=20,
        topMargin=16,
        bottomMargin=16,
    ).build(list(flowables))
    with pdfplumber.open(BytesIO(output.getvalue())) as pdf:
        pages = [
            (page.extract_words(), page.extract_text() or "") for page in pdf.pages
        ]
        return region_row, pages


def test_region_padding_x_defaults_to_padding_pt_and_can_override_horizontally():
    legacy, legacy_pages = _render_region(padding=12)
    split, split_pages = _render_region(padding=20, padding_x=8)

    legacy_region = legacy.regions[0]
    split_region = split.regions[0]
    assert isinstance(legacy, ParallelRegions)
    assert legacy_region.padding_x is None
    assert legacy_region.content_width == pytest.approx(196)
    assert split_region.padding == pytest.approx(20)
    assert split_region.padding_x == pytest.approx(8)
    assert split_region.content_width == pytest.approx(204)

    legacy_anchor = next(
        word for word in legacy_pages[0][0] if word["text"] == "Anchor"
    )
    split_anchor = next(word for word in split_pages[0][0] if word["text"] == "Anchor")
    assert split_anchor["x0"] - legacy_anchor["x0"] == pytest.approx(-4, abs=0.1)
    assert split_anchor["top"] - legacy_anchor["top"] == pytest.approx(8, abs=0.1)


def test_region_with_asymmetric_padding_preserves_text_across_pdf_page_splits():
    expected_words = [f"token{index:03}" for index in range(100)]
    text = " ".join(expected_words)
    _, pages = _render_region(padding=15, padding_x=25, text=text)

    assert len(pages) > 1
    extracted = "".join("".join(page_text.split()) for _, page_text in pages)
    assert extracted == "".join(expected_words)
    for page_words, _ in pages:
        assert page_words
        assert min(word["x0"] for word in page_words) == pytest.approx(51, abs=0.1)
