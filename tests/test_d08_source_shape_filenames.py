"""D08 source-shape rows show safe filenames or unobserved values."""

import json
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import polars as pl

from app.modules.report.calculations import PreparedInput
from app.modules.report.public_calculations.calculation import compute
from app.modules.report.public_calculations.performance import (
    _source_file_labels,
    server_benchmark_report,
)

DEFINITION = Path(__file__).parent / "fixtures/reports/D08-01-definition.json"
LOG_ROLE = "korean_server_benchmark_logs"
HOST_ROLE = "korean_server_host_metadata"
LOG_CONTENT = (
    "run_id,host_id,git_tag,test_name,metric_value,unit,p95_latency,duration_s,error_log,cpu_model\n"
    "r1,h1,v1,cpu_prime_64k,10,ops/sec,3,4,,CPU\n"
    "r2,h1,v1,fio_rand_read,11,MB/s,3,4,,CPU\n"
    "r3,h1,v1,fio_rand_write,9,MB/s,3,4,,CPU\n"
    "r4,h1,v1,iperf_bandwidth,8,Gbps,3,4,,CPU\n"
    "r5,h1,v1,mem_stream_copy,28.8,GB/s,3,4,,CPU\n"
).encode()
HOST_CONTENT = json.dumps(
    [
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
).encode()


def calculate(log_filename, host_filename):
    definition = json.loads(DEFINITION.read_text(encoding="utf-8"))
    sources = [
        PreparedInput(LOG_ROLE, "log-version", "csv", LOG_CONTENT, log_filename),
        PreparedInput(HOST_ROLE, "host-version", "json", HOST_CONTENT, host_filename),
    ]
    result = compute(
        definition,
        sources,
        {},
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2025, 1, 2, tzinfo=UTC),
        datetime(2025, 1, 1, tzinfo=UTC),
    )
    return result.facts


def source_shape_values(facts):
    rows = facts["source_shapes"]
    return {rows["rows"][row_id]["file"]["value"] for row_id in rows["order"]}


def without_source_shape_labels(facts):
    return {
        key: value
        for key, value in facts.items()
        if key not in {"source_shapes", "source_files"}
    }


def test_source_shape_displays_safe_basename_and_preserves_calculations():
    observed = calculate("/private/upload/benchmark.csv", r"C:\upload\hosts.json")
    missing = calculate(None, None)

    rows = observed["source_shapes"]
    assert rows["rows"][rows["order"][0]]["file"]["value"] == "benchmark.csv"
    assert rows["rows"][rows["order"][1]]["file"]["value"] == "hosts.json"
    assert all(
        "/" not in name and "\\" not in name for name in source_shape_values(observed)
    )
    assert without_source_shape_labels(observed) == without_source_shape_labels(missing)


def test_missing_or_unsafe_filenames_are_explicitly_unobserved():
    missing = calculate(None, "../")
    rows = missing["source_shapes"]

    assert all(
        rows["rows"][row_id]["file"]["value"] is None
        and rows["rows"][row_id]["file"]["status"] == "not_observed"
        for row_id in rows["order"]
    )

    labels, issues = _source_file_labels({LOG_ROLE: None, HOST_ROLE: "../"})
    assert labels == {LOG_ROLE: None, HOST_ROLE: None}
    assert issues == {
        LOG_ROLE: "업로드 메타데이터에 filename 값이 없음",
        HOST_ROLE: "안전한 basename을 추출할 수 없음",
    }


def test_three_argument_server_report_keeps_compatibility_without_filenames():
    result = server_benchmark_report(
        "D08-01",
        {
            LOG_ROLE: pl.read_csv(BytesIO(LOG_CONTENT)),
            HOST_ROLE: pl.read_json(BytesIO(HOST_CONTENT)),
        },
        {},
    )

    assert result["source_file_labels"] == {LOG_ROLE: None, HOST_ROLE: None}
    assert result["source_file_label_issues"] == {
        LOG_ROLE: "업로드 메타데이터에 filename 값이 없음",
        HOST_ROLE: "업로드 메타데이터에 filename 값이 없음",
    }
