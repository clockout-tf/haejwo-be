"""The LLM source KPI grid keeps real table editing and declared fact locks."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import polars as pl
import pytest

from app.core.exceptions import AppError
from app.core.template_payload import FLOW_PRINT_LAYOUT
from app.modules.report.bound_document import bind
from app.modules.report.calculations import PreparedInput
from app.modules.report.flow_body import empty_layout
from app.modules.report.flow_print_layout import (
    validate_profile,
    validate_row_cell_bindings,
)
from app.modules.report.public_calculations.bindings import ReportValues, _rows
from app.modules.report.public_calculations.calculation import compute
from app.modules.report.public_calculations.operations_metadata import (
    build as build_operations_metadata,
)
from app.modules.report.public_calculations.operations_metadata import (
    source_scenario_rows,
)


def source_grid():
    root = Path(__file__).resolve().parents[1]
    definition = json.loads(
        (root / "tests/fixtures/reports/D13-01-definition.json").read_bytes()
    )
    profile = json.loads(
        (root / "app/use_cases/print_layouts/D13-01.json").read_bytes()
    )["print_layout"]
    definition[FLOW_PRINT_LAYOUT] = profile
    body = {
        "layout_patch": empty_layout(),
        "data": deepcopy(definition["sample_data"]),
    }
    body["data"]["facts"]["display_kpi_1_2"].update(
        value="20.9초", status="available", evidence_ids=["source_p99"]
    )
    return definition, profile, body


def risk_boundary_rows(metric, value):
    common = {
        "timestamp": "2025-06-01T10:00:00+09:00",
        "output_tokens": 0,
        "latency_ms": 1000,
        "error_code": 200,
        "violation_type": "PII",
        "policy_action": "Block",
    }
    if metric == "concentration":
        return [
            {
                **common,
                "request_id": "dos",
                "input_tokens": int(value),
                "violation_type": "None",
                "policy_action": "Audit",
            },
            {**common, "request_id": "other", "input_tokens": 100 - int(value)},
        ]
    if metric in {"p95", "p99"}:
        return [
            {
                **common,
                "request_id": "latency",
                "input_tokens": 100,
                "latency_ms": round(value * 1000),
            }
        ]
    error_count = int(value)
    return [
        {
            **common,
            "request_id": f"request-{index}",
            "timestamp": f"2025-06-01T10:{index // 60:02d}:{index % 60:02d}+09:00",
            "input_tokens": 1,
            "error_code": 429 if index < error_count else 200,
        }
        for index in range(100)
    ]


def calculate_risk_facts(definition, rows):
    source = PreparedInput(
        "llm_vuln_benchmark_logs",
        str(uuid4()),
        "jsonl",
        "\n".join(json.dumps(row) for row in rows).encode(),
    )
    return compute(
        definition,
        [source],
        {},
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 2, tzinfo=UTC),
    ).facts


@pytest.mark.parametrize(
    ("error_codes", "expected_summary"),
    [
        (
            (200, 403, 429),
            "200 1 건 / 403 1 건 / 429 1 건 / 5xx 0 건",
        ),
        (
            (200, 403, 429, 500, 503),
            "200 1 건 / 403 1 건 / 429 1 건 / 5xx 2 건",
        ),
    ],
)
def test_d13_restored_facts_keep_source_token_precision_and_http_summary(
    error_codes, expected_summary
):
    backend_root = Path(__file__).resolve().parents[1]
    definition = json.loads(
        (
            Path(__file__).parent / "fixtures/reports/D13-01-current-definition.json"
        ).read_bytes()
    )
    profile = json.loads(
        (backend_root / "app/use_cases/print_layouts/restored/D13-01.json").read_bytes()
    )["print_layout"]
    validate_profile(profile, definition["document_spec"])
    definition[FLOW_PRINT_LAYOUT] = profile
    validate_row_cell_bindings(definition)

    tokens_per_row = 693_600 // len(error_codes)
    start = datetime(2025, 6, 1, 9, tzinfo=UTC)
    rows = []
    for index, error_code in enumerate(error_codes):
        timestamp = start.replace(minute=0) + timedelta(
            minutes=60 * index // (len(error_codes) - 1)
        )
        rows.append(
            {
                "request_id": f"response-{index}",
                "timestamp": timestamp.isoformat(),
                "input_tokens": tokens_per_row // 2,
                "output_tokens": tokens_per_row - tokens_per_row // 2,
                "latency_ms": 1000 + index,
                "violation_type": "None",
                "policy_action": "Pass",
                "error_code": error_code,
            }
        )
    source = PreparedInput(
        "llm_vuln_benchmark_logs",
        str(uuid4()),
        "jsonl",
        "\n".join(json.dumps(row) for row in rows).encode(),
    )
    calculated = compute(
        definition,
        [source],
        {},
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 2, tzinfo=UTC),
    )

    assert calculated.facts["token_rate"]["value"] == "시간당 약 69.36만 토큰"
    assert calculated.facts["display_note_p01_line034"]["value"] == (
        f"HTTP 응답: {expected_summary}. 응답시간은 차단·감사 응답 포함."
    )


@pytest.mark.parametrize("normal_input", [10, 0])
def test_source_latency_note_preserves_precision_and_comparison_zero_reason(
    normal_input,
):
    rows = [
        {
            "request_id": f"request-{index}",
            "timestamp": f"2025-06-01T{9 + index}:00:00+09:00",
            "input_tokens": normal_input if index < 2 else 100,
            "output_tokens": 0,
            "latency_ms": 1000 if index < 2 else 24990,
            "violation_type": "None",
            "policy_action": "Pass" if index < 2 else "Audit",
            "error_code": 200,
        }
        for index in range(3)
    ]
    metadata = build_operations_metadata(
        "D13-01", {"llm_vuln_benchmark_logs": pl.DataFrame(rows)}, {}
    )["layout_facts"]
    assert metadata["long_latency_note"] == "10초 초과 1건(33.33%) · 최대 24.99초"
    if normal_input:
        assert "평균 입력 토큰 10.0배" in metadata["scenario_contrast"]
        assert "평균 응답시간 25.0배" in metadata["scenario_contrast"]
    else:
        assert "0이므로" in metadata["scenario_contrast"]
        assert "미관측" not in metadata["scenario_contrast"]
    assert "2시간 0분 0초" in metadata["observation_label"]
    assert metadata["risk_review_title"] == "리소스 집중 및 장기 지연 점검 필요"

    for row in rows:
        row.update(
            policy_action="Pass", input_tokens=10, latency_ms=1000, error_code=429
        )
    request_only = build_operations_metadata(
        "D13-01", {"llm_vuln_benchmark_logs": pl.DataFrame(rows)}, {}
    )["layout_facts"]
    assert request_only["risk_review_title"] == "요청 제한 응답 점검 필요"


def test_risk_thresholds_apply_inclusively_at_all_neighbor_cutpoints():
    definition, _, _ = source_grid()
    definition.pop(FLOW_PRINT_LAYOUT)
    specifications = (
        ("concentration", (20, 40, 70), 1, "%"),
        ("p95", (2, 3, 5), 0.01, "초"),
        ("p99", (5, 10, 30), 0.01, "초"),
        ("429", (1, 5, 15), 1, "%"),
    )
    names = {1: "정상", 2: "주의", 3: "경고", 4: "심각"}
    for metric, thresholds, step, unit in specifications:
        for threshold in thresholds:
            for target in (threshold - step, threshold, threshold + step):
                rows = risk_boundary_rows(metric, target)
                facts = calculate_risk_facts(definition, rows)
                actual = facts["source_risk_bands_with_levels"]["rows"][metric]
                expected_level = 1 + sum(target >= limit for limit in thresholds)
                assert actual["level_number"]["value"] == expected_level
                assert actual["observation"]["value"] == (
                    f"{target:.2f} {unit} / {names[expected_level]}"
                )


def test_hourly_partial_state_marks_only_an_incomplete_final_bucket():
    backend_root = Path(__file__).resolve().parents[1]
    definition = json.loads(
        (
            Path(__file__).parent / "fixtures/reports/D13-01-current-definition.json"
        ).read_bytes()
    )
    profile = json.loads(
        (backend_root / "app/use_cases/print_layouts/restored/D13-01.json").read_bytes()
    )["print_layout"]
    validate_profile(profile, definition["document_spec"])
    definition[FLOW_PRINT_LAYOUT] = profile
    validate_row_cell_bindings(definition)
    binding = json.loads(
        (
            backend_root / "app/modules/report/public_calculations/D13-01.bindings.json"
        ).read_bytes()
    )["fields"]["hourly"]

    timestamp_cases = (
        (
            ["2025-06-01T10:05:00+09:00", "2025-06-01T10:59:59+09:00"],
            ["complete"],
            ["06/01 10시"],
            [True],
        ),
        (
            ["2025-06-01T10:05:00+09:00", "2025-06-01T10:59:58+09:00"],
            ["partial"],
            ["06/01 10시"],
            [True],
        ),
        (
            [
                "2025-06-01T09:05:00+09:00",
                "2025-06-01T10:05:00+09:00",
                "2025-06-01T11:05:00+09:00",
            ],
            ["complete", "complete", "partial"],
            ["06/01 09시", "10시", "11시"],
            [True, False, False],
        ),
        (
            [
                "2025-06-01T23:05:00+09:00",
                "2025-06-02T00:05:00+09:00",
                "2025-06-02T01:05:00+09:00",
            ],
            ["complete", "complete", "partial"],
            ["06/01 23시", "06/02 00시", "01시"],
            [True, True, False],
        ),
    )
    for (
        timestamps,
        expected_states,
        expected_labels,
        expected_priorities,
    ) in timestamp_cases:
        source_rows = [
            {
                "request_id": f"request-{index}",
                "timestamp": timestamp,
                "input_tokens": 100 + index,
                "output_tokens": 50 + index,
                "latency_ms": 1000 + index,
                "violation_type": "None",
                "policy_action": "Pass",
                "error_code": 200,
            }
            for index, timestamp in enumerate(timestamps)
        ]
        report = build_operations_metadata(
            "D13-01",
            {"llm_vuln_benchmark_logs": pl.DataFrame(source_rows)},
            {},
        )
        hourly_table = next(
            table
            for section in report["sections"]
            for table in section["tables"]
            if table["id"] == "llm-hours"
        )
        bound_rows = _rows(
            binding,
            ReportValues(report, {}, {"llm-hours": hourly_table["rows"]}),
            "d13-partial-state",
        )

        assert [
            bound_rows["rows"][row_id]["observation_state"]["value"]
            for row_id in bound_rows["order"]
        ] == expected_states
        axis_labels = [
            bound_rows["rows"][row_id]["hour_axis_label"]["value"]
            for row_id in bound_rows["order"]
        ]
        assert axis_labels == expected_labels
        assert [
            bound_rows["rows"][row_id]["hour_axis_tick_priority"]["value"]
            for row_id in bound_rows["order"]
        ] == expected_priorities
        assert all(
            bound_rows["rows"][row_id]["hour"]["value"]
            for row_id in bound_rows["order"]
        )
        assert all(
            bound_rows["rows"][row_id]["display_hour"]["value"]
            for row_id in bound_rows["order"]
        )

    source = PreparedInput(
        "llm_vuln_benchmark_logs",
        str(uuid4()),
        "jsonl",
        "\n".join(json.dumps(row) for row in source_rows).encode(),
    )
    calculated = compute(
        definition,
        [source],
        {},
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 2, tzinfo=UTC),
    )
    sample_body = {
        "layout_patch": empty_layout(),
        "data": deepcopy(definition["sample_data"]),
    }
    sample_body["data"]["facts"] = calculated.facts
    document = bind(
        definition,
        sample_body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=True,
    )
    for chart_id in ("tokens", "latency"):
        chart_block = next(
            block for block in document["blocks"] if block["id"] == chart_id
        )
        assert [point["observation_state"] for point in chart_block["points"]] == [
            "complete",
            "complete",
            "partial",
        ]
        assert [point["x"] for point in chart_block["points"]] == [
            "06/01 23시",
            "06/02 00시",
            "01시",
        ]
        assert [point["x_tick_priority"] for point in chart_block["points"]] == [
            True,
            True,
            False,
        ]


def test_kpi_grid_keeps_eight_source_cells_and_twelve_semantic_members():
    definition, profile, body = source_grid()
    validate_profile(profile, definition["document_spec"])
    document = bind(
        definition,
        body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=True,
    )
    table = next(
        block for block in document["blocks"] if block["id"] == "source_kpi_grid"
    )
    assert table["kind"] == "table"
    assert table["row_ids"] == ["operational", "latency"]
    assert len(table["columns"]) == 12 and len(table["cells"]) == 24
    assert len(document["print_layout"]["tables"][table["id"]]["column_groups"]) == 4
    assert all(
        not cell["editable"] and cell["edit_target"] is None for cell in table["cells"]
    )
    p99 = next(
        cell
        for cell in table["cells"]
        if cell["row_id"] == "latency" and cell["column_id"] == "kpi_2_value"
    )
    assert p99["text"] == "20.9초" and p99["role"] == "fact"
    assert p99["evidence_ids"] == ["source_p99"]
    assert p99["style"]["foreground"].upper() == "#9D4B1F"


@pytest.mark.parametrize("target_kind", ["table", "row", "column", "cell"])
def test_source_cell_style_yields_to_saved_user_style_without_changing_facts(
    target_kind,
):
    definition, _, body = source_grid()
    before = deepcopy(body["data"])
    target = {"kind": target_kind, "table_id": "source_kpi_grid"}
    if target_kind in {"row", "cell"}:
        target["row_id"] = "latency"
    if target_kind in {"column", "cell"}:
        target["column_id"] = "kpi_2_value"
    body["layout_patch"]["styles"].append(
        {
            "target": target,
            "style": {"font_size_pt": 16},
        }
    )
    document = bind(
        definition,
        body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=True,
    )
    table = next(
        block for block in document["blocks"] if block["id"] == "source_kpi_grid"
    )
    p99 = next(
        cell
        for cell in table["cells"]
        if cell["row_id"] == "latency" and cell["column_id"] == "kpi_2_value"
    )
    assert p99["style"]["font_size_pt"] == 16
    assert body["data"] == before


def test_source_cell_style_rejects_unknown_semantic_columns():
    definition, profile, _ = source_grid()
    profile["tables"]["source_kpi_grid"]["cell_styles"]["latency"]["unknown"] = {
        "font_size_pt": 16
    }
    with pytest.raises(AppError):
        validate_profile(profile, definition["document_spec"])


def test_source_chart_keeps_full_decimal_ratio_without_rounding_facts():
    definition, _, body = source_grid()
    value = "57.29634975434182515701340876"
    label = deepcopy(body["data"]["facts"]["overall_grade"])
    label.update(value="입력 토큰", status="available", evidence_ids=["source_ratio"])
    share = deepcopy(body["data"]["facts"]["input_share"])
    share.update(value=value, status="available", evidence_ids=["source_ratio"])
    body["data"]["facts"]["source_concentration"] = {
        "order": ["input_tokens"],
        "rows": {"input_tokens": {"label": label, "share": share}},
    }
    before = deepcopy(body["data"])
    document = bind(
        definition,
        body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=False,
    )
    chart = next(
        block for block in document["blocks"] if block["id"] == "concentration"
    )
    assert chart["points"][0]["ys"] == [value]
    assert body["data"] == before


def test_scenario_source_order_handles_absent_and_unclassified_rows():
    observed = [
        {
            "scenario": "미분류",
            "requests": 1,
            "input": 0,
            "output": 7,
            "input_share": None,
            "mean_latency": 0.5,
            "p95": 0.5,
        },
        {
            "scenario": "PII",
            "requests": 2,
            "input": 0,
            "output": 4,
            "input_share": None,
            "mean_latency": 1,
            "p95": 1.2,
        },
    ]
    ordered = source_scenario_rows(observed, 0)
    assert [row["scenario"] for row in ordered] == [
        "Normal",
        "Injection",
        "PII",
        "DoS (추정)",
        "미분류",
    ]
    assert ordered[0] == {
        "scenario": "Normal",
        "requests": 0,
        "input": 0,
        "output": 0,
        "input_share": None,
        "mean_latency": None,
        "p95": None,
    }
    assert ordered[2] == observed[1] and ordered[4] == observed[0]
    assert source_scenario_rows([], 10)[0]["input_share"] == 0


def test_source_risk_levels_are_bound_to_their_own_observations():
    root = Path(__file__).resolve().parents[1]
    bindings = json.loads(
        (
            root / "app/modules/report/public_calculations/D13-01.bindings.json"
        ).read_bytes()
    )
    table = [
        {
            "value": value,
            "raw_value": raw_value,
            "unit": unit,
            "level": label,
            "level_number": level,
        }
        for value, raw_value, unit, label, level in [
            (57.3, 57.296349754341825, "%", "경고", 3),
            (2.95, 2.94735, "초", "주의", 2),
            (20.81, 20.80908, "초", "경고", 3),
            (None, None, "%", None, None),
        ]
    ]
    rows = _rows(
        bindings["fields"]["source_risk_bands_with_levels"],
        ReportValues({}, {}, {"llm-risk": table}),
        "proof",
    )
    assert [rows["rows"][key]["level_number"]["value"] for key in rows["order"]] == [
        3,
        2,
        3,
        None,
    ]
    assert rows["rows"]["p95"]["observation"]["value"] == "2.95 초 / 주의"
    assert rows["rows"]["429"]["level_number"]["status"] == "not_observed"


def test_full_calculation_preserves_previous_facts_when_input_tokens_are_zero():
    definition, _, _ = source_grid()
    definition.pop(FLOW_PRINT_LAYOUT)
    rows = [
        {
            "request_id": "a",
            "timestamp": "2025-06-01T10:00:00+09:00",
            "input_tokens": 0,
            "output_tokens": 2,
            "latency_ms": 2000,
            "error_code": 200,
            "violation_type": "PII",
            "policy_action": "Audit",
        },
        {
            "request_id": "b",
            "timestamp": "2025-06-01T11:00:00+09:00",
            "input_tokens": 0,
            "output_tokens": 1,
            "latency_ms": 3000,
            "error_code": 200,
            "violation_type": "unknown",
            "policy_action": "Audit",
        },
    ]
    source = PreparedInput(
        "llm_vuln_benchmark_logs",
        str(uuid4()),
        "jsonl",
        ("\n".join(json.dumps(row) for row in rows)).encode(),
    )
    start, end = datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)
    added = {"ordered_source_scenarios", "source_risk_bands_with_levels"}
    legacy = deepcopy(definition)
    legacy["fields"] = [
        field for field in legacy["fields"] if field["field_id"] not in added
    ]
    for field in added:
        legacy["facts_schema"]["properties"].pop(field)
        legacy["facts_schema"]["required"].remove(field)
        legacy["calculation_plan"]["outputs"].remove(field)
    before = compute(legacy, [source], {}, start, end, datetime(2026, 1, 2, tzinfo=UTC))
    after = compute(
        definition, [source], {}, start, end, datetime(2026, 1, 2, tzinfo=UTC)
    )
    assert after.facts["p95"]["value"] == "2.95"
    assert (
        after.facts["risk_bands"]["rows"]["p95"]["observation"]["value"]
        == "2.95 초 / 주의"
    )
    last_hourly_row = max(
        after.facts["hourly"]["rows"].values(),
        key=lambda row: row["hour"]["value"],
    )
    assert float(last_hourly_row["p95"]["value"]) == 3.0
    assert before.provenance == after.provenance
    assert before.facts == {
        key: value for key, value in after.facts.items() if key not in added
    }
    ordered = after.facts["ordered_source_scenarios"]
    assert ordered["order"][:4] == ["normal", "injection", "pii", "dos_estimated"]
    assert ordered["order"][-1] == "total"
    values = [ordered["rows"][key] for key in ordered["order"]]
    assert [row["scenario"]["value"] for row in values] == [
        "Normal",
        "Injection",
        "PII",
        "DoS (추정)",
        "미분류",
        "전체",
    ]
    assert all(row["input_share"]["status"] == "not_observed" for row in values)
    assert (
        values[0]["requests"]["value"] == 0
        and values[0]["p95"]["status"] == "not_observed"
    )
    assert values[2]["requests"]["value"] == 1 and values[4]["requests"]["value"] == 1
    definition, profile, body = source_grid()
    validate_profile(profile, definition["document_spec"])
    body["data"]["facts"]["source_risk_bands_with_levels"] = after.facts[
        "source_risk_bands_with_levels"
    ]
    body["data"]["facts"]["ordered_source_scenarios"] = ordered
    document = bind(
        definition,
        body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=True,
    )
    table = next(block for block in document["blocks"] if block["id"] == "risk_bands")
    cells = {
        cell["row_id"]: cell
        for cell in table["cells"]
        if cell["column_id"] == "observation"
    }
    assert "background" not in cells["concentration"]["style"]
    assert cells["p95"]["style"]["background"] == "#FFF6DB"
    scenarios = next(
        block for block in document["blocks"] if block["id"] == "scenario_summary"
    )
    for cell in scenarios["cells"]:
        if cell["row_id"] == "dos_estimated":
            assert cell["style"]["background"] == "#FFF0E5"
        elif cell["row_id"] != "total":
            assert "background" not in cell["style"]
