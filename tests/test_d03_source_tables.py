"""D03 source tables preserve financial facts and editable table layout."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.contracts import SCHEMAS, validate
from app.core.template_payload import FLOW_PRINT_LAYOUT, public_template_schema
from app.modules.report import bound_document, flow_body, flow_generation
from app.modules.report.calculations import PreparedInput
from app.modules.report.flow_print_layout import validate_profile
from app.modules.report.public_calculations.calculation import compute
from app.modules.report.public_calculations.finance_display import (
    amount,
    month_title,
    rounded,
    source_annual_kpi_rows,
    source_monthly_kpi_rows,
)

ROOT = Path(__file__).resolve().parents[1]


def _definition(key):
    definition = json.loads(
        (ROOT / f"tests/fixtures/reports/{key}-definition.json").read_text()
    )
    profile = json.loads(
        (ROOT / f"app/use_cases/print_layouts/{key}.json").read_text()
    )["print_layout"]
    validate(SCHEMAS["TemplateDefinition"], public_template_schema(definition))
    validate_profile(profile, definition["document_spec"])
    definition[FLOW_PRINT_LAYOUT] = profile
    return definition


def test_annual_display_preserves_missing_year_and_names_nonconsecutive_comparison():
    row = {
        "year": "2023",
        "transactions": 1,
        "customers": 1,
        "income": 10.0,
        "expense": 5.0,
        "consumption": 5.0,
        "savings": 0.0,
        "net": 5.0,
        "goal_users": 0,
    }
    changes = {key: None for key in row if key != "year"}
    single = source_annual_kpi_rows([row], changes)
    assert single[0] == {
        "label": "지표 (금액: 만원)",
        "earlier": "2023년",
        "later": None,
        "change": "전년 대비",
    }
    assert all(item["later"] is None and item["change"] is None for item in single[1:])
    later = {**row, "year": "2025"}
    assert (
        source_annual_kpi_rows([row, later], changes)[0]["change"]
        == "직전 관측 연도 대비"
    )


def test_monthly_display_distinguishes_percent_and_net_flow_amount():
    rows = [
        {
            "label": "입금액",
            "unit": "만원(가정)",
            "current": 12.0,
            "previous": None,
            "month_change": None,
            "year_change": 2.5,
        },
        {
            "label": "순현금흐름",
            "unit": "만원(가정)",
            "current": 1.2,
            "previous": 4.6,
            "month_change": -3.4,
            "year_change": None,
        },
    ]
    result = source_monthly_kpi_rows(rows)
    assert result[0]["previous"] is None and result[0]["month_change"] is None
    assert result[0]["year_change"] == "+2.5%"
    assert result[1]["month_change"] == "-3.4" and result[1]["year_change"] is None


@pytest.mark.parametrize(
    ("won", "expected"),
    ((14_500, "1.5"), (-14_500, "-1.5"), (0, "0.0")),
)
def test_financial_amount_display_rounds_half_up_without_changing_zero(won, expected):
    assert amount(won) == expected
    assert rounded(won, 10_000, 1) == float(expected)


def test_month_title_uses_the_selected_calendar_month_with_source_zero_padding():
    assert month_title("2024-01") == "2024년 01월 금융 거래 내부 보고서"


@pytest.mark.parametrize("key", ["D03-01", "D03-02"])
def test_source_table_preserves_old_facts_and_allows_layout_editing(key):
    definition = _definition(key)
    rows = [
        {
            "txn_id": "t1",
            "user_id": "u1",
            "account_id": "a1",
            "txn_time": "2024-01-02 09:00:00",
            "merchant": "회사",
            "category": "급여",
            "amount": 200000,
            "balance": 200000,
            "goal_tag": "",
        },
        {
            "txn_id": "t2",
            "user_id": "u1",
            "account_id": "a1",
            "txn_time": "2024-01-03 09:00:00",
            "merchant": "상점",
            "category": "식비",
            "amount": -30000,
            "balance": 170000,
            "goal_tag": "생활비관리",
        },
        {
            "txn_id": "t3",
            "user_id": "u1",
            "account_id": "a1",
            "txn_time": "2025-01-02 09:00:00",
            "merchant": "회사",
            "category": "급여",
            "amount": 250000,
            "balance": 420000,
            "goal_tag": "",
        },
        {
            "txn_id": "t4",
            "user_id": "u1",
            "account_id": "a1",
            "txn_time": "2025-01-03 09:00:00",
            "merchant": "상점",
            "category": "식비",
            "amount": -50000,
            "balance": 370000,
            "goal_tag": "생활비관리",
        },
    ]
    source = PreparedInput(
        "financial_transactions",
        str(uuid4()),
        "json",
        json.dumps(rows, ensure_ascii=False).encode(),
    )
    scope = {} if key == "D03-01" else {"month": "2025-01"}
    start, end, analysis = (
        datetime(2024, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 2, tzinfo=UTC),
    )
    added = (
        {"source_annual_kpis"}
        if key == "D03-01"
        else {"source_monthly_kpis", "source_goal_summary"}
    )
    legacy = deepcopy(definition)
    legacy.pop(FLOW_PRINT_LAYOUT)
    legacy["fields"] = [
        field for field in legacy["fields"] if field["field_id"] not in added
    ]
    for field in added:
        legacy["facts_schema"]["properties"].pop(field)
        legacy["facts_schema"]["required"].remove(field)
        legacy["calculation_plan"]["outputs"].remove(field)
    before = compute(legacy, [source], scope, start, end, analysis)
    after = compute(definition, [source], scope, start, end, analysis)
    assert before.provenance == after.provenance
    assert before.facts == {
        name: value for name, value in after.facts.items() if name not in added
    }
    body = flow_generation.generated_body(
        definition, [], {"values": []}, facts=after.facts, provenance=after.provenance
    )
    body["layout_patch"] = deepcopy(body["layout_patch"])
    table_id = "annual_kpis" if key == "D03-01" else "monthly_kpis"
    block_spec = next(
        block
        for block in definition["document_spec"]["blocks"]
        if block["id"] == table_id
    )
    assert len(block_spec["columns"]) == (4 if key == "D03-01" else 5)
    row_id = after.facts[block_spec["row_source"]["field_id"]]["order"][0]
    body["layout_patch"]["styles"].append(
        {
            "target": {
                "kind": "cell",
                "table_id": table_id,
                "row_id": row_id,
                "column_id": "label",
            },
            "style": {"font_size_pt": 10},
        }
    )
    source_order = after.facts[block_spec["row_source"]["field_id"]]["order"]
    body["layout_patch"]["tables"].append(
        {
            "table_id": table_id,
            "row_order": [*source_order, "user_row"],
            "column_order": [
                *(column["id"] for column in block_spec["columns"]),
                "extra",
            ],
            "added_row_ids": ["user_row"],
            "added_columns": [{"id": "extra", "title": "메모"}],
            "custom_cells": [
                {
                    "row_id": "user_row",
                    "column_id": "extra",
                    "authored_field_id": "custom_note",
                }
            ],
        }
    )
    body["data"]["authored"]["custom_note"] = "작성한 메모"
    flow_body.validate_body(body, definition)
    document = bound_document.bind(
        definition,
        body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=True,
    )
    table = next(block for block in document["blocks"] if block["id"] == table_id)
    cell = next(
        cell
        for cell in table["cells"]
        if cell["row_id"] == row_id and cell["column_id"] == "label"
    )
    assert cell["style"]["font_size_pt"] == 10 and not cell["editable"]
    note = next(
        cell
        for cell in table["cells"]
        if cell["row_id"] == "user_row" and cell["column_id"] == "extra"
    )
    assert note["text"] == "작성한 메모" and note["editable"]
    assert body["data"]["facts"] == after.facts
