"""Verify original-based layout in the generated PDF, including page continuations."""

import json
from io import BytesIO
from pathlib import Path

import pdfplumber
import pytest

from app.core.exceptions import AppError
from app.core.template_payload import FLOW_VERIFICATION_METADATA
from app.modules.report.flow_pdf import render
from app.modules.report.flow_print_layout import validate_row_cell_bindings
from app.modules.report.renderer import PdfRenderer
from app.modules.report.server_print_layout import load_profile
from tests.fixtures.pdf_fonts import pdf_font_paths


@pytest.mark.parametrize("invalid_label", [None, "storage", "undeclared_label"])
def test_inline_stacked_labels_require_declared_text_facts(invalid_label):
    definition = json.loads(
        (Path(__file__).parent / "fixtures/reports/D11-03-definition.json").read_text()
    )
    chart = next(
        block
        for block in definition["document_spec"]["blocks"]
        if block["id"] == "chart_scenario_parts"
    )
    if invalid_label is None:
        validate_row_cell_bindings(definition)
    else:
        if invalid_label == "storage":
            rows = definition["facts_schema"]["properties"]["scenario_parts"][
                "properties"
            ]["rows"]["patternProperties"]
            row = next(iter(rows.values()))
            row["properties"]["storage"]["properties"]["value"] = {"type": "integer"}
        chart["secondary_point_label_field"] = invalid_label
        with pytest.raises(AppError):
            validate_row_cell_bindings(definition)


def _field(key, label, text):
    return {
        "id": key,
        "kind": "field",
        "required_display": False,
        "level": "paragraph",
        "title": label,
        "text": text,
        "style": {},
    }


def _table(size):
    rows = [f"row-{index:03d}" for index in range(size)]
    return {
        "id": "records",
        "kind": "table",
        "title": "Current records",
        "style": {},
        "columns": [{"id": "item", "title": "Record ID"}],
        "row_ids": rows,
        "cells": [
            {"row_id": key, "column_id": "item", "text": key, "style": {}}
            for key in rows
        ],
        "repeat_header": True,
        "empty_policy": "empty_message",
    }


def _document(line_count=1, row_count=3):
    return {
        "page": {
            "size": "A4",
            "orientation": "portrait",
            "margin_pt": 42,
            "header": "",
            "footer": "",
            "page_numbers": True,
        },
        "blocks": [
            _field("lead", "This week", "new-count-13"),
            _field(
                "summary",
                "Summary",
                "\n".join(f"text-{i:03d}" for i in range(line_count)),
            ),
            _table(row_count),
            _field("ending", "Decisions", "after-the-expanded-table"),
        ],
        "print_layout": {
            "version": 1,
            "page": {"width_pt": 595, "height_pt": 842, "margin_left_pt": 51},
            "theme": {"accent": "#007E78", "title_size_pt": 26},
            "header_text": "Original brand",
            "kicker": "WEEKLY",
            "rows": [
                {
                    "gap_pt": 20,
                    "regions": [
                        {
                            "width_pct": 25,
                            "block_ids": ["lead"],
                            "background": "#EDF5F2",
                            "padding_pt": 9,
                        },
                        {
                            "width_pct": 75,
                            "block_ids": ["summary", "records", "ending"],
                        },
                    ],
                }
            ],
            "tables": {
                "records": {"header_background": "#D6E6E1", "row_rule": "horizontal"}
            },
        },
    }


def _render(document):
    renderer = PdfRenderer(*pdf_font_paths())
    return pdfplumber.open(BytesIO(render(renderer, "Weekly investment", document)))


