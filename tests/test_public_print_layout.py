"""Verify registered source layouts reach bound documents safely."""

import json
from copy import deepcopy
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader

from app.core.contracts import SCHEMAS, digest, validate
from app.core.exceptions import AppError
from app.core.template_payload import (
    FLOW_PRINT_LAYOUT,
    FLOW_VERIFICATION_METADATA,
    public_template_schema,
)
from app.modules.report import bound_document, public_print_layout
from app.modules.report.flow_print_layout import validate_chart_series_labels
from app.modules.report.numeric_display import format_numeric_value

ROOT = Path(__file__).resolve().parents[1]
LAYOUT_DIRECTORY = ROOT / "app" / "use_cases" / "print_layouts"


def _verified_d04_definition():
    definition = json.loads(
        (ROOT / "tests/fixtures/reports/D04-02-definition.json").read_text()
    )
    source_sha256 = public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES["D04-02"]
    return {
        **definition,
        FLOW_VERIFICATION_METADATA: {
            "source_sha256": source_sha256,
            "definition_sha256": digest(public_template_schema(definition)),
        },
    }


def test_vendored_profiles_match_the_registered_hashes_and_openapi_contract():
    files = {path.stem for path in LAYOUT_DIRECTORY.glob("D*.json")}
    assert len(public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES) == 30
    assert set(public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES) <= files

    for (
        template_key,
        expected_hash,
    ) in public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES.items():
        data = json.loads((LAYOUT_DIRECTORY / f"{template_key}.json").read_text())
        assert data["source_sha256"] == expected_hash
        validate(SCHEMAS["PrintLayout"], data["print_layout"])

    d06 = json.loads((LAYOUT_DIRECTORY / "D06-02.json").read_text())["print_layout"]
    assert d06["charts"]["dwell_chart"]["render_mode"] == "composition_bar"
    assert d06["charts"]["dwell_chart"]["height_pt"] == 20
    d10 = json.loads((LAYOUT_DIRECTORY / "D10-03.json").read_text())["print_layout"]
    assert d10["charts"]["risk_trend"]["y_scale"] == {"min": 0, "max": 100}


def test_all_registered_sources_load_only_their_verified_layouts():
    for (
        template_key,
        source_sha256,
    ) in public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES.items():
        definition = json.loads(
            (
                ROOT / f"tests/fixtures/reports/{template_key}-definition.json"
            ).read_text()
        )
        verified = {
            **definition,
            FLOW_VERIFICATION_METADATA: {
                "source_sha256": source_sha256,
                "definition_sha256": digest(public_template_schema(definition)),
            },
        }
        expected = json.loads((LAYOUT_DIRECTORY / f"{template_key}.json").read_text())[
            "print_layout"
        ]

        assert public_print_layout.load_profile(verified) == expected

    unregistered = {
        "template_key": "D99-99",
        "owner": {"kind": "public"},
        FLOW_VERIFICATION_METADATA: {"source_sha256": "0" * 64},
    }
    assert public_print_layout.load_profile(unregistered) is None


def test_registered_layout_requires_public_owner_and_verified_definition(monkeypatch):
    definition = _verified_d04_definition()
    expected = json.loads((LAYOUT_DIRECTORY / "D04-02.json").read_text())[
        "print_layout"
    ]

    assert public_print_layout.load_profile(definition) == expected
    assert (
        public_print_layout.load_profile({**definition, "owner": {"kind": "personal"}})
        is None
    )
    assert (
        public_print_layout.load_profile(
            {
                **definition,
                FLOW_VERIFICATION_METADATA: {
                    **definition[FLOW_VERIFICATION_METADATA],
                    "source_sha256": "0" * 64,
                },
            }
        )
        is None
    )

    with pytest.raises(AppError, match="INVALID_STATE"):
        public_print_layout.load_profile(
            {
                **definition,
                FLOW_VERIFICATION_METADATA: {
                    **definition[FLOW_VERIFICATION_METADATA],
                    "definition_sha256": "0" * 64,
                },
            }
        )


def test_binding_adds_a_registered_layout_for_member_documents(monkeypatch):
    profile = {
        "version": 1,
        "page": {"width_pt": 595.304, "height_pt": 841.89},
        "theme": {"accent": "#164C49"},
    }
    monkeypatch.setattr(
        public_print_layout,
        "load_profile",
        lambda _definition: pytest.fail("binding must use only a registered profile"),
    )
    monkeypatch.setattr(bound_document, "validate", lambda *_args, **_kwargs: None)
    document_spec = {
        "page": {
            "size": "A4",
            "orientation": "portrait",
            "margin_pt": 36,
            "header": "",
            "footer": "",
            "page_numbers": False,
        },
        "groups": [],
        "blocks": [],
        "default_style": {},
    }
    body = {
        "layout_patch": {
            "tables": [],
            "styles": [],
            "block_order": [],
            "hidden_block_ids": [],
        },
        "data": {"facts": {}},
    }

    definition = {
        "document_spec": document_spec,
        FLOW_VERIFICATION_METADATA: {
            "definition_sha256": "existing-definition-digest",
            "source_sha256": "existing-source-digest",
        },
    }
    legacy_definition = {**definition, FLOW_PRINT_LAYOUT: profile}
    assert "print_layout_sha256" not in legacy_definition[FLOW_VERIFICATION_METADATA]
    document = bound_document.bind(
        legacy_definition,
        body,
        revision_id="revision",
        template_id="template",
        editable=False,
    )

    assert document["print_layout"] == {
        **profile,
        "header_align": "left",
        "footer_align": "left",
        "page_number_format": "page",
        "show_section_rule": True,
    }
    unprofiled = bound_document.bind(
        definition,
        body,
        revision_id="older-revision",
        template_id="template",
        editable=False,
    )
    assert "print_layout" not in unprofiled


def test_chart_profile_rejects_reversed_scale_and_wrong_series_palette():
    from app.modules.report.flow_print_layout import validate_profile

    definition = json.loads(
        (ROOT / "tests/fixtures/reports/D10-03-definition.json").read_text()
    )
    profile = json.loads((LAYOUT_DIRECTORY / "D10-03.json").read_text())["print_layout"]

    reversed_scale = deepcopy(profile)
    reversed_scale["charts"]["risk_trend"]["y_scale"] = {"min": 100, "max": 0}
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_profile(reversed_scale, definition["document_spec"])

    wrong_palette = deepcopy(profile)
    wrong_palette["charts"]["risk_trend"]["palette"] = ["#007F83", "#8DA0AA"]
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_profile(wrong_palette, definition["document_spec"])


