"""Unused local host metadata does not affect observations or host counts."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.modules.report.calculations import PreparedInput
from app.modules.report.public_calculations.performance_facts import (
    _rank_host_detection_display,
    _select_host_detection_display,
    _select_unlogged_outlier_display,
    _server_display_limits,
    rank_anomaly_hosts,
)
from app.use_cases.public_flow_templates import compute

DEFINITION = (
    Path(__file__).parent
    / "fixtures/reports/D08-01-reference-precision-definition.json"
)


def test_unobserved_rate_sorts_after_measured_zero_without_changing_ties():
    rows = [
        {"host": "A", "detected": 0, "rate": None},
        {"host": "C", "detected": 0, "rate": 0.0},
        {"host": "B", "detected": 0, "rate": 0.0},
        {"host": "D", "detected": 1, "rate": 4.0},
    ]
    result = rank_anomaly_hosts(rows)
    assert [row["host"] for row in result] == ["D", "B", "C", "A"]
    assert result[-1]["rate"] is None


def test_host_display_order_uses_unrounded_rate_without_changing_raw_host_order():
    rows = [
        {"host": "A", "detected": 1, "count": 200, "rate": 0.5},
        {"host": "Z", "detected": 1, "count": 199, "rate": 0.5},
    ]

    assert [row["host"] for row in rank_anomaly_hosts(rows)] == ["A", "Z"]
    assert [row["host"] for row in _rank_host_detection_display(rows)] == ["Z", "A"]


def test_host_display_includes_boundary_detected_ties_and_excludes_zero_hosts():
    rows = [
        {"host": "top", "detected": 10, "count": 20, "rate": 50},
        {"host": "second", "detected": 9, "count": 20, "rate": 45},
        {"host": "tie-low", "detected": 8, "count": 40, "rate": 20},
        {"host": "tie-high", "detected": 8, "count": 10, "rate": 80},
        {"host": "tie-mid", "detected": 8, "count": 20, "rate": 40},
        {"host": "unobserved", "detected": 0, "count": 20, "rate": 0},
    ]

    display = _select_host_detection_display(rows, 3)

    assert [row["host"] for row in display] == [
        "top",
        "second",
        "tie-high",
        "tie-mid",
        "tie-low",
    ]
    assert all(row["detected"] > 0 for row in display)
    assert len(rows) == 6


def test_unlogged_outlier_display_takes_available_prefix_without_padding():
    rows = [{"request": str(index), "throughput": index / 10} for index in range(3)]

    assert _select_unlogged_outlier_display(rows, 5) == rows
    assert _select_unlogged_outlier_display(rows, 2) == rows[:2]
    assert _select_unlogged_outlier_display([], 5) == []


def test_server_display_limits_require_both_registered_positive_integers():
    assert _server_display_limits({}) is None
    assert _server_display_limits(
        {
            "_registered_parameters": {
                "host_detection_display_n": 5,
                "unlogged_outliers_display_n": 5,
            }
        }
    ) == (5, 5)
    with pytest.raises(ValueError):
        _server_display_limits(
            {"_registered_parameters": {"host_detection_display_n": 5}}
        )
    with pytest.raises(ValueError):
        _server_display_limits(
            {
                "_registered_parameters": {
                    "host_detection_display_n": True,
                    "unlogged_outliers_display_n": 5,
                }
            }
        )


def test_unused_metadata_host_keeps_observed_and_registered_host_counts_distinct():
    definition = json.loads(DEFINITION.read_bytes())
    host = {
        "host_id": "h1",
        "cpu_model": "CPU family X",
        "cpu_cores": 8,
        "memory_gb": 64,
        "disk_type": "NVMe",
        "network_gbps": 10,
        "rack_zone": "A",
    }
    unused = {**host, "host_id": "unlogged-host"}
    logs = [
        {
            "run_id": f"r-{test_name}",
            "host_id": "h1",
            "git_tag": "v1",
            "test_name": test_name,
            "metric_value": value,
            "unit": unit,
            "p95_latency": 1.25,
            "duration_s": 2.5,
            "error_log": "",
            "cpu_model": host["cpu_model"],
        }
        for test_name, value, unit in (
            ("cpu_prime_64k", 100.25, "ops/sec"),
            ("fio_rand_read", 200.5, "MB/s"),
            ("fio_rand_write", 300.75, "MB/s"),
            ("iperf_bandwidth", 8, "Gbps"),
            ("mem_stream_copy", 28.8, "GB/s"),
        )
    ]
    log_csv = (
        "run_id,host_id,git_tag,test_name,metric_value,unit,p95_latency,duration_s,"
        "error_log,cpu_model\n"
    )
    log_csv += "\n".join(",".join(str(row[field]) for field in row) for row in logs)
    sources = [
        PreparedInput(
            "korean_server_benchmark_logs",
            "logs-v1",
            "csv",
            log_csv.encode(),
            "benchmark.csv",
        ),
        PreparedInput(
            "korean_server_host_metadata",
            "hosts-v1",
            "json",
            json.dumps([host, unused]).encode(),
            "hosts.json",
        ),
    ]

    facts = compute(
        definition,
        sources,
        {},
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2025, 1, 2, tzinfo=UTC),
        analysis_at=datetime(2026, 1, 1, tzinfo=UTC),
    ).facts

    assert facts["runs"]["value"] == 5
    assert facts["hosts"]["value"] == 1
    assert facts["hardware_hosts"]["value"] == 2