def test_repeated_regions_keep_each_parent_charts_and_notes_together():
    document = _document()
    items = []
    for parent in ("alpha", "beta"):
        heading = _field(f"{parent}-heading", "", f"{parent}-investigation")
        heading["source_block_id"] = "heading"
        charts = []
        for side in ("left", "right"):
            charts.append(
                {
                    "id": f"{parent}-{side}",
                    "source_block_id": side,
                    "kind": "chart",
                    "chart_kind": "bar",
                    "style": {},
                    "title": "",
                    "points": [{"id": parent, "x": f"{parent}-{side}", "ys": ["3"]}],
                    "series_labels": ["count"],
                    "x_label": "",
                    "y_label": "",
                    "empty_policy": "empty_message",
                }
            )
        note = _field(f"{parent}-note", "", f"{parent}-evidence")
        note["source_block_id"] = "note"
        items.append({"id": parent, "blocks": [heading, *charts, note]})
    document["blocks"] = [
        {
            "id": "investigations",
            "kind": "repeat",
            "style": {},
            "title": "",
            "repeat_items": items,
        }
    ]
    document["print_layout"] = {
        "version": 1,
        "charts": {
            f"{parent}-{side}": {"height_pt": 70, "show_legend": False}
            for parent in ("alpha", "beta")
            for side in ("left", "right")
        },
        "repeat_styles": {
            "investigations": {
                "gap_pt": 12,
                "rows": [
                    {"regions": [{"width_pct": 100, "block_ids": ["heading"]}]},
                    {
                        "gap_pt": 16,
                        "regions": [
                            {"width_pct": 50, "block_ids": ["left"]},
                            {"width_pct": 50, "block_ids": ["right"]},
                        ],
                    },
                    {"regions": [{"width_pct": 100, "block_ids": ["note"]}]},
                ],
            }
        },
    }
    with _render(document) as pdf:
        assert len(pdf.pages) == 1
        words = {word["text"]: word for word in pdf.pages[0].extract_words()}
    for parent in ("alpha", "beta"):
        left, right = words[f"{parent}-left"], words[f"{parent}-right"]
        assert right["x0"] - left["x0"] > 100
        assert abs(left["top"] - right["top"]) < 1
        assert words[f"{parent}-investigation"]["top"] < left["top"]
        assert words[f"{parent}-evidence"]["top"] > left["top"]
    assert words["alpha-evidence"]["top"] < words["beta-investigation"]["top"]


def test_template_regions_keep_columns_and_colors_in_actual_pdf():
    with _render(_document()) as pdf:
        assert len(pdf.pages) == 1
        page = pdf.pages[0]
        words = {word["text"]: word for word in page.extract_words()}
        left, right = words["new-count-13"], words["text-000"]
        assert 56 <= left["x0"] <= 75
        assert right["x0"] - left["x0"] > 100
        assert abs(left["top"] - right["top"]) < 20
        assert "Original brand" in page.extract_text()
        assert "WEEKLY" in words
        fills = {
            tuple(round(channel * 255) for channel in rect["non_stroking_color"])
            for rect in page.rects
            if isinstance(rect["non_stroking_color"], tuple)
        }
        assert {(237, 245, 242), (214, 230, 225)} <= fills


def test_metrics_in_one_region_keep_their_source_order_vertically():
    document = _document()
    metrics = [
        _field("primary", "Primary", "11"),
        _field("secondary", "Secondary", "22"),
    ]
    for metric in metrics:
        metric["level"] = "metric"
        metric["style"] = {"font_size_pt": 10}
    document["blocks"] = metrics
    document["print_layout"]["rows"] = [
        {
            "regions": [
                {
                    "width_pct": 100,
                    "block_ids": ["primary", "secondary"],
                    "background": "#EDF5F2",
                }
            ]
        }
    ]

    with _render(document) as pdf:
        page = pdf.pages[0]
        words = {word["text"]: word for word in page.extract_words()}

    assert words["Secondary"]["top"] > words["Primary"]["top"]
    assert "/" not in page.extract_text()


def test_header_alignment_and_mandatory_left_footer_in_the_actual_pdf():
    document = _document()
    document["print_layout"].update(
        header_align="right",
        footer_text="Source footer",
        footer_align="right",
    )

    with _render(document) as pdf:
        words = {word["text"]: word for word in pdf.pages[0].extract_words()}

    assert words["Original"]["x0"] > 400
    assert words["Source"]["x0"] < 70


def test_header_and_footer_style_alignment_overrides_profile_alignment():
    document = _document()
    document["print_layout"].update(
        header_align="right",
        header_style={"text_align": "left"},
        footer_text="Source footer",
        footer_align="right",
        footer_style={"text_align": "left"},
    )

    with _render(document) as pdf:
        words = {word["text"]: word for word in pdf.pages[0].extract_words()}

    assert words["Original"]["x0"] < 100
    assert words["Source"]["x0"] < 100


def test_print_profile_can_suppress_only_the_engine_section_rule():
    document = _document()
    document["page"]["header"] = ""
    document["page"]["footer"] = ""
    document["page"]["page_numbers"] = False
    document["blocks"] = document["blocks"][:2]
    document["print_layout"].update(
        header_text="",
        header_style={"border_style": "none"},
        footer_style={"border_style": "none"},
        show_section_rule=False,
    )

    with _render(document) as pdf:
        wide_lines = [line for line in pdf.pages[0].lines if line["width"] > 500]

    # The common footer rule is mandatory, but the engine section rule remains hidden.
    assert len(wide_lines) == 1
    assert wide_lines[0]["top"] > 700