def test_category_only_legend_detail_is_supported_only_for_composition_bars():
    from app.modules.report.flow_print_layout import validate_profile

    composition = {
        "blocks": [
            {
                "id": "progress",
                "kind": "chart",
                "chart_kind": "composition",
                "y_fields": ["count"],
            }
        ]
    }
    profile = {
        "version": 1,
        "charts": {
            "progress": {
                "render_mode": "composition_bar",
                "legend_detail": "category_only",
            }
        },
    }
    validate_profile(profile, composition)

    unsupported_mode = deepcopy(profile)
    unsupported_mode["charts"]["progress"]["render_mode"] = "bar"
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_profile(unsupported_mode, composition)


def test_print_title_block_accepts_a_fixed_source_heading():
    from app.modules.report.flow_print_layout import validate_profile

    validate_profile(
        {"version": 1, "title_block_id": "native_title"},
        {
            "blocks": [
                {"id": "native_title", "kind": "fixed"},
            ]
        },
    )


def test_block_layouts_validate_targets_and_project_only_visible_ids():
    from app.modules.report.flow_print_layout import project_profile, validate_profile

    specification = {
        "blocks": [
            {"id": "fixed_title", "kind": "fixed"},
            {"id": "authored_note", "kind": "field"},
            {"id": "facts_table", "kind": "table", "columns": []},
            {"id": "chart", "kind": "chart"},
            {"id": "repeat", "kind": "repeat", "item_blocks": []},
        ]
    }
    profile = {
        "version": 1,
        "rows": [
            {
                "regions": [
                    {"width_pct": 100, "block_ids": ["fixed_title", "authored_note"]}
                ]
            }
        ],
        "block_layouts": {
            "fixed_title": {"min_height_pt": 0},
            "authored_note": {"min_height_pt": 700},
        },
    }
    validate_profile(profile, specification)

    for block_id in ("facts_table", "chart", "repeat", "missing"):
        invalid = deepcopy(profile)
        invalid["block_layouts"] = {block_id: {"min_height_pt": 24}}
        with pytest.raises(AppError, match="INVALID_CONTENT"):
            validate_profile(invalid, specification)

    invalid_height = deepcopy(profile)
    invalid_height["block_layouts"]["authored_note"]["min_height_pt"] = 700.1
    with pytest.raises(AppError, match="VALIDATION_ERROR"):
        validate_profile(invalid_height, specification)

    visible = [{"id": "authored_note", "kind": "field"}]
    for ordered in (False, True):
        projected = project_profile(profile, visible, ordered=ordered)
        assert projected["block_layouts"] == {"authored_note": {"min_height_pt": 700}}
        if ordered:
            assert "rows" not in projected
        else:
            assert projected["rows"][0]["regions"][0]["block_ids"] == ["authored_note"]

    hidden = project_profile(profile, [], ordered=False)
    assert "block_layouts" not in hidden


def test_inline_space_after_rejects_non_inline_regions():
    from app.modules.report.flow_print_layout import validate_profile

    specification = {
        "blocks": [
            {"id": "fixed", "kind": "fixed"},
            {"id": "field", "kind": "field"},
        ]
    }
    profile = {
        "version": 1,
        "rows": [
            {
                "regions": [
                    {
                        "width_pct": 100,
                        "block_ids": ["fixed", "field"],
                        "flow": "inline",
                        "inline_space_after_pt": 2,
                    }
                ]
            }
        ],
    }
    validate_profile(profile, specification)

    profile["rows"][0]["regions"][0]["flow"] = "stack"
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_profile(profile, specification)


def test_table_continuations_require_prior_matching_columns():
    from app.modules.report.flow_print_layout import validate_profile

    specification = {
        "blocks": [
            {
                "id": "weekly",
                "kind": "table",
                "columns": [{"id": "label"}, {"id": "value"}],
            },
            {
                "id": "monthly",
                "kind": "table",
                "columns": [{"id": "label"}, {"id": "value"}],
            },
        ]
    }
    profile = {
        "version": 1,
        "tables": {
            "monthly": {
                "continuation_of": "weekly",
                "suppress_title": True,
                "suppress_header": True,
            }
        },
    }
    validate_profile(profile, specification)

    changed_columns = deepcopy(specification)
    changed_columns["blocks"][1]["columns"][1]["id"] = "other"
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_profile(profile, changed_columns)

    reversed_order = {
        "blocks": [
            {
                "id": "monthly",
                "kind": "table",
                "columns": [{"id": "label"}, {"id": "value"}],
            },
            {
                "id": "weekly",
                "kind": "table",
                "columns": [{"id": "label"}, {"id": "value"}],
            },
        ]
    }
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_profile(profile, reversed_order)


def test_continuation_tables_inherit_only_from_visible_nonempty_hosts():
    from app.modules.report.flow_pdf import _continuation_table_policies

    host = {
        "id": "weekly",
        "kind": "table",
        "columns": [{"id": "label"}, {"id": "value"}],
        "row_ids": ["week-1"],
    }
    child = {
        "id": "monthly",
        "kind": "table",
        "columns": [{"id": "label"}, {"id": "value"}],
        "row_ids": ["month"],
    }
    base_profile = {
        "tables": {
            "weekly": {
                "column_widths_pct": {"label": 60, "value": 40},
                "header_style": {"min_row_height_pt": 22.7, "text_align": "center"},
            },
            "monthly": {
                "continuation_of": "weekly",
                "header_style": {"text_align": "right"},
                "suppress_title": True,
                "suppress_header": True,
            },
        }
    }
    resolved = _continuation_table_policies(base_profile, [host, child])
    assert resolved["tables"]["monthly"]["header_style"] == {
        "min_row_height_pt": 22.7,
        "text_align": "right",
    }
    assert resolved["tables"]["monthly"]["suppress_header"] is True
    assert resolved["tables"]["monthly"]["column_widths_pct"] == {
        "label": 60,
        "value": 40,
    }

    hidden_host = _continuation_table_policies(base_profile, [child])
    assert hidden_host["tables"]["monthly"]["suppress_header"] is False
    assert "column_widths_pct" not in hidden_host["tables"]["monthly"]
    assert hidden_host["tables"]["monthly"]["header_style"] == {"text_align": "right"}

    empty_host = _continuation_table_policies(
        base_profile, [{**host, "row_ids": []}, child]
    )
    assert empty_host["tables"]["monthly"]["suppress_header"] is False

    headerless_host_profile = {
        "tables": {
            "weekly": {"suppress_header": True},
            "monthly": {"continuation_of": "weekly", "suppress_header": True},
        }
    }
    headerless_host = _continuation_table_policies(
        headerless_host_profile, [host, child]
    )
    assert headerless_host["tables"]["monthly"]["suppress_header"] is False

    child_widths = {
        "tables": {
            "weekly": {"column_widths_pct": {"label": 60, "value": 40}},
            "monthly": {
                "continuation_of": "weekly",
                "column_widths_pct": {"label": 50, "value": 50},
            },
        }
    }
    own_widths = _continuation_table_policies(child_widths, [host, child])
    assert own_widths["tables"]["monthly"]["column_widths_pct"] == {
        "label": 50,
        "value": 50,
    }


