"""Inline labels retain their own styles without changing authored values."""

from copy import deepcopy
from io import BytesIO

import pdfplumber
import pytest

from app.modules.report.flow_pdf import render
from app.modules.report.flow_pdf_text import field_paragraphs
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths
from tests.test_flow_pdf_pages import document
from tests.test_flow_print_layout import _field


def make_document(text, label_style=None):
    block = _field("hypothesis", "실행 가설", text)
    block.update(label_placement="inline", required_display=True)
    block["style"] = {
        "font_size_pt": 10.1,
        "line_height": 1.5,
        "space_after_pt": 3,
        "foreground": "#172D3D",
    }
    layout = (
        {"label_styles": {"hypothesis": label_style}} if label_style is not None else {}
    )
    return document([block], **layout)


@pytest.mark.parametrize(
    "label_style,expected_font", [(None, "Regular"), ({"bold": True}, "Bold")]
)
def test_inline_label_has_explicit_style_and_value_is_unchanged(
    label_style, expected_font
):
    doc = make_document("내용 <확인> & 검증", label_style)
    before = deepcopy(doc)
    pdf = render(PdfRenderer(*pdf_font_paths()), "문서", doc)
    with pdfplumber.open(BytesIO(pdf)) as result:
        page = result.pages[0]
        chars = page.chars
        assert expected_font in next(c["fontname"] for c in chars if c["text"] == "실")
        assert "Regular" in next(c["fontname"] for c in chars if c["text"] == "내")
        assert "내용 <확인> & 검증" in page.extract_text()
        label = next(c for c in chars if c["text"] == "실")
        value = next(c for c in chars if c["text"] == "내")
        assert label["top"] == pytest.approx(value["top"], abs=0.1)
    assert doc == before


@pytest.mark.parametrize("value", ["one\ntwo", "one\n\ntwo", "\none\ntwo\n"])
def test_inline_label_preserves_paragraph_gap_and_blank_lines(value):
    renderer = PdfRenderer(*pdf_font_paths())
    style = {
        "font_size_pt": 10,
        "line_height": 1.5,
        "paragraph_gap_pt": 5,
        "space_after_pt": 3,
    }
    plain = field_paragraphs(renderer, f"Label {value}", style)
    styled = field_paragraphs(
        renderer, value, style, label="Label", label_style={"bold": True}
    )

    def height(items):
        return sum(item.wrap(400, 1000)[1] + item.getSpaceAfter() for item in items)

    assert height(styled) == pytest.approx(height(plain))


def test_long_inline_value_wraps_and_continues_across_pages():
    text = "\n".join(f"segment{index:03d} " + "long words " * 25 for index in range(45))
    doc = make_document(text, {"bold": True})
    doc["blocks"][0]["style"]["paragraph_gap_pt"] = 5
    with pdfplumber.open(
        BytesIO(render(PdfRenderer(*pdf_font_paths()), "문서", doc))
    ) as pdf:
        pages = [page.extract_text() or "" for page in pdf.pages]
    assert len(pages) > 1
    assert sum(page.count("실행 가설") for page in pages) == 1
    assert all(
        sum(page.count(f"segment{index:03d}") for page in pages) == 1
        for index in range(45)
    )


def test_grouped_inline_fields_apply_only_the_configured_label_style():
    first = _field("first", "첫째", "가나다")
    second = _field("second", "둘째", "라마바")
    for block in (first, second):
        block.update(label_placement="inline", required_display=True)
        block["style"] = {"font_size_pt": 10}
    second["inline_separator"] = " / "
    doc = document(
        [first, second],
        label_styles={"second": {"bold": True}},
        rows=[{"regions": [{"width_pct": 100, "block_ids": ["first", "second"]}]}],
    )
    with pdfplumber.open(
        BytesIO(render(PdfRenderer(*pdf_font_paths()), "문서", doc))
    ) as pdf:
        page = pdf.pages[0]
        assert "첫째 가나다 / 둘째 라마바" in page.extract_text()
        chars = page.chars
        assert "Regular" in next(c["fontname"] for c in chars if c["text"] == "첫")
        assert "Bold" in next(c["fontname"] for c in chars if c["text"] == "둘")
        assert "Regular" in next(c["fontname"] for c in chars if c["text"] == "라")
