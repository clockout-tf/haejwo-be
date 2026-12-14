"""Original D10-03 comparison metrics retain observed-day semantics."""

import json
from collections import Counter
from copy import deepcopy
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

from app.core.contracts import SCHEMAS, validate
from app.core.template_payload import FLOW_PRINT_LAYOUT, public_template_schema
from app.modules.report import bound_document, flow_generation
from app.modules.report.audit_risk import Risk, _tables
from app.modules.report.calculations import PreparedInput
from app.modules.report.domain_calculations import compute
from app.modules.report.flow_print_layout import validate_profile
from tests.test_audit_risk import PERIOD, ROLES, SCOPE, calculate, sample

ROOT = Path(__file__).resolve().parents[1]


def test_nine_comparison_metrics_use_recorded_logs_and_keep_missing_prior():
    result = calculate(sample())
    comparison = result.facts["source_period_comparison"]
    assert comparison["order"] == [
        "logs",
        "anomalies",
        "groups",
        "priv_success",
        "important",
        "important_priv_success",
        "high_days",
        "severe_days",
        "risk",
    ]
    assert [
        comparison["rows"][key]["current"]["value"] for key in comparison["order"]
    ] == ["7", "6", "2", "1", "2", "1", "0", "0", "34"]
    assert all(
        comparison["rows"][key]["previous"]["status"] == "not_observed"
        for key in comparison["order"]
    )
    assert all(
        comparison["rows"][key]["delta"]["status"] == "not_observed"
        for key in comparison["order"]
    )
    assert result.facts["period_comparison"]["order"] == ["logs", "anomalies", "risk"]


def test_empty_current_period_does_not_fabricate_zero_metrics():
    comparison = calculate(sample(no_access=True)).facts["source_period_comparison"]
    assert all(
        comparison["rows"][key]["current"]["status"] == "not_observed"
        and comparison["rows"][key]["delta"]["status"] == "not_observed"
        for key in comparison["order"]
    )


def test_older_definition_keeps_original_facts_and_provenance():
    definition = json.loads(
        (ROOT / "tests/fixtures/reports/D10-03-definition.json").read_text()
    )
    legacy = deepcopy(definition)
    legacy["calculation_plan"]["outputs"].remove("source_period_comparison")
    legacy["facts_schema"]["properties"].pop("source_period_comparison")
    legacy["facts_schema"]["required"].remove("source_period_comparison")
    data = sample()
    sources = [PreparedInput(role, str(uuid4()), "csv", data[role]) for role in ROLES]
    start, end = (
        datetime.fromisoformat(PERIOD["period_start"]),
        datetime.fromisoformat(PERIOD["period_end"]),
    )
    old = compute(legacy, sources, SCOPE, start, end)
    new = compute(definition, sources, SCOPE, start, end)
    assert old.provenance == new.provenance
    assert old.facts == {
        key: value
        for key, value in new.facts.items()
        if key != "source_period_comparison"
    }


def test_thresholds_use_observed_days_and_include_exact_boundaries():
    current = Risk()
    previous = Risk()
    for day, raw in enumerate([49, 50, 75, 120], 1):
        current.daily[date(2025, 6, day)] = Counter(raw=raw, access=1)
    previous.daily[date(2025, 5, 1)] = Counter(raw=75, access=1)

    def fact(value, unit, *_):
        return {"value": value, "unit": unit}

    comparisons = _tables(
        current, previous, date(2025, 6, 1), date(2025, 7, 1), fact, include_source=True
    )["source_period_comparison"]["rows"]
    assert comparisons["high_days"]["current"]["value"] == "3"
    assert comparisons["severe_days"]["current"]["value"] == "2"
    assert comparisons["high_days"]["previous"]["value"] == "1"
    assert comparisons["severe_days"]["delta"]["value"] == "1"


def test_bound_comparison_keeps_four_columns_and_facts_locked():
    definition = json.loads(
        (ROOT / "tests/fixtures/reports/D10-03-definition.json").read_text()
    )
    profile = json.loads(
        (ROOT / "app/use_cases/print_layouts/D10-03.json").read_text()
    )["print_layout"]
    validate(SCHEMAS["TemplateDefinition"], public_template_schema(definition))
    validate_profile(profile, definition["document_spec"])
    definition[FLOW_PRINT_LAYOUT] = profile
    calculated = calculate(sample())
    body = flow_generation.generated_body(
        definition,
        [],
        {"values": []},
        facts=calculated.facts,
        provenance=calculated.provenance,
    )
    before = deepcopy(body["data"])
    document = bound_document.bind(
        definition,
        body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=True,
    )
    table = next(
        block for block in document["blocks"] if block["id"] == "b_period_comparison"
    )
    assert len(table["row_ids"]) == 9
    assert [column["id"] for column in table["columns"]] == [
        "label",
        "previous",
        "current",
        "delta",
    ]
    assert all(not cell["editable"] for cell in table["cells"])
    assert body["data"] == before