def test_table_can_suppress_its_header_without_dropping_rows(monkeypatch):
    from reportlab.lib.colors import HexColor

    from app.modules.report import flow_pdf

    monkeypatch.setattr(
        flow_pdf,
        "_paragraph",
        lambda _renderer, text, _style, **_options: text,
    )
    block = {
        "kind": "table",
        "style": {},
        "columns": [{"id": "label", "title": "항목"}, {"id": "value", "title": "값"}],
        "row_ids": ["row-1"],
        "cells": [
            {
                "row_id": "row-1",
                "column_id": "label",
                "text": "월간",
                "style": {"background": "#F1F6F7", "padding_pt": 6.5},
            },
            {
                "row_id": "row-1",
                "column_id": "value",
                "text": "7",
                "style": {"background": "#F1F6F7", "padding_pt": 6.5},
            },
        ],
        "repeat_header": True,
    }

    table = flow_pdf._table(object(), block, 300, {"suppress_header": True})
    assert table._cellvalues == [["월간", "7"]]
    assert table.repeatRows == 0
    assert [command[3] for command in table._bkgrndcmds] == [
        HexColor("#F1F6F7"),
        HexColor("#F1F6F7"),
    ]
    assert all(
        (cell.leftPadding, cell.rightPadding, cell.topPadding, cell.bottomPadding)
        == (6.5, 6.5, 6.5, 6.5)
        for cell in table._cellStyles[0]
    )


def test_paragraph_rule_spacing_keeps_inside_and_outside_gaps_independent(
    chart_fonts,
):
    from app.modules.report.flow_pdf import _block_content
    from app.modules.report.renderer import PdfRenderer

    fonts = ROOT / "app/fonts"
    renderer = PdfRenderer(
        str(fonts / "NotoSansKR-Regular.ttf"), str(fonts / "NotoSansKR-Bold.ttf")
    )
    content = list(
        _block_content(
            renderer,
            {
                "id": "section_title",
                "kind": "fixed",
                "text": "기업 및 테마 분석",
                "level": "heading",
                "style": {
                    "space_after_pt": 29,
                    "border_bottom_color": "#007E78",
                    "border_bottom_width_pt": 0.85,
                    "border_bottom_space_before_pt": 6,
                },
            },
            300,
            {},
        )
    )

    assert content[-1].spaceBefore == 6
    assert content[-1].spaceAfter == 29
    assert content[0].getSpaceAfter() == 0


def test_composition_legend_inset_is_relative_to_chart_content(chart_fonts):
    from reportlab.graphics.shapes import Rect

    from app.modules.report.flow_charts import draw

    chart = draw(
        {
            "chart_kind": "composition",
            "points": [
                {"id": "storage", "x": "CloudStorage", "ys": ["1"], "size": None},
                {"id": "compute", "x": "AmazonEC2", "ys": ["2"], "size": None},
            ],
            "style": {},
            "series_labels": [],
        },
        320,
        {
            "render_mode": "composition_bar",
            "show_legend": True,
            "legend_columns": 1,
            "legend_detail": "aligned_columns",
            "legend_inset_pt": 12,
            "category_colors": {"CloudStorage": "#2365A7", "AmazonEC2": "#138778"},
            "label_style": {"font_size_pt": 8.6},
            "value_style": {"font_size_pt": 8.5, "min_row_height_pt": 18},
        },
    )
    rects = [item for item in chart.contents if isinstance(item, Rect)]

    assert rects[2].x == 12


def test_d11_service_legend_starts_at_the_chart_bar_left_edge(chart_fonts):
    from reportlab.graphics.shapes import Rect
    from reportlab.lib.colors import HexColor

    from app.modules.report.flow_charts import draw

    profile = json.loads(
        (ROOT / "app/use_cases/print_layouts/versions/3/D11-01.json").read_text()
    )["print_layout"]
    points = [
        {"id": service, "x": service, "ys": [value], "size": None}
        for service, value in (
            ("CloudStorage", "50"),
            ("AmazonEC2", "30"),
            ("ManagedDB", "20"),
        )
    ]
    chart = draw(
        {
            "chart_kind": "composition",
            "points": points,
            "style": {},
            "series_labels": [],
        },
        profile["page"]["width_pt"]
        - profile["page"]["margin_left_pt"]
        - profile["page"]["margin_right_pt"],
        profile["charts"]["service_composition"],
    )

    def chart_shapes(item):
        return [
            child
            for child in getattr(item, "contents", ())
            for child in [child, *chart_shapes(child)]
        ]

    category_colors = {
        HexColor(color)
        for color in profile["charts"]["service_composition"][
            "category_colors"
        ].values()
    }
    rectangles = [
        item
        for item in chart_shapes(chart)
        if isinstance(item, Rect) and item.fillColor in category_colors
    ]
    first_bar_segment = rectangles[0]
    first_legend_marker = rectangles[len(points)]

    assert first_legend_marker.x == 12
    assert first_legend_marker.x == pytest.approx(first_bar_segment.x, abs=0.25)