def test_source_title_uses_the_bound_title_block_style():
    document = _document()
    title = {
        "id": "source-title",
        "kind": "fixed",
        "text": "Source title",
        "title": "",
        "level": "heading",
        "style": {"font_size_pt": 30, "foreground": "#163B5C", "bold": True},
    }
    document["blocks"].insert(0, title)
    document["print_layout"]["title_block_id"] = title["id"]
    document["print_layout"]["theme"]["title_size_pt"] = 18

    with _render(document) as pdf:
        page = pdf.pages[0]
        title_chars = [
            char for char in page.chars if char["text"] == "S" and char["size"] > 25
        ]

    assert len(title_chars) == 1
    assert title_chars[0]["size"] == 30


def test_two_columns_paginate_long_text_and_repeat_table_header_without_loss():
    with _render(_document(line_count=105, row_count=120)) as pdf:
        pages = [page.extract_text() for page in pdf.pages]
        assert len(pages) >= 3
        combined = "\n".join(pages)
        assert all(combined.count(f"text-{index:03d}") == 1 for index in range(105))
        assert all(combined.count(f"row-{index:03d}") == 1 for index in range(120))
        assert all("Record ID" in page for page in pages if "row-" in page)
        assert "after-the-expanded-table" in pages[-1]
        assert combined.count("new-count-13") == 1


def test_chart_style_draws_a_padded_source_frame_in_the_actual_pdf():
    document = _document()
    document["blocks"] = [
        {
            "id": "source-chart",
            "kind": "chart",
            "title": "",
            "chart_kind": "bar",
            "x_label": "day",
            "y_label": "sessions",
            "series_labels": ["sessions"],
            "points": [
                {"id": "day-1", "x": "01", "ys": ["4"], "series": None},
                {"id": "day-2", "x": "02", "ys": ["8"], "series": None},
            ],
            "style": {
                "border_color": "#006E70",
                "border_width_pt": 1,
                "padding_pt": 6,
            },
            "empty_policy": "empty_message",
        }
    ]
    document["print_layout"]["charts"] = {"source-chart": {"height_pt": 110}}

    with _render(document) as pdf:
        framed = [
            rect
            for rect in pdf.pages[0].rects
            if rect.get("stroke")
            and rect.get("linewidth") == 1
            and rect["width"] > 400
            and rect["height"] > 100
        ]

    assert len(framed) == 1


def _d04_document(row_count=1, *, include_custom_column=False):
    document = _document()
    table = _table(row_count)
    table["id"] = "b_documents"
    table["title"] = "주간 신규 문서"
    table["columns"] = [
        {"id": key, "title": label, "role": "fact", "width_pct": width}
        for key, label, width in (
            ("published", "Date", 12),
            ("company", "Company", 15),
            ("doc_id", "Document ID", 12),
            ("theme", "Theme", 42),
            ("judgment", "Judgment", 29),
        )
    ]
    if include_custom_column:
        table["columns"].append({"id": "memo", "title": "Memo", "role": "authored"})
    rows = [f"source-{number:03d}" for number in range(row_count)]
    table["row_ids"] = rows
    table["cells"] = []
    for number, row in enumerate(rows):
        values = {
            "published": f"2025-02-{number % 28 + 1:02d}",
            "company": f"Example Company {number:03d}",
            "doc_id": f"DOC_INTERNAL_{number:03d}",
            "theme": f"Investment theme {number:03d}",
            "judgment": f"Judgment {number:03d}",
        }
        if include_custom_column:
            values["memo"] = f"Retained memo {number:03d}"
        table["cells"].extend(
            {
                "row_id": row,
                "column_id": key,
                "text": value,
                "role": "authored" if key == "memo" else "fact",
                "style": {"font_size_pt": 8, "padding_pt": 4.8},
            }
            for key, value in values.items()
        )
    table["style"] = {"font_size_pt": 8, "space_after_pt": 3}
    agenda = _field(
        "b_meeting_agenda",
        "다음 투자회의 핵심 안건",
        "다음 회의에서 검토할 장기 안건 " * 180,
    )
    document["blocks"] = [table, agenda]
    profile_path = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "use_cases"
        / "print_layouts"
        / "D04-02.json"
    )
    document["print_layout"] = json.loads(profile_path.read_text())["print_layout"]
    return document


def _d04_print_profile():
    profile_path = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "use_cases"
        / "print_layouts"
        / "D04-02.json"
    )
    source_hash = json.loads(profile_path.read_text())["source_sha256"]
    return load_profile(
        {
            "template_key": "D04-02",
            "owner": {"kind": "public"},
            FLOW_VERIFICATION_METADATA: {"source_sha256": source_hash},
            "document_spec": {
                "blocks": [
                    {
                        "id": "b_documents",
                        "kind": "table",
                        "columns": [
                            {"id": column_id}
                            for column_id in (
                                "published",
                                "company",
                                "doc_id",
                                "theme",
                                "judgment",
                            )
                        ],
                    }
                ]
            },
        }
    )


