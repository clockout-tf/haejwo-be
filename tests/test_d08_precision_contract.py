"""D08 precision and source-shape behavior use small local source records."""

import csv
import io
import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from app.modules.report.calculations import PreparedInput
from app.use_cases.public_flow_templates import compute

FIXTURES = Path(__file__).parent / "fixtures/reports"
CURRENT = FIXTURES / "D08-01-reference-precision-definition.json"
LEGACY = FIXTURES / "D08-01-definition.json"
LOG_ROLE = "korean_server_benchmark_logs"
HOST_ROLE = "korean_server_host_metadata"
LOG_FIELDS = (
    "run_id",
    "host_id",
    "git_tag",
    "test_name",
    "metric_value",
    "unit",
    "p95_latency",
    "duration_s",
    "error_log",
    "cpu_model",
)
CPU_RANK_VALUES = (100.123, 200.456, 400.789, 300.234, 500.555, 600.987)
HOSTS = [
    {
        "host_id": f"h{index}",
        "cpu_model": "CPU family X",
        "cpu_cores": cores,
        "memory_gb": memory,
        "disk_type": disk,
        "network_gbps": network,
        "rack_zone": "A",
    }
    for index, (cores, memory, disk, network) in enumerate(
        zip(
            (2, 4, 8, 16, 32, 64),
            (64, 64, 128, 128, 256, 256),
            ("NVMe", "SATA SSD", "NVMe", "SATA SSD", "NVMe", "SATA SSD"),
            (10, 25, 40, 100, 10, 25),
            strict=True,
        )
    )
]
ANALYSIS_AT = datetime(2026, 1, 1, tzinfo=UTC)
PERIOD_START = datetime(2025, 1, 1, tzinfo=UTC)
PERIOD_END = datetime(2026, 1, 1, tzinfo=UTC)


def _rows(hosts, memory_values, *, include_memory=True):
    rows = []
    test_values = (
        ("cpu_prime_64k", "ops/sec"),
        ("fio_rand_read", "MB/s"),
        ("fio_rand_write", "MB/s"),
        ("iperf_bandwidth", "Gbps"),
        ("mem_stream_copy", "GB/s"),
    )
    for index, host in enumerate(hosts):
        for test_name, unit in test_values:
            if test_name == "mem_stream_copy" and not include_memory:
                continue
            if test_name == "cpu_prime_64k":
                value = CPU_RANK_VALUES[index]
            elif test_name == "fio_rand_read":
                value = 100 + index
            elif test_name == "fio_rand_write":
                value = 200 + index
            elif test_name == "iperf_bandwidth":
                value = host["network_gbps"] * 0.8
            else:
                value = memory_values[index]
            rows.append(
                {
                    "run_id": f"r{index}-{test_name}",
                    "host_id": host["host_id"],
                    "git_tag": "v1",
                    "test_name": test_name,
                    "metric_value": value,
                    "unit": unit,
                    "p95_latency": 1.23456,
                    "duration_s": 2.34567,
                    "error_log": "fio timeout"
                    if index == 0 and test_name == "fio_rand_read"
                    else "",
                    "cpu_model": host["cpu_model"],
                }
            )
    return rows