def test_d04_05_expanded_authored_content_keeps_the_first_page_body(chart_fonts):
    from app.core.template_payload import FLOW_PRINT_LAYOUT
    from app.modules.report import flow_pdf
    from app.modules.report.renderer import PdfRenderer

    definition = json.loads(
        (ROOT / "app/data/default_catalog/public/D04-05.json").read_text()
    )
    profile_data = json.loads((LAYOUT_DIRECTORY / "versions/3/D04-05.json").read_text())
    definition[FLOW_PRINT_LAYOUT] = profile_data["print_layout"]
    data = deepcopy(definition["sample_data"])
    long_text = "편집된 검토 근거와 확인 범위를 원문 사실에 연결하여 기록합니다. " * 180
    for field_id in ("risk_summary", "scope_narrative", "rule_explanation"):
        data["authored"][field_id] = long_text
    for field_id in ("risk_notes_interpretation", "risk_notes_check"):
        for row_id in data["authored"][field_id]["order"]:
            key = "interpretation" if field_id.endswith("interpretation") else "check"
            data["authored"][field_id]["rows"][row_id][key] = long_text
    data.setdefault("authored_evidence", {})
    body = {
        "layout_patch": {
            "tables": [],
            "styles": [],
            "block_order": [],
            "hidden_block_ids": [],
        },
        "data": data,
    }
    document = bound_document.bind(
        definition,
        body,
        revision_id="00000000-0000-4000-8000-000000000001",
        template_id="00000000-0000-4000-8000-000000000002",
        editable=False,
    )
    fonts = ROOT / "app/fonts"
    renderer = PdfRenderer(
        str(fonts / "NotoSansKR-Regular.ttf"), str(fonts / "NotoSansKR-Bold.ttf")
    )
    output = flow_pdf.render(renderer, "보유 종목 위험 요인", document)
    pages = PdfReader(BytesIO(output)).pages
    first_page = pages[0].extract_text() or ""

    assert len(pages) > 1
    assert "보유 종목 위험 요인" in first_page


def test_fact_prefix_flows_before_cell_text_in_both_table_layouts(monkeypatch):
    from app.modules.report import flow_pdf

    monkeypatch.setattr(
        flow_pdf,
        "_paragraph",
        lambda _renderer, text, _style, **_options: text,
    )
    block = {
        "kind": "table",
        "style": {},
        "columns": [
            {"id": "label", "title": "항목"},
            {"id": "value", "title": "값"},
        ],
        "row_ids": ["row-1"],
        "cells": [
            {"row_id": "row-1", "column_id": "label", "text": "월간", "style": {}},
            {
                "row_id": "row-1",
                "column_id": "value",
                "text": "절감",
                "style": {"bold": True},
                "fact_prefix": {"text": "2건 · ", "evidence_ids": ["e1"]},
            },
        ],
        "repeat_header": True,
    }

    ordinary = flow_pdf._table(object(), block, 300, {"suppress_header": True})
    transposed = flow_pdf._table(
        object(), block, 300, {"transpose_header_column": "label"}
    )[0]

    assert ordinary._cellvalues == [["월간", "2건 · 절감"]]
    assert transposed._cellvalues[1][1] == "2건 · 절감"
    assert transposed._cellvalues[1][1] == ordinary._cellvalues[0][1]


@pytest.fixture
def chart_fonts():
    from app.modules.report.renderer import PdfRenderer

    fonts = ROOT / "app/fonts"
    PdfRenderer(
        str(fonts / "NotoSansKR-Regular.ttf"), str(fonts / "NotoSansKR-Bold.ttf")
    )


def test_chart_profile_controls_legend_and_y_label_position(chart_fonts):
    from reportlab.graphics.shapes import String

    from app.modules.report.flow_charts import draw

    chart = draw(
        {
            "chart_kind": "bar",
            "points": [{"id": "p1", "x": "week-1", "ys": ["2"], "size": None}],
            "series_labels": ["sessions"],
            "x_label": "주간 기간",
            "y_label": "세션(건)",
        },
        320,
        {"height_pt": 156, "show_legend": False, "y_label_position": "top-left"},
    )
    labels = [item.text for item in chart.contents if isinstance(item, String)]
    assert "세션(건)" in labels
    assert "sessions" not in labels


def test_zero_value_chart_uses_an_auto_scale_range(chart_fonts):
    from app.modules.report.flow_charts import draw

    block = {
        "chart_kind": "bar",
        "points": [{"id": "p1", "x": "week-1", "ys": ["0"], "size": None}],
        "series_labels": ["sessions"],
        "x_label": "주간 기간",
        "y_label": "세션(건)",
    }
    assert draw(block, 320) is not None
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        draw(block, 320, {"y_scale": {"min": 0, "max": 0}})


def test_chart_labels_match_series_and_only_resolve_declared_fields():
    from app.modules.report.bound_document import _chart_series_labels, _format

    definition = json.loads(
        (ROOT / "tests/fixtures/reports/D06-02-definition.json").read_text()
    )
    chart = next(
        block
        for block in definition["document_spec"]["blocks"]
        if block["id"] == "daily_peer"
    )
    chart["series_labels"] = [
        "구역 도달률",
        {"origin": "facts", "field_id": "zone_name"},
    ]
    validate_chart_series_labels(definition)

    data = {
        "facts": {
            "zone_name": {
                "value": "로봇관",
                "unit": "none",
                "status": "available",
            }
        }
    }
    assert _chart_series_labels(chart, data) == ["구역 도달률", "로봇관"]
    assert (
        _format(
            {"value": "6.053848695078", "unit": "percent", "status": "available"},
            2,
        )
        == "6.1%"
    )

    chart["series_labels"] = ["단일 계열"]
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_chart_series_labels(definition)
    chart["series_labels"] = [
        "구역 도달률",
        {"origin": "facts", "field_id": "unknown_fact"},
    ]
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_chart_series_labels(definition)


def test_field_display_unit_replaces_default_suffix_without_changing_facts():
    from app.modules.report.bound_document import _format

    person_fact = {
        "value": 1234,
        "unit": "person",
        "status": "available",
        "evidence_ids": ["source-evidence"],
    }
    original = dict(person_fact)
    percent_fact = {"value": "6.05", "unit": "percent", "status": "available"}
    missing_fact = {"value": None, "unit": "person", "status": "not_observed"}

    assert _format(person_fact, display_unit_label=" 명") == "1234 명"
    assert _format(percent_fact, 2) == "6.1%"
    assert _format(percent_fact, 2, display_unit_label=" %") == "6.1 %"
    assert _format(missing_fact, display_unit_label=" 명") == "미관측"
    assert person_fact == original


def test_numeric_display_uses_one_decimal_half_up_without_mutating_facts():
    from app.modules.report.bound_document import _format

    cases = {
        "1.25": "1.3",
        "-1.25": "-1.3",
        "0.05": "0.1",
        "-0.04": "0",
        "2.00": "2",
        "1.04": "1",
    }
    facts = {
        value: {"value": Decimal(value), "unit": "none", "status": "available"}
        for value in cases
    }
    original = deepcopy(facts)

    assert {value: _format(fact) for value, fact in facts.items()} == cases
    assert _format({"value": "2.5", "unit": "count", "status": "available"}, 0) == "3"
    assert (
        _format(
            {"value": "1234.56", "unit": "count", "status": "available"},
            2,
            thousands_separator=True,
        )
        == "1,234.6"
    )
    assert (
        _format(
            {"value": "1.25", "unit": "person", "status": "available"},
            display_unit_label=" 명",
        )
        == "1.3 명"
    )
    assert (
        _format(
            {"value": Decimal("1.25"), "unit": "minute", "status": "available"},
            display_unit_label="분",
        )
        == "1.3분"
    )
    assert _format("측정값 1.25") == "측정값 1.25"
    assert (
        format_numeric_value(
            "123456789012345678901234567890.55", thousands_separator=True
        )
        == "123,456,789,012,345,678,901,234,567,890.6"
    )
    assert facts == original