def test_reference_table_hides_internal_document_id_but_keeps_date_and_company():
    document = _d04_document()

    renderer = PdfRenderer(*pdf_font_paths())
    pdf_data = render(
        renderer, "Weekly investment", document, print_profile=_d04_print_profile()
    )
    with pdfplumber.open(BytesIO(pdf_data)) as pdf:
        text = "\n".join(page.extract_text() for page in pdf.pages)
        lines = pdf.pages[0].extract_text_lines()

    assert "2025-02-01" in text
    assert "Example Company 000" in text
    assert "DOC_INTERNAL_000" not in text
    assert "Document ID" not in text
    table_line = next(line for line in lines if "Example Company 000" in line["text"])
    agenda_line = next(
        line for line in lines if "다음 투자회의 핵심 안건" in line["text"]
    )
    assert table_line["bottom"] <= agenda_line["top"]


def test_D04_숨긴_메타데이터_외_작성_열은_PDF에_남는다():
    document = _d04_document(include_custom_column=True)
    pdf_data = render(
        PdfRenderer(*pdf_font_paths()),
        "Weekly investment",
        document,
        print_profile=_d04_print_profile(),
    )

    with pdfplumber.open(BytesIO(pdf_data)) as pdf:
        text = "\n".join(page.extract_text() for page in pdf.pages)

    assert "DOC_INTERNAL_000" not in text
    assert "Retained memo 000" in text


def test_D04_긴_가변_표와_안건_문단은_PDF에서_겹치지_않는다():
    document = _d04_document(row_count=50)
    renderer = PdfRenderer(*pdf_font_paths())
    pdf_data = render(
        renderer, "Weekly investment", document, print_profile=_d04_print_profile()
    )

    with pdfplumber.open(BytesIO(pdf_data)) as pdf:
        lines_by_page = [page.extract_text_lines() for page in pdf.pages]
        all_text = "\n".join(page.extract_text() for page in pdf.pages)

    assert "DOC_INTERNAL_000" not in all_text
    assert "Example Company 049" in all_text
    agenda_pages = [
        (page_number, line)
        for page_number, lines in enumerate(lines_by_page)
        for line in lines
        if "다음 투자회의 핵심 안건" in line["text"]
    ]
    assert agenda_pages
    agenda_page, agenda_line = agenda_pages[0]
    table_lines = [
        (page_number, line)
        for page_number, lines in enumerate(lines_by_page)
        for line in lines
        if any(
            marker in line["text"]
            for marker in ("Example Company", "Investment theme", "Judgment")
        )
    ]
    last_table_page = max(page_number for page_number, _ in table_lines)
    assert agenda_page >= last_table_page
    if agenda_page == last_table_page:
        agenda_page_table_lines = [
            line for page_number, line in table_lines if page_number == agenda_page
        ]
        assert (
            max(line["bottom"] for line in agenda_page_table_lines)
            <= agenda_line["top"]
        )


def test_heading_stays_with_following_body_across_layout_rows():
    document = _document()
    heading = _field("heading", "", "SECTION-HEADING")
    heading["level"] = "heading"
    document["blocks"] = [
        _field("filler", "", "\n".join(f"filler-{i:03d}" for i in range(48))),
        heading,
        _field("body", "", "SECTION-BODY"),
    ]
    document["print_layout"]["rows"] = [
        {"regions": [{"width_pct": 100, "block_ids": [key]}]}
        for key in ("filler", "heading", "body")
    ]
    with _render(document) as pdf:
        pages = [page.extract_text() for page in pdf.pages]
    heading_page = next(i for i, text in enumerate(pages) if "SECTION-HEADING" in text)
    assert heading_page == 1
    assert "SECTION-BODY" in pages[heading_page]


def test_long_heading_can_split_after_reportlab_releases_keep_with_next():
    document = _document()
    heading = _field("heading", "", "\n".join(f"title-{n:03d}" for n in range(100)))
    heading["level"] = "heading"
    document["blocks"] = [heading, _field("body", "", "FOLLOWING-TEXT")]
    document["print_layout"]["rows"] = [
        {"regions": [{"width_pct": 100, "block_ids": [key]}]}
        for key in ("heading", "body")
    ]
    with _render(document) as pdf:
        pages = [page.extract_text() for page in pdf.pages]
    assert len(pages) > 1
    assert "title-000" in pages[0]
    assert "title-099" in pages[-1] and "FOLLOWING-TEXT" in pages[-1]
    assert all(sum(f"title-{n:03d}" in page for page in pages) == 1 for n in range(100))
