"""Check card boundaries, labels and long-text pagination in the PDF helper."""

from io import BytesIO
from math import isclose

import pytest
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.platypus import LongTable, SimpleDocTemplate, Spacer, TableStyle

from app.core.exceptions import AppError
from app.modules.report.flow_pdf import _region_row, render
from app.modules.report.flow_pdf_regions import ParallelRegions, Region
from app.modules.report.flow_pdf_repeat import render_repeat
from app.modules.report.flow_pdf_text import paragraph
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def _story(renderer, blocks, width, _profile):
    for block in blocks:
        yield paragraph(
            renderer,
            block["title"],
            {**block["style"], "bold": True},
            heading=True,
            keep_with_next=True,
        )
        yield paragraph(renderer, block["text"], block["style"])


def _block(repeat_items):
    return {
        "id": "cards",
        "kind": "repeat",
        "children": [],
        "repeat_items": repeat_items,
    }


def _profile(**style):
    return {"repeat_styles": {"cards": style}}


def _card(index, text=None):
    return {
        "id": f"record-{index}",
        "blocks": [
            {
                "title": f"기업 {index}",
                "text": text or f"판단 내용 {index}",
                "style": {"font_size_pt": 10, "line_height": 1.3},
            }
        ],
    }


def _bound_card(index, text):
    return {
        "id": f"record-{index}",
        "blocks": [
            {
                "id": f"record-{index}-label",
                "kind": "field",
                "title": "",
                "text": f"기업 {index}",
                "style": {"font_size_pt": 10, "bold": True},
                "level": "heading",
                "required_display": True,
            },
            {
                "id": f"record-{index}-body",
                "kind": "field",
                "title": "",
                "text": text,
                "style": {"font_size_pt": 10, "line_height": 1.3},
                "level": "paragraph",
                "required_display": True,
            },
        ],
    }


def test_zero_one_and_many_cards_keep_expected_flow_and_source_style():
    renderer = PdfRenderer(*pdf_font_paths())
    style = _profile(
        background="#F7F9FC",
        padding_pt=12,
        min_height_pt=44,
        border_color="#CBD2D9",
        border_width_pt=0.5,
        gap_pt=9,
        separator_color="#AAB4C0",
        separator_width_pt=0.75,
    )
    assert list(render_repeat(renderer, _block([]), 480, style, _story)) == []

    one = list(render_repeat(renderer, _block([_card(1)]), 480, style, _story))
    assert len(one) == 1
    assert one[0].regions[0].width == 480
    assert one[0].regions[0].content_width == 456
    assert one[0].regions[0].minimum_height == 44

    many = list(
        render_repeat(
            renderer, _block([_card(1), _card(2), _card(3)]), 480, style, _story
        )
    )
    assert len(many) == 9
    assert [item.regions[0].width for item in many if hasattr(item, "regions")] == [
        480
    ] * 3


def test_styled_repeat_cards_paginate_long_text_without_losing_labels():
    renderer = PdfRenderer(*pdf_font_paths())
    cards = [
        _bound_card(
            index,
            (f"긴 설명 {index} " + "검토 의견과 확인한 사실을 이어 씁니다. " * 85),
        )
        for index in range(1, 7)
    ]
    block = {
        "id": "cards",
        "kind": "repeat",
        "title": "",
        "text": "",
        "style": {"font_size_pt": 10},
        "required_display": True,
        "children": [],
        "repeat_items": cards,
    }
    document = {
        "page": {
            "size": "A4",
            "orientation": "portrait",
            "margin_pt": 42,
            "header": "",
            "footer": "",
            "page_numbers": False,
        },
        "blocks": [block],
        "print_layout": {
            "version": 1,
            "show_section_rule": False,
            **_profile(
                background="#F7F9FC",
                padding_pt=12,
                border_color="#CBD2D9",
                border_width_pt=0.5,
                gap_pt=6,
                separator_color="#AAB4C0",
            ),
        },
    }
    data = render(renderer, "반복 카드 검증", document)
    pdf = PdfReader(BytesIO(data))
    text = "\n".join(page.extract_text() or "" for page in pdf.pages)

    assert len(pdf.pages) >= 3
    assert all(f"기업 {index}" in text for index in range(1, 7))
    assert all(f"긴 설명 {index}" in text for index in range(1, 7))
    assert isclose(pdf.pages[0].mediabox.width, A4[0], abs_tol=0.001)


def test_repeat_heading_stays_with_following_table_header_across_page_boundary():
    renderer = PdfRenderer(*pdf_font_paths())
    page_margin = 42
    frame_padding = 6
    width = A4[0] - 2 * page_margin

    def row_story(_renderer, _blocks, row_width, _profile, row):
        block_id = row["regions"][0]["block_ids"][0]
        if block_id == "heading":
            content = (
                paragraph(
                    _renderer,
                    "반복 항목 제목",
                    {"font_size_pt": 10, "space_after_pt": 0},
                    heading=True,
                    keep_with_next=True,
                ),
            )
        else:
            content = (
                LongTable(
                    [["리소스 ID", "프로젝트"], ["RES-1", "PRJ-1"]],
                    colWidths=[row_width / 2, row_width / 2],
                    repeatRows=1,
                    style=TableStyle(
                        [
                            ("FONTNAME", (0, 0), (-1, -1), "NotoSansKR"),
                            ("FONTSIZE", (0, 0), (-1, -1), 8),
                            ("TOPPADDING", (0, 0), (-1, -1), 3),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                        ]
                    ),
                ),
            )
        yield ParallelRegions((Region(row_width, content),), 0)

    repeat_block = {
        "id": "cards",
        "kind": "repeat",
        "children": [],
        "repeat_items": [
            {"id": "item-1", "blocks": [{"id": "heading"}, {"id": "table"}]}
        ],
    }
    profile = _profile(
        padding_pt=0,
        rows=[
            {"regions": [{"block_ids": ["heading"], "width_pct": 100}]},
            {
                "regions": [{"block_ids": ["table"], "width_pct": 100}],
                "space_before_pt": 4,
            },
        ],
    )
    story = list(
        render_repeat(
            renderer,
            repeat_block,
            width,
            profile,
            _story,
            row_story_fn=row_story,
        )
    )
    output = BytesIO()
    frame_height = A4[1] - 2 * (page_margin + frame_padding)
    document = SimpleDocTemplate(
        output,
        pagesize=A4,
        leftMargin=page_margin,
        rightMargin=page_margin,
        topMargin=page_margin,
        bottomMargin=page_margin,
    )
    document.build([Spacer(1, frame_height - 19), *story])

    pages = [
        page.extract_text() or ""
        for page in PdfReader(BytesIO(output.getvalue())).pages
    ]
    heading_page = next(i for i, text in enumerate(pages) if "반복 항목 제목" in text)
    header_page = next(i for i, text in enumerate(pages) if "리소스 ID" in text)

    assert heading_page == header_page
    assert heading_page == 1


