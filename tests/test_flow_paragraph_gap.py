"""Explicit paragraph gaps keep automatic wrapping and blank lines intact."""

from io import BytesIO

import pdfplumber
import pytest

from app.modules.report.flow_pdf import render
from app.modules.report.flow_pdf_text import field_paragraphs, paragraph
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths
from tests.test_flow_print_layout import _document


@pytest.mark.parametrize(
    "text", ["One\nTwo", "One\n\nTwo", "\nOne\nTwo\n", "One\n\n\nTwo"]
)
def test_gap_adds_only_one_paragraph_gap_and_keeps_blank_lines(text):
    renderer = PdfRenderer(*pdf_font_paths())
    style = {"font_size_pt": 10, "line_height": 1.665, "space_after_pt": 3}
    original = paragraph(renderer, text, style)
    original_height = original.wrap(300, 1000)[1] + original.getSpaceAfter()
    flowables = field_paragraphs(renderer, text, {**style, "paragraph_gap_pt": 5})
    actual_height = sum(
        item.wrap(300, 1000)[1] + item.getSpaceAfter() for item in flowables
    )
    assert actual_height == pytest.approx(original_height + 5)


def test_missing_gap_keeps_single_original_flowable():
    renderer = PdfRenderer(*pdf_font_paths())
    assert len(field_paragraphs(renderer, "One\n\nTwo", {})) == 1
    assert len(field_paragraphs(renderer, "One", {"paragraph_gap_pt": 5})) == 1


@pytest.mark.parametrize("line_count", [1, 60])
def test_bottom_rule_follows_its_column_text_without_spanning_the_sidebar(line_count):
    renderer = PdfRenderer(*pdf_font_paths())
    document = _document(line_count=line_count)
    document["blocks"][1]["style"] = {
        "border_bottom_color": "#007E78",
        "border_bottom_width_pt": 0.85,
        "space_after_pt": 32,
    }
    with pdfplumber.open(BytesIO(render(renderer, "Test", document))) as pdf:
        rules = [
            (page, line)
            for page in pdf.pages
            for line in page.lines
            if line["linewidth"] == pytest.approx(0.85)
        ]
        assert len(rules) == 1
        page, rule = rules[0]
        last = next(
            word
            for word in page.extract_words()
            if word["text"] == f"text-{line_count - 1:03d}"
        )
        assert rule["x0"] == pytest.approx(last["x0"], abs=0.01)
        assert rule["x1"] - rule["x0"] == pytest.approx((595 - 51 - 42 - 20) * 0.75)
        assert rule["top"] > last["top"]
        assert rule["top"] < last["bottom"] + 10
        assert rule["stroking_color"] == pytest.approx((0, 126 / 255, 120 / 255))


@pytest.mark.parametrize("prefix", ["", "\n"])
def test_first_paragraph_emphasis_preserves_wrapped_text_and_later_paragraphs(prefix):
    renderer = PdfRenderer(*pdf_font_paths())
    document = _document()
    field = document["blocks"][1]
    field["text"] = prefix + "ALPHA 123 " * 70 + "\nBETA 456"
    field["style"] = {
        "font_size_pt": 10,
        "foreground": "#000000",
        "first_paragraph_style": {"foreground": "#CC0000", "bold": True},
    }
    with pdfplumber.open(BytesIO(render(renderer, "Test", document))) as pdf:
        chars = [char for page in pdf.pages for char in page.chars]
        words = [word for page in pdf.pages for word in page.extract_words()]
    assert sum(word["text"] == "ALPHA" for word in words) == 70
    assert sum(word["text"] == "123" for word in words) == 70
    assert sum(word["text"] == "BETA" for word in words) == 1
    red = [char for char in chars if char["non_stroking_color"] == (0.8, 0, 0)]
    assert len({round(char["top"], 1) for char in red}) > 1
    beta = next(word for word in words if word["text"] == "BETA")
    assert all(
        char["non_stroking_color"] == (0, 0, 0)
        for char in chars
        if beta["x0"] <= char["x0"] < beta["x1"] and abs(char["top"] - beta["top"]) < 1
    )


def test_pdf_applies_gap_between_paragraphs_but_not_wrapped_lines():
    renderer = PdfRenderer(*pdf_font_paths())
    document = _document()
    field = document["blocks"][1]
    field["text"] = "alpha " * 80 + "\nBETA"
    field["style"] = {
        "font_size_pt": 10,
        "line_height": 1.665,
        "paragraph_gap_pt": 5,
        "space_after_pt": 3,
    }
    pdf = pdfplumber.open(BytesIO(render(renderer, "Test", document)))
    words = [word for page in pdf.pages for word in page.extract_words()]
    alphas = sorted({word["top"] for word in words if word["text"] == "alpha"})
    beta = next(word for word in words if word["text"] == "BETA")
    assert len(alphas) > 1
    assert alphas[1] - alphas[0] == pytest.approx(16.65, abs=0.05)
    assert beta["top"] - alphas[-1] == pytest.approx(21.65, abs=0.05)


def test_paragraph_gaps_allow_page_breaks_without_losing_text():
    renderer = PdfRenderer(*pdf_font_paths())
    document = _document()
    field = document["blocks"][1]
    markers = [f"segment{index:03d}" for index in range(90)]
    field["text"] = "\n".join(
        f"{marker} explained in a separate paragraph." for marker in markers
    )
    field["style"] = {"font_size_pt": 10, "line_height": 1.665, "paragraph_gap_pt": 5}
    pdf = pdfplumber.open(BytesIO(render(renderer, "Test", document)))
    pages = [page.extract_text() or "" for page in pdf.pages]
    assert len(pages) > 1
    assert all(any(marker in page for marker in markers) for page in pages)
    assert all(sum(page.count(marker) for page in pages) == 1 for marker in markers)
