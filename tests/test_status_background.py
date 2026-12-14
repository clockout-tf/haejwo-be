"""Server-only status highlights use locked facts and preserve user styles."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from app.core.exceptions import AppError
from app.core.template_payload import FLOW_PRINT_LAYOUT
from app.modules.report.bound_document import bind
from app.modules.report.flow_print_layout import (
    validate_profile,
    validate_row_cell_bindings,
)

FIXTURE = Path(__file__).parent / "fixtures/reports/D08-01-definition.json"
RULE = {"field_id": "judgment", "equals": "보완 필요", "color": "#FCEDEB"}


def definition():
    data = json.loads(FIXTURE.read_text())
    table = next(
        block
        for block in data["document_spec"]["blocks"]
        if block["id"] == "quality_checks"
    )
    data["document_spec"]["blocks"] = [table]
    data[FLOW_PRINT_LAYOUT] = {
        "version": 1,
        "tables": {"quality_checks": {"status_background": deepcopy(RULE)}},
    }
    return data


def fact(value, status="available"):
    return {
        "value": value,
        "unit": "none",
        "status": status,
        "verification": "raw_computed",
        "evidence_ids": ["evidence-1"],
    }


def body(rows, styles=None):
    return {
        "layout_patch": {
            "tables": [],
            "styles": styles or [],
            "block_order": [],
            "hidden_block_ids": [],
        },
        "data": {
            "facts": {"quality_checks": {"order": list(rows), "rows": rows}},
            "authored": {},
            "authored_evidence": {},
        },
    }


def quality_row(judgment):
    return {"check": fact("검증"), "result": fact("결과"), "judgment": judgment}


def test_status_rule_highlights_only_observed_matching_rows_and_strips_internal_policy():
    rows = {
        "warning": quality_row(fact("보완 필요")),
        "okay": quality_row(fact("양호")),
        "missing": quality_row(fact(None, "not_observed")),
    }
    result = bind(
        definition(),
        body(rows),
        revision_id="00000000-0000-4000-8000-000000000001",
        template_id="00000000-0000-4000-8000-000000000002",
        editable=True,
    )
    cells = result["blocks"][0]["cells"]
    assert all(
        cell["style"].get("background") == "#FCEDEB"
        for cell in cells
        if cell["row_id"] == "warning"
    )
    assert all(
        "background" not in cell["style"]
        for cell in cells
        if cell["row_id"] != "warning"
    )
    assert "status_background" not in result["print_layout"]["tables"]["quality_checks"]


def test_user_row_and_cell_background_overrides_status_color():
    rows = {"warning": quality_row(fact("보완 필요"))}
    styles = [
        {
            "target": {
                "kind": "row",
                "table_id": "quality_checks",
                "row_id": "warning",
            },
            "style": {"background": "#123456"},
        },
        {
            "target": {
                "kind": "cell",
                "table_id": "quality_checks",
                "row_id": "warning",
                "column_id": "result",
            },
            "style": {"background": "#ABCDEF"},
        },
    ]
    result = bind(
        definition(),
        body(rows, styles),
        revision_id="00000000-0000-4000-8000-000000000001",
        template_id="00000000-0000-4000-8000-000000000002",
        editable=True,
    )
    colors = {
        cell["column_id"]: cell["style"]["background"]
        for cell in result["blocks"][0]["cells"]
    }
    assert colors == {"check": "#123456", "result": "#ABCDEF", "judgment": "#123456"}


def test_empty_table_has_no_highlight_and_status_changes_move_the_highlight():
    empty = bind(
        definition(),
        body({}),
        revision_id="00000000-0000-4000-8000-000000000001",
        template_id="00000000-0000-4000-8000-000000000002",
        editable=True,
    )
    assert empty["blocks"][0]["cells"] == []
    rows = {
        "first": quality_row(fact("양호")),
        "second": quality_row(fact("보완 필요")),
    }
    result = bind(
        definition(),
        body(rows),
        revision_id="00000000-0000-4000-8000-000000000001",
        template_id="00000000-0000-4000-8000-000000000002",
        editable=True,
    )
    assert {
        cell["row_id"]
        for cell in result["blocks"][0]["cells"]
        if cell["style"].get("background") == "#FCEDEB"
    } == {"second"}


def test_status_rule_requires_declared_fact_column_and_valid_schema():
    data = definition()
    validate_profile(data[FLOW_PRINT_LAYOUT], data["document_spec"])
    validate_row_cell_bindings(data)
    data[FLOW_PRINT_LAYOUT]["tables"]["quality_checks"]["status_background"][
        "field_id"
    ] = "unknown"
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_row_cell_bindings(data)
    data = definition()
    data["document_spec"]["blocks"][0]["row_source"]["origin"] = "authored"
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        validate_row_cell_bindings(data)
    data = definition()
    data[FLOW_PRINT_LAYOUT]["tables"]["quality_checks"]["status_background"][
        "equals"
    ] = ""
    with pytest.raises(AppError):
        validate_profile(data[FLOW_PRINT_LAYOUT], data["document_spec"])