def test_declared_decimal_strings_format_in_fields_and_rows_but_text_stays_literal(
    monkeypatch,
):
    from app.modules.report import bound_document
    from app.modules.report.calculations import DECIMAL_PATTERN

    decimal_schema = {
        "type": "object",
        "properties": {
            "value": {
                "anyOf": [
                    {"type": "string", "pattern": DECIMAL_PATTERN.pattern},
                    {"type": "null"},
                ]
            }
        },
    }
    text_schema = {
        "type": "object",
        "properties": {"value": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
    }
    definition = {
        "fields": [
            {
                "field_id": "scalar_decimal",
                "origin": "facts",
                "value_type": "decimal",
            },
            {
                "field_id": "scalar_text",
                "origin": "facts",
                "value_type": "text",
            },
        ],
        "facts_schema": {
            "properties": {
                "scalar_decimal": decimal_schema,
                "scalar_text": text_schema,
                "metrics": {
                    "type": "object",
                    "properties": {
                        "rows": {
                            "type": "object",
                            "properties": {
                                "row-1": {
                                    "type": "object",
                                    "properties": {
                                        "amount": decimal_schema,
                                        "label": text_schema,
                                    },
                                },
                            },
                            "patternProperties": {
                                "^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$": {
                                    "type": "object",
                                    "properties": {
                                        "amount": decimal_schema,
                                        "label": text_schema,
                                    },
                                }
                            },
                            "additionalProperties": False,
                        }
                    },
                },
            }
        },
        "authored_schema": {"properties": {}},
        "document_spec": {
            "page": {},
            "groups": [{"id": "main"}],
            "default_style": {},
            "blocks": [
                {
                    "id": "scalar_decimal",
                    "kind": "field",
                    "visibility_group": "main",
                    "required_display": True,
                    "binding": {"origin": "facts", "field_id": "scalar_decimal"},
                    "style": {},
                },
                {
                    "id": "scalar_text",
                    "kind": "field",
                    "visibility_group": "main",
                    "required_display": True,
                    "binding": {"origin": "facts", "field_id": "scalar_text"},
                    "style": {},
                },
                {
                    "id": "metrics",
                    "kind": "table",
                    "visibility_group": "main",
                    "required_display": True,
                    "title": "Metrics",
                    "style": {},
                    "row_source": {"origin": "facts", "field_id": "metrics"},
                    "columns": [
                        {
                            "id": "amount",
                            "title": "Amount",
                            "role": "fact",
                            "binding": {"kind": "row", "field_id": "amount"},
                            "style": {},
                        },
                        {
                            "id": "label",
                            "title": "Label",
                            "role": "fact",
                            "binding": {"kind": "row", "field_id": "label"},
                            "style": {},
                        },
                    ],
                },
            ],
        },
    }

    def fact(value, unit="none"):
        return {
            "value": value,
            "unit": unit,
            "status": "available",
            "evidence_ids": ["e1"],
        }

    body = {
        "layout_patch": {
            "tables": [],
            "styles": [],
            "block_order": [],
            "hidden_block_ids": [],
        },
        "data": {
            "facts": {
                "scalar_decimal": fact("1.25", "score"),
                "scalar_text": fact("1.25"),
                "metrics": {
                    "order": ["row-1", "pattern-1"],
                    "rows": {
                        "row-1": {
                            "amount": fact("-1.25", "score"),
                            "label": fact("1.25"),
                        },
                        "pattern-1": {
                            "amount": fact("2.05", "score"),
                            "label": fact("17.25"),
                        },
                    },
                },
            },
            "authored": {},
            "authored_evidence": {},
        },
    }
    original_facts = deepcopy(body["data"]["facts"])
    monkeypatch.setattr(bound_document, "validate", lambda *_args, **_kwargs: None)

    document = bound_document.bind(
        definition,
        body,
        revision_id="revision-1",
        template_id="template-1",
        editable=False,
    )

    assert document["blocks"][0]["text"] == "1.3"
    assert document["blocks"][1]["text"] == "1.25"
    assert [cell["text"] for cell in document["blocks"][2]["cells"]] == [
        "-1.3",
        "1.25",
        "2.1",
        "17.25",
    ]
    assert body["data"]["facts"] == original_facts


def test_canonical_d06_pattern_rows_format_ratio_values_but_keep_text_literal(
    monkeypatch,
):
    from app.modules.report import bound_document

    source = json.loads(
        (ROOT / "tests/fixtures/reports/D06-01-definition.json").read_text()
    )
    source_block = next(
        block
        for block in source["document_spec"]["blocks"]
        if block["id"] == "lift_rows"
    )
    definition = {
        "fields": [],
        "facts_schema": {
            "properties": {
                "lift_rows": source["facts_schema"]["properties"]["lift_rows"]
            }
        },
        "authored_schema": {"properties": {}},
        "document_spec": {
            "page": source["document_spec"]["page"],
            "groups": [{"id": source_block["visibility_group"]}],
            "default_style": {},
            "blocks": [source_block],
        },
    }

    def fact(value, unit="none"):
        return {
            "value": value,
            "unit": unit,
            "status": "available",
            "evidence_ids": ["e1"],
        }

    body = {
        "layout_patch": {
            "tables": [],
            "styles": [],
            "block_order": [],
            "hidden_block_ids": [],
        },
        "data": {
            "facts": {
                "lift_rows": {
                    "order": ["pair-1"],
                    "rows": {
                        "pair-1": {
                            "label": fact("1.25"),
                            "joint": fact("3", "count"),
                            "lift": fact("1.25", "ratio"),
                        }
                    },
                }
            },
            "authored": {},
            "authored_evidence": {},
        },
    }
    monkeypatch.setattr(bound_document, "validate", lambda *_args, **_kwargs: None)

    result = bound_document.bind(
        definition,
        body,
        revision_id="revision-1",
        template_id="template-1",
        editable=False,
    )

    assert [cell["text"] for cell in result["blocks"][0]["cells"]] == [
        "1.25",
        "3",
        "1.3",
    ]


def test_bound_table_cells_cap_historical_display_precision(monkeypatch):
    from app.modules.report import bound_document

    monkeypatch.setattr(bound_document, "validate", lambda *_args, **_kwargs: None)
    definition = {
        "facts_schema": {"properties": {"metrics": {"type": "object"}}},
        "authored_schema": {"properties": {}},
        "document_spec": {
            "page": {},
            "groups": [{"id": "main"}],
            "default_style": {},
            "blocks": [
                {
                    "id": "metrics",
                    "kind": "table",
                    "visibility_group": "main",
                    "required_display": True,
                    "title": "Metrics",
                    "style": {},
                    "row_source": {"origin": "facts", "field_id": "metrics"},
                    "columns": [
                        {
                            "id": "value",
                            "title": "Value",
                            "role": "fact",
                            "binding": {"kind": "row", "field_id": "value"},
                            "style": {},
                            "display_decimals": 2,
                        }
                    ],
                }
            ],
        },
    }
    body = {
        "layout_patch": {
            "tables": [],
            "styles": [],
            "block_order": [],
            "hidden_block_ids": [],
        },
        "data": {
            "facts": {
                "metrics": {
                    "order": ["row-1"],
                    "rows": {
                        "row-1": {
                            "value": {
                                "value": Decimal("1.25"),
                                "unit": "none",
                                "status": "available",
                                "evidence_ids": ["source-1"],
                            }
                        }
                    },
                }
            },
            "authored": {},
            "authored_evidence": {},
        },
    }

    document = bound_document.bind(
        definition,
        body,
        revision_id="revision-1",
        template_id="template-1",
        editable=False,
    )

    assert document["blocks"][0]["cells"][0]["text"] == "1.3"


def test_row_cell_bindings_use_declared_facts_and_authored_field_targets():
    from app.modules.report.bound_document import _cell, _format
    from app.modules.report.flow_print_layout import (
        fact_column_ids,
        validate_row_cell_bindings,
    )

    definition = _verified_d04_definition()
    table = next(
        block
        for block in definition["document_spec"]["blocks"]
        if block["id"] == "b_documents"
    )
    fact = {
        "value": "1234567",
        "unit": "none",
        "status": "available",
        "evidence_ids": ["source-evidence"],
    }
    authored_value = "확인 완료"
    data = {
        "facts": {"document_count": fact},
        "authored": {"weekly_summary": authored_value},
    }
    rows = {"source-row": {"legacy_value": "unused"}}
    fact_column = {
        "id": "total",
        "role": "fact",
        "binding": {"kind": "row", "field_id": "legacy_value"},
        "row_bindings": {
            "source-row": {
                "kind": "field",
                "ref": {"origin": "facts", "field_id": "document_count"},
            }
        },
    }
    authored_column = {
        "id": "approval",
        "role": "authored",
        "binding": {"kind": "fixed", "text": ""},
        "row_bindings": {
            "source-row": {
                "kind": "field",
                "ref": {"origin": "authored", "field_id": "weekly_summary"},
            }
        },
    }

    value, role, target, evidence = _cell(
        table, data, rows, "source-row", fact_column, None, True, True
    )
    assert value == fact
    assert role == "fact"
    assert target is None
    assert evidence == ["source-evidence"]
    assert _format(value, thousands_separator=True) == "1,234,567"

    value, role, target, evidence = _cell(
        table, data, rows, "source-row", authored_column, None, True, True
    )
    assert value == authored_value
    assert role == "authored"
    assert target == {"kind": "field", "field_id": "weekly_summary"}
    assert evidence == []

    table["columns"][0]["row_bindings"] = {
        "source-row": fact_column["row_bindings"]["source-row"]
    }
    validate(SCHEMAS["TemplateDefinition"], public_template_schema(definition))
    validate_row_cell_bindings(definition)
    mixed_column = {
        "id": "mixed",
        "role": "authored",
        "binding": {"kind": "fixed", "text": ""},
        "row_bindings": {"source-row": fact_column["row_bindings"]["source-row"]},
    }
    assert "mixed" in fact_column_ids({**table, "columns": [mixed_column]})
    table["columns"][0]["row_bindings"]["source-row"]["ref"]["field_id"] = (
        "unknown_fact"
    )
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_row_cell_bindings(definition)


def test_fact_table_rejects_custom_cells_on_added_rows_but_allows_authored_columns():
    from app.modules.report.bound_document import _table_layout

    definition = _verified_d04_definition()
    table = next(
        block
        for block in definition["document_spec"]["blocks"]
        if block["id"] == "b_documents"
    )
    base_rows = {"order": ["source-row"], "rows": {"source-row": {}}}
    original_column_ids = [column["id"] for column in table["columns"]]
    forbidden = {
        "row_order": ["source-row", "new-row"],
        "column_order": original_column_ids,
        "added_row_ids": ["new-row"],
        "added_columns": [],
        "custom_cells": [
            {
                "row_id": "new-row",
                "column_id": "company",
                "authored_field_id": "user_note",
            }
        ],
    }
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        _table_layout(table, base_rows, forbidden)

    allowed = {
        **forbidden,
        "column_order": [*original_column_ids, "memo"],
        "added_columns": [{"id": "memo", "title": "메모"}],
        "custom_cells": [
            {
                "row_id": "new-row",
                "column_id": "memo",
                "authored_field_id": "user_note",
            }
        ],
    }
    columns, row_ids, custom = _table_layout(table, base_rows, allowed)
    assert row_ids == ["source-row", "new-row"]
    assert columns[-1]["role"] == "authored"
    assert custom[("new-row", "memo")] == "user_note"

    mixed_column = {
        "id": "mixed",
        "title": "혼합 셀",
        "binding": {"kind": "fixed", "text": ""},
        "role": "authored",
        "style": {},
        "row_bindings": {
            "source-row": {
                "kind": "field",
                "ref": {"origin": "facts", "field_id": "document_count"},
            }
        },
    }
    mixed_table = {**table, "columns": [*table["columns"], mixed_column]}
    mixed_patch = {
        **forbidden,
        "column_order": [*original_column_ids, "mixed"],
        "custom_cells": [
            {
                "row_id": "new-row",
                "column_id": "mixed",
                "authored_field_id": "user_note",
            }
        ],
    }
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        _table_layout(mixed_table, base_rows, mixed_patch)


def _dynamic_table_fixture():
    from app.modules.report.flow_table_columns import expand_dynamic_columns

    def fact(value, unit="none", status="available"):
        return {
            "value": value if status == "available" else None,
            "unit": unit,
            "status": status,
            "verification": "raw_computed",
            "evidence_ids": ["source-1"] if status == "available" else [],
        }

    table = {
        "id": "matrix",
        "kind": "table",
        "row_source": {"origin": "facts", "field_id": "transition_matrix"},
        "columns": [
            {
                "id": "transition",
                "title": "전환",
                "role": "fact",
                "binding": {"kind": "row", "field_id": "transition"},
                "style": {},
            }
        ],
        "dynamic_columns": {
            "source": {"origin": "facts", "field_id": "matrix_columns"},
            "title_field": "label",
            "style": {"text_align": "center"},
            "highlight": {
                "field_id": "highlight",
                "equals": 1,
                "style": {"background": "#F5EDE4"},
            },
            "display_decimals": 2,
            "fixed_decimals": 2,
            "display_unit_label": "",
            "show_positive_sign": True,
            "thousands_separator": True,
        },
    }
    facts = {
        "matrix_columns": {
            "order": ["test_a", "test_b"],
            "rows": {
                "test_a": {"label": fact("CPU"), "highlight": fact(1)},
                "test_b": {"label": fact("저장장치"), "highlight": fact(0)},
            },
        },
        "transition_matrix": {
            "order": ["transition_1"],
            "rows": {
                "transition_1": {
                    "transition": fact("v1→v2"),
                    "test_a": fact("-12.345", "percent"),
                    "test_b": fact(None, "percent", "not_observed"),
                }
            },
        },
    }
    expanded = expand_dynamic_columns(table, {"facts": facts})
    return table, facts, expanded


def test_dynamic_table_columns_expand_in_metadata_order_and_use_pattern_schema():
    from app.modules.report.bound_document import _column_is_numeric
    from app.modules.report.flow_table_columns import expand_dynamic_columns

    table, facts, expanded = _dynamic_table_fixture()
    assert expand_dynamic_columns({"columns": []}, {"facts": {}}) == {"columns": []}
    assert [column["id"] for column in expanded["columns"]] == [
        "transition",
        "test_a",
        "test_b",
    ]
    first, second = expanded["columns"][1:]
    assert first["title"] == "CPU"
    assert first["role"] == "fact"
    assert first["binding"] == {"kind": "row", "field_id": "test_a"}
    assert first["style"] == {"text_align": "center", "background": "#F5EDE4"}
    assert second["title"] == "저장장치"
    assert second["style"] == {"text_align": "center"}
    assert second["display_decimals"] == second["fixed_decimals"] == 2
    assert second["display_unit_label"] == ""
    assert second["show_positive_sign"] is True
    assert second["thousands_separator"] is True

    definition = {
        "facts_schema": {
            "properties": {
                "transition_matrix": {
                    "properties": {
                        "rows": {
                            "patternProperties": {
                                "^transition_": {
                                    "properties": {"transition": {"type": "string"}},
                                    "patternProperties": {
                                        "^test_[a-z]+$": {
                                            "type": "object",
                                            "properties": {
                                                "value": {
                                                    "type": ["string", "null"],
                                                    "pattern": r"^-?\d+(\.\d+)?$",
                                                }
                                            },
                                        }
                                    },
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    assert _column_is_numeric(definition, expanded, first, "transition_1", {})
    assert (
        facts["transition_matrix"]["rows"]["transition_1"]["test_b"]["status"]
        == "not_observed"
    )
    assert table["columns"] == expanded["columns"][:1]


def test_dynamic_fact_columns_are_preserved_and_cannot_receive_authored_cells():
    from app.modules.report.bound_document import _table_layout
    from app.modules.report.flow_body import (
        _fact_source_tables,
        _require_fact_source_preserved,
    )

    table, facts, expanded = _dynamic_table_fixture()
    definition = {"document_spec": {"blocks": [table]}}
    data = {"facts": facts}
    assert (
        _fact_source_tables(definition, data)["matrix"][0]["columns"]
        == expanded["columns"]
    )

    patch = {
        "tables": [
            {
                "table_id": "matrix",
                "row_order": ["transition_1"],
                "column_order": ["transition", "test_a", "test_b"],
            }
        ]
    }
    _require_fact_source_preserved(patch, data, definition)
    missing_fact_column = {
        "tables": [{**patch["tables"][0], "column_order": ["transition", "test_a"]}]
    }
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        _require_fact_source_preserved(missing_fact_column, data, definition)

    rows = {"order": ["transition_1"], "rows": facts["transition_matrix"]["rows"]}
    layout = {
        "row_order": ["transition_1", "new_row"],
        "column_order": ["transition", "test_a", "test_b", "note"],
        "added_row_ids": ["new_row"],
        "added_columns": [{"id": "note", "title": "메모"}],
        "custom_cells": [
            {
                "row_id": "new_row",
                "column_id": "test_a",
                "authored_field_id": "authored_note",
            }
        ],
    }
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        _table_layout(expanded, rows, layout)

    allowed_authored_cell = {
        **layout,
        "custom_cells": [
            {
                "row_id": "new_row",
                "column_id": "note",
                "authored_field_id": "authored_note",
            }
        ],
    }
    _, _, custom = _table_layout(expanded, rows, allowed_authored_cell)
    assert custom[("new_row", "note")] == "authored_note"


def test_dynamic_table_compute_to_bind_keeps_new_tests_and_all_transitions(monkeypatch):
    from app.modules.report import bound_document
    from app.modules.report.public_calculations.bindings import (
        ReportValues,
        _rows,
    )
    from app.modules.report.public_calculations.performance_facts import (
        _transition_matrices,
    )

    monkeypatch.setattr(bound_document, "validate", lambda *_args, **_kwargs: None)
    table, _, _ = _dynamic_table_fixture()
    table.update(visibility_group="main", required_display=True, style={})
    table["dynamic_columns"].pop("display_unit_label")
    transitions = [
        {
            "before": "v1.0",
            "after": "v2.0",
            "tests": [
                {"test": "Known CPU", "change": -12.345, "degraded": 2, "hosts": 10},
                {
                    "test": "Newly observed workload",
                    "change": 2.5,
                    "degraded": 0,
                    "hosts": 10,
                },
            ],
        },
        {
            "before": "v2.0",
            "after": "v3.0",
            "tests": [
                {"test": "Known CPU", "change": -5.5, "degraded": 1, "hosts": 10}
            ],
        },
    ]
    layout_facts = _transition_matrices(transitions)
    values = ReportValues({"layout_facts": layout_facts}, {}, {})
    mapping = json.loads(
        (
            ROOT / "app/modules/report/public_calculations/D08-02.bindings.json"
        ).read_text(encoding="utf-8")
    )
    facts = {
        field_id: _rows(mapping["fields"][field_id], values, "source-1")
        for field_id in ("matrix_columns", "transition_matrix")
    }
    assert facts["matrix_columns"]["order"] == [
        column["id"] for column in layout_facts["matrix_columns"]
    ]

    numeric_fact = {
        "type": "object",
        "properties": {
            "value": {
                "type": ["string", "null"],
                "pattern": r"^-?\d+(\.\d+)?$",
            }
        },
    }
    definition = {
        "facts_schema": {
            "properties": {
                "transition_matrix": {
                    "properties": {
                        "rows": {
                            "patternProperties": {
                                "^r_": {
                                    "properties": {"transition": {"type": "object"}},
                                    "patternProperties": {
                                        "^test_[a-f0-9]{64}$": numeric_fact
                                    },
                                }
                            }
                        }
                    }
                }
            }
        },
        "document_spec": {
            "page": {},
            "groups": [{"id": "main"}],
            "blocks": [table],
            "default_style": {},
        },
    }
    body = {
        "layout_patch": {
            "tables": [],
            "styles": [],
            "block_order": [],
            "hidden_block_ids": [],
        },
        "data": {"facts": facts, "authored": {}, "authored_evidence": {}},
    }
    document = bound_document.bind(
        definition,
        body,
        revision_id="revision-1",
        template_id="template-1",
        editable=False,
    )
    rendered = document["blocks"][0]
    new_test_id = layout_facts["matrix_columns"][1]["id"]
    assert [column["id"] for column in rendered["columns"]] == [
        "transition",
        *facts["matrix_columns"]["order"],
    ]
    assert len(rendered["row_ids"]) == 2
    cells = {(cell["row_id"], cell["column_id"]): cell for cell in rendered["cells"]}
    second_transition_id = facts["transition_matrix"]["order"][1]
    assert cells[(second_transition_id, new_test_id)]["text"] == "미관측"
    assert all(
        cell["role"] == "fact" and not cell["editable"]
        for cell in rendered["cells"]
        if cell["column_id"] != "transition"
    )


@pytest.mark.parametrize(
    "failure",
    ["missing-metadata", "empty-title", "id-collision", "too-many-columns"],
)
def test_dynamic_table_columns_reject_missing_or_ambiguous_metadata(failure):
    from app.modules.report.flow_table_columns import expand_dynamic_columns

    table, facts, _ = _dynamic_table_fixture()
    table = deepcopy(table)
    facts = deepcopy(facts)
    if failure == "missing-metadata":
        facts.pop("matrix_columns")
    elif failure == "empty-title":
        facts["matrix_columns"]["rows"]["test_a"]["label"]["value"] = ""
    elif failure == "id-collision":
        table["columns"].append(
            {
                "id": "test_a",
                "role": "fact",
                "binding": {"kind": "row", "field_id": "test_a"},
                "style": {},
            }
        )
    else:
        facts["matrix_columns"] = {
            "order": [f"test_{index}" for index in range(32)],
            "rows": {},
        }
        for column_id in facts["matrix_columns"]["order"]:
            facts["matrix_columns"]["rows"][column_id] = {
                "label": {
                    "value": column_id,
                    "unit": "none",
                    "status": "available",
                    "verification": "raw_computed",
                    "evidence_ids": ["source-1"],
                },
                "highlight": {
                    "value": 0,
                    "unit": "count",
                    "status": "available",
                    "verification": "raw_computed",
                    "evidence_ids": ["source-1"],
                },
            }
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        expand_dynamic_columns(table, {"facts": facts})


def test_level_background_requires_observed_integer_and_declared_fact_column():
    from app.modules.report.flow_print_layout import (
        validate_profile,
        validate_row_cell_bindings,
    )

    rule = {"field_id": "level", "column_id": "result", "colors": {"2": "#FFF6DB"}}
    policy = {"level_backgrounds": rule}
    row = {"level": {"status": "available", "value": 2}}
    assert bound_document._level_background(policy, row, "result") == {
        "background": "#FFF6DB"
    }
    assert not bound_document._level_background(policy, row, "note")
    for value in ("2", True, None, 3, {"status": "not_observed", "value": 2}):
        assert not bound_document._level_background(policy, {"level": value}, "result")
    table = {
        "kind": "table",
        "id": "bands",
        "row_source": {"origin": "facts", "field_id": "scores"},
        "columns": [
            {"id": "result", "role": "fact", "binding": {"kind": "row"}},
            {"id": "note", "role": "authored", "binding": {"kind": "authored_overlay"}},
        ],
    }
    spec = {"blocks": [table]}
    profile = {"version": 1, "tables": {"bands": policy}}
    validate_profile(profile, spec)
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_row_cell_bindings({"document_spec": spec, FLOW_PRINT_LAYOUT: profile})
    rule["column_id"] = "note"
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_profile(profile, spec)


def test_verified_profile_loads_internal_reference_and_rejects_bad_binding(
    tmp_path, monkeypatch
):
    template_key = "D09-01"
    definition = json.loads(
        (ROOT / f"tests/fixtures/reports/{template_key}-definition.json").read_text()
    )
    profile_data = json.loads((LAYOUT_DIRECTORY / f"{template_key}.json").read_text())
    reference = {
        "field_id": "suspected_rate",
        "label": "전체 의심률",
        "style": {"foreground": "#123456"},
    }
    profile_data["print_layout"]["charts"]["chart_demand_bubbles"][
        "y_reference_binding"
    ] = reference
    path = tmp_path / f"{template_key}.json"
    path.write_text(json.dumps(profile_data), encoding="utf-8")
    monkeypatch.setattr(public_print_layout, "_LAYOUT_DIRECTORY", tmp_path)
    definition[FLOW_VERIFICATION_METADATA] = {
        "source_sha256": profile_data["source_sha256"],
        "definition_sha256": digest(public_template_schema(definition)),
    }
    loaded = public_print_layout.load_profile(definition)
    assert loaded["charts"]["chart_demand_bubbles"]["y_reference_binding"] == reference
    with pytest.raises(AppError):
        validate(SCHEMAS["PrintLayout"], loaded)
    reference["unexpected"] = "rejected"
    path.write_text(json.dumps(profile_data), encoding="utf-8")
    with pytest.raises(AppError, match="INVALID_STATE"):
        public_print_layout.load_profile(definition)
    del reference["unexpected"]
    reference["field_id"] = "unregistered_fact"
    path.write_text(json.dumps(profile_data), encoding="utf-8")
    with pytest.raises(AppError, match="INVALID_STATE"):
        public_print_layout.load_profile(definition)