def _sources(
    *,
    hosts=None,
    memory_values=(92.6, 92.7, 80.1, 80.3, 95.5, 95.7),
    include_memory=True,
    extra_fields=False,
):
    hosts = [dict(host) for host in (HOSTS if hosts is None else hosts)]
    rows = _rows(hosts, memory_values, include_memory=include_memory)
    fields = list(LOG_FIELDS)
    if extra_fields:
        fields.append("extra_field")
    content = io.StringIO(newline="")
    writer = csv.DictWriter(content, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({**row, **({"extra_field": "extra"} if extra_fields else {})})
    metadata = [
        {**host, **({"extra_field": "extra"} if extra_fields else {})} for host in hosts
    ]
    return [
        PreparedInput(
            LOG_ROLE,
            "logs-v1",
            "csv",
            content.getvalue().encode(),
            "benchmark.csv",
        ),
        PreparedInput(
            HOST_ROLE,
            "hosts-v1",
            "json",
            json.dumps(metadata).encode(),
            "hosts.json",
        ),
    ]


def _calculate(definition_path, sources=None):
    definition = json.loads(definition_path.read_bytes())
    result = compute(
        definition,
        _sources() if sources is None else sources,
        {},
        PERIOD_START,
        PERIOD_END,
        analysis_at=ANALYSIS_AT,
    )
    return result.facts


def test_dynamic_disk_headers_and_integer_network_ratings():
    facts = _calculate(CURRENT)

    assert facts["nvme_header"]["value"] == "NVMe (3대)"
    assert facts["sata_header"]["value"] == "SATA SSD (3대)"
    network = facts["hardware_profile"]["rows"]["network"]["value"]["value"]
    assert network == "10: 2대 / 25: 2대 / 40: 1대 / 100: 1대"

    changed_hosts = [dict(host) for host in HOSTS]
    changed_hosts[0]["disk_type"] = "SATA SSD"
    changed = _calculate(CURRENT, _sources(hosts=changed_hosts))
    assert changed["nvme_header"]["value"] == "NVMe (2대)"
    assert changed["sata_header"]["value"] == "SATA SSD (4대)"


def test_utf8_bom_preserves_source_counts_and_comparisons():
    sources = _sources()
    original = _calculate(CURRENT, sources)
    with_bom = _calculate(
        CURRENT,
        [
            replace(
                source,
                content=b"\xef\xbb\xbf" + source.content.removeprefix(b"\xef\xbb\xbf"),
            )
            for source in sources
        ],
    )

    for name in ("runs", "hosts", "source_columns", "metadata_columns"):
        assert with_bom[name]["value"] == original[name]["value"]
    before, after = original["error_comparison"], with_bom["error_comparison"]
    assert before["order"] == after["order"]
    for row_id in before["order"]:
        assert {key: cell["value"] for key, cell in before["rows"][row_id].items()} == {
            key: cell["value"] for key, cell in after["rows"][row_id].items()
        }


def test_new_precision_contract_keeps_raw_values_and_legacy_rounding():
    old = _calculate(LEGACY)
    new = _calculate(CURRENT)

    assert "r=0.9." in old["cpu_correlation"]["value"]
    assert "r=0.943." in new["cpu_correlation"]["value"]
    assert abs(
        Decimal(new["cpu_spearman"]["value"]) - Decimal("0.942857142857")
    ) < Decimal("0.000000001")
    assert "64GB: 92.7" in old["memory_profile"]["value"]
    assert "64GB: 92.65" in new["memory_profile"]["value"]
    for name in ("memory_formula", "memory_matches", "memory_runs", "memory_share"):
        assert old[name]["value"] == new[name]["value"]

    old_rate = old["error_rank"]["rows"][old["error_rank"]["order"][0]]["rate"]
    new_rate = new["error_rank"]["rows"][new["error_rank"]["order"][0]]["rate"]
    assert old_rate["value"] == "16.67"
    assert abs(Decimal(new_rate["value"]) - Decimal(100) / Decimal(6)) < Decimal(
        "0.000000000001"
    )


def test_memory_evidence_distinguishes_matches_no_matches_and_empty_population():
    matching = (28.8, 999.123, 57.6, 999.123, 115.2, 999.123)
    observed = _calculate(CURRENT, _sources(memory_values=matching))
    assert (observed["memory_matches"]["value"], observed["memory_runs"]["value"]) == (
        3,
        6,
    )

    no_matches = _calculate(CURRENT, _sources(memory_values=(99999.123,) * len(HOSTS)))
    assert no_matches["memory_matches"]["value"] == 0
    assert no_matches["memory_runs"]["value"] == 6
    assert Decimal(no_matches["memory_share"]["value"]) == 0

    empty = _calculate(CURRENT, _sources(include_memory=False))
    assert empty["memory_runs"]["value"] == 0
    assert empty["memory_share"]["status"] == "not_observed"


def test_current_contract_counts_source_keys_without_changing_legacy_shape():
    changed = _sources(extra_fields=True)
    old = _calculate(LEGACY, changed)
    new = _calculate(CURRENT, changed)

    assert (old["source_columns"]["value"], old["metadata_columns"]["value"]) == (
        10,
        7,
    )
    assert (new["source_columns"]["value"], new["metadata_columns"]["value"]) == (
        11,
        8,
    )
    assert new["runs"]["value"] == old["runs"]["value"] == len(HOSTS) * 5