def test_legacy_repeat_keeps_unstyled_story_and_spacing():
    renderer = PdfRenderer(*pdf_font_paths())
    legacy = {
        "id": "cards",
        "kind": "repeat",
        "children": [
            {"title": "기존 내용", "text": "반복할 본문", "style": {"font_size_pt": 10}}
        ],
    }
    result = list(render_repeat(renderer, legacy, 480, {}, _story))
    assert [item.text for item in result if hasattr(item, "text")] == [
        "기존 내용",
        "반복할 본문",
    ]

    legacy_items = {
        **legacy,
        "repeat_items": [_card(1), _card(2)],
    }
    result = list(render_repeat(renderer, legacy_items, 480, {}, _story))
    assert len(result) == 5
    assert result[2].__class__.__name__ == "Spacer"
    assert [item.text for item in result if hasattr(item, "text")] == [
        "기업 1",
        "판단 내용 1",
        "기업 2",
        "판단 내용 2",
    ]


def test_styled_repeat_rejects_padding_that_leaves_no_readable_content_width():
    renderer = PdfRenderer(*pdf_font_paths())
    with pytest.raises(AppError) as raised:
        list(
            render_repeat(
                renderer,
                _block([_card(1)]),
                480,
                _profile(padding_pt=225),
                _story,
            )
        )
    assert raised.value.info["code"] == "INVALID_CONTENT"


def test_제목과_캡션은_첫_차트와_함께_배치하고_긴_본문은_분할한다():
    renderer = PdfRenderer(*pdf_font_paths())
    body_tokens = [f"bodytoken{index:03}" for index in range(120)]
    blocks = {
        "section": {
            "id": "section",
            "kind": "field",
            "title": "",
            "text": "SECTION-HEADING",
            "style": {"font_size_pt": 10, "line_height": 1.2, "space_after_pt": 0},
            "level": "heading",
            "required_display": True,
        },
        "caption": {
            "id": "caption",
            "kind": "field",
            "title": "",
            "text": "CHART-CAPTION-FIRST\n\nCHART-CAPTION-DETAIL",
            "style": {
                "font_size_pt": 9,
                "line_height": 1.2,
                "paragraph_gap_pt": 2,
                "space_after_pt": 0,
            },
            "level": "caption",
            "required_display": True,
        },
        "chart": {
            "id": "chart",
            "kind": "chart",
            "title": "CHART-TITLE",
            "text": "",
            "style": {},
            "points": [
                {
                    "id": "point-1",
                    "x": "January",
                    "ys": ["4"],
                    "size": None,
                    "series": None,
                }
            ],
            "series_labels": ["observed"],
            "chart_kind": "line",
            "x_label": "Month",
            "y_label": "Count",
            "empty_policy": "hide",
        },
        "body": {
            "id": "body",
            "kind": "fixed",
            "title": "",
            "text": " ".join(body_tokens),
            "style": {"font_size_pt": 8, "line_height": 1.2, "space_after_pt": 0},
            "level": "paragraph",
        },
    }
    profile = {
        "theme": {"default_font_size_pt": 9},
        "charts": {"chart": {"height_pt": 80, "show_legend": False}},
    }
    (region,) = _region_row(
        renderer,
        blocks,
        288,
        profile,
        {"regions": [{"width_pct": 100, "block_ids": list(blocks)}]},
    )

    output = BytesIO()
    SimpleDocTemplate(
        output,
        pagesize=(320, 260),
        leftMargin=16,
        rightMargin=16,
        topMargin=16,
        bottomMargin=16,
    ).build(
        [
            paragraph(renderer, "PRECEDING-CONTENT", {"font_size_pt": 9}),
            Spacer(1, 120),
            region,
        ]
    )
    pages = [
        page.extract_text() or ""
        for page in PdfReader(BytesIO(output.getvalue())).pages
    ]

    assert len(pages) >= 3
    assert "PRECEDING-CONTENT" in pages[0]
    assert all(
        label not in pages[0]
        for label in (
            "SECTION-HEADING",
            "CHART-CAPTION-FIRST",
            "CHART-CAPTION-DETAIL",
            "CHART-TITLE",
        )
    )
    assert all(
        label in pages[1]
        for label in (
            "SECTION-HEADING",
            "CHART-CAPTION-FIRST",
            "CHART-CAPTION-DETAIL",
            "CHART-TITLE",
        )
    )
    assert all(sum(token in page for page in pages) == 1 for token in body_tokens)
