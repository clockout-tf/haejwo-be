"""Required throughput units are checked through the public calculation entry point."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from app.core.exceptions import AppError
from app.modules.report.calculations import PreparedInput, normalize_input
from app.use_cases.public_flow_templates import compute

DEFINITION = Path(__file__).parent / "fixtures/reports/D08-01-definition.json"
HEADER = "run_id,host_id,git_tag,test_name,metric_value,unit,p95_latency,duration_s,error_log,cpu_model"
HOSTS = [
    {
        "host_id": "h1",
        "cpu_model": "CPU",
        "cpu_cores": 16,
        "memory_gb": 64,
        "disk_type": "NVMe",
        "network_gbps": 10,
        "rack_zone": "A",
    }
]


def calculate(csv_text: str):
    definition = json.loads(DEFINITION.read_text())
    sources = [
        PreparedInput(
            "korean_server_benchmark_logs", str(UUID(int=1)), "csv", csv_text.encode()
        ),
        PreparedInput(
            "korean_server_host_metadata",
            str(UUID(int=2)),
            "json",
            json.dumps(HOSTS).encode(),
        ),
    ]
    instant = datetime(2025, 1, 1, tzinfo=UTC)
    return compute(
        definition,
        sources,
        {},
        instant,
        instant + timedelta(days=1),
        analysis_at=instant,
    )


@pytest.mark.parametrize(
    "first_unit,second_unit", [("ops/sec", "MB/s"), ("ops/sec", ""), ("", "")]
)
def test_rejects_mixed_or_missing_required_throughput_unit(first_unit, second_unit):
    lines = [
        HEADER,
        f"r1,h1,v1,cpu_prime_64k,10,{first_unit},3,4,,CPU",
        f"r2,h1,v1,cpu_prime_64k,20,{second_unit},3,4,,CPU",
    ]
    with pytest.raises(AppError) as raised:
        calculate("\n".join(lines) + "\n")
    assert raised.value.status == 422
    assert raised.value.info["code"] == "INVALID_CONTENT"
    if first_unit and second_unit:
        assert "측정 단위가 일치하지 않습니다" in str(raised.value.__cause__)


def test_required_unit_is_present_and_normalizes_before_calculation():
    definition = json.loads(DEFINITION.read_text())
    role = next(
        role
        for role in definition["calculation_plan"]["input_roles"]
        if role["id"] == "korean_server_benchmark_logs"
    )
    content = (HEADER + "\nr1,h1,v1,cpu_prime_64k,10,ops/sec,3,4,,CPU\n").encode()
    source = PreparedInput(role["id"], str(UUID(int=1)), "csv", content)
    assert normalize_input(source, role)[0]["unit"] == "ops/sec"


def test_missing_unit_column_is_rejected():
    header = HEADER.replace(",unit", "")
    row = "r1,h1,v1,cpu_prime_64k,10,3,4,,CPU"
    with pytest.raises(AppError) as raised:
        calculate(header + "\n" + row + "\n")
    assert raised.value.status == 422
    assert raised.value.info["code"] == "INVALID_CONTENT"
