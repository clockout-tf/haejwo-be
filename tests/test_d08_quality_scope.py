"""D08 quality text describes the active contract, not undeclared source columns."""

import json
from pathlib import Path
from uuid import UUID

import pytest

from app.core.exceptions import AppError
from app.modules.report.calculations import PreparedInput, normalize_input
from app.modules.report.public_calculations.performance_facts import (
    server_time_unit_quality,
)

DEFINITION = Path(__file__).parent / "fixtures/reports/D08-01-definition.json"
HEADER = "run_id,host_id,git_tag,test_name,metric_value,unit,p95_latency,duration_s,error_log,cpu_model"
ROW = "r1,h1,v1,cpu_prime_64k,10,ops/sec,3,4,,CPU"


def normalize(content):
    definition = json.loads(DEFINITION.read_text())
    role = next(
        item
        for item in definition["calculation_plan"]["input_roles"]
        if item["id"] == "korean_server_benchmark_logs"
    )
    return normalize_input(
        PreparedInput(role["id"], str(UUID(int=1)), "csv", content.encode()), role
    )


def test_undeclared_timestamp_and_unit_are_excluded_from_normalized_rows():
    original = normalize(f"{HEADER}\n{ROW}\n")
    extra = normalize(
        f"{HEADER},timestamp,p95_latency_unit\n{ROW},2025-01-01 12:00:00,ms\n"
    )
    assert extra == original
    assert "timestamp" not in extra[0] and "p95_latency_unit" not in extra[0]
    assert server_time_unit_quality(reference_contract=True) == {
        "result": "계산 기준에 실행 시각·P95 지연 단위 미지정",
        "judgment": "보완 필요",
    }


def test_legacy_text_and_duplicate_or_missing_required_values():
    assert (
        server_time_unit_quality(reference_contract=False)["result"]
        == "실행 시각 없음 / 지연 단위 미명시"
    )
    with pytest.raises(AppError):
        normalize(f"{HEADER}\n{ROW}\n{ROW}\n")
    with pytest.raises(AppError):
        normalize(f"{HEADER}\n{ROW.replace(',3,4,', ',,4,')}\n")
