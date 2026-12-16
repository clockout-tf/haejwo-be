"""독립 오라클과 0분모·경계 사례로 부스 도메인 계산을 확인한다."""

import json
from copy import deepcopy
from datetime import datetime
from uuid import UUID

import pytest

from app.core.template_payload import FLOW_VERIFICATION_METADATA
from app.modules.report.calculations import PreparedInput
from app.modules.report.domain_calculations import compute
from app.modules.report.exhibition import _benchmark_label, _zone_display_name
from tests.test_registered_calculation import FIXTURES

DEFINITION = json.loads((FIXTURES / "D06-02-definition.json").read_bytes())
START = datetime.fromisoformat("2025-09-01T00:00:00+09:00")
END = datetime.fromisoformat("2025-09-08T00:00:00+09:00")


def calculate(
    positions, zones, collectors, *, zone, definition=DEFINITION, start=START, end=END
):
    sources = [
        PreparedInput(role["id"], str(UUID(int=index)), "csv", data)
        for index, (role, data) in enumerate(
            zip(
                definition["calculation_plan"]["input_roles"],
                [positions, zones, collectors],
                strict=True,
            ),
            1,
        )
    ]
    return compute(definition, sources, {"zone_id": zone}, start, end)


def test_입장_분모가_없어도_관측한_방문과_미관측_도달률을_구분한다():
    result = calculate(
        b"log_id,timestamp,device_id,zone_id,event_type,collector_id\n"
        b"1,2025-09-01 10:00:00,a,B,ENTER,CB\n"
        b"2,2025-09-01 10:05:00,a,B,LEAVE,CB\n"
        b"3,2025-09-08 00:00:00,b,B,ENTER,CB\n",
        b"zone_id,zone_name,booth_name,zone_type,collector_id\n"
        b"B,sample booth,sample booth,BOOTH,CB\n"
        b"E,sample entrance,sample entrance,ENTRANCE,CE\n",
        b"collector_id,zone_id,collector_type\nCB,B,WiFi_AP\nCE,E,WiFi_AP\n",
        zone="B",
    ).facts
    assert result["reach_pct"]["value"] is None
    assert result["reach_pct"]["status"] == "not_observed"
    assert result["total_visits"]["value"] == 1
    assert result["valid_dwell_visits"]["value"] == 1
    assert result["mean_dwell_min"]["value"] == "5"
    assert result["dwell_ge_5min_pct"]["value"] == "100"


def test_중앙값_보조설명은_소수_한자리와_0을_유지한다():
    values = {
        "repeat": {
            "median": {"status": "available", "value": "5"},
            "difference": {"status": "available", "value": "0"},
        }
    }
    assert _benchmark_label(values, "repeat", difference=False) == "중앙값 5.0%"
    assert _benchmark_label(values, "repeat") == "중앙값 대비 0.0%p"
    values["repeat"]["difference"]["value"] = "1.25"
    assert _benchmark_label(values, "repeat") == "중앙값 대비 +1.3%p"


@pytest.mark.parametrize(
    ("name", "zone_id", "expected"),
    [
        ("로봇 특별관", "ZONE_005", "로봇 특별관 05"),
        ("보안 부스 09", "ZONE_009", "보안 부스 09"),
        ("부스", "ZONE_120", "부스 120"),
        ("명칭 그대로", "BOOTH", "명칭 그대로"),
    ],
)
def test_표시명은_실제_번호를_한번만_붙인다(name, zone_id, expected):
    assert _zone_display_name(name, zone_id) == expected


def test_표시명_신규정의만_출력하고_구형_구역명은_보존한다():
    definition = extended_definition()
    positions = b"log_id,timestamp,device_id,zone_id,event_type,collector_id\n"
    zones = b"zone_id,zone_name,booth_name,zone_type,collector_id\nZONE_005,booth,booth,BOOTH,CB\nE,entrance,entrance,ENTRANCE,CE\n"
    collectors = (
        b"collector_id,zone_id,collector_type\nCB,ZONE_005,WiFi_AP\nCE,E,WiFi_AP\n"
    )
    old = calculate(
        positions, zones, collectors, zone="ZONE_005", definition=definition
    ).facts
    assert "zone_display_name" not in old
    schema = definition["facts_schema"]
    schema["properties"]["zone_display_name"] = deepcopy(
        schema["properties"]["zone_name"]
    )
    schema["required"].append("zone_display_name")
    new = calculate(
        positions, zones, collectors, zone="ZONE_005", definition=definition
    ).facts
    assert new["zone_name"] == old["zone_name"]
    assert new["zone_display_name"]["value"] == "booth 05"
    assert new["zone_display_name"]["evidence_ids"] == old["zone_name"]["evidence_ids"]


@pytest.mark.parametrize(
    ("zone_type", "label"), [("SPECIAL", "특별관"), ("BOOTH", "일반 부스")]
)
def test_유형_표시명은_신규정의에만_제공하고_원본_유형은_보존한다(zone_type, label):
    definition = extended_definition()
    positions = b"log_id,timestamp,device_id,zone_id,event_type,collector_id\n"
    zones = f"zone_id,zone_name,booth_name,zone_type,collector_id\nB,booth,booth,{zone_type},CB\nE,entrance,entrance,ENTRANCE,CE\n".encode()
    collectors = b"collector_id,zone_id,collector_type\nCB,B,WiFi_AP\nCE,E,WiFi_AP\n"
    old = calculate(positions, zones, collectors, zone="B", definition=definition).facts
    assert "zone_type_label" not in old
    assert "zone_median_header" not in old
    schema = definition["facts_schema"]
    for name in ("zone_type_label", "zone_median_header"):
        schema["properties"][name] = deepcopy(schema["properties"]["zone_type"])
        schema["required"].append(name)
    new = calculate(positions, zones, collectors, zone="B", definition=definition).facts
    assert new["zone_type"] == old["zone_type"]
    assert new["zone_type_label"]["value"] == label
    assert new["zone_median_header"]["value"] == f"{label} 중앙값"
    assert new["zone_type_label"]["evidence_ids"] == old["zone_type"]["evidence_ids"]


def test_시간대_설명은_요청구간에_걸친_달력일이며_신규정의에서만_제공한다():
    definition = extended_definition()
    positions = b"log_id,timestamp,device_id,zone_id,event_type,collector_id\n"
    zones = b"zone_id,zone_name,booth_name,zone_type,collector_id\nB,booth,booth,BOOTH,CB\nE,entrance,entrance,ENTRANCE,CE\n"
    collectors = b"collector_id,zone_id,collector_type\nCB,B,WiFi_AP\nCE,E,WiFi_AP\n"
    old = calculate(positions, zones, collectors, zone="B", definition=definition).facts
    assert "hourly_basis" not in old
    schema = definition["facts_schema"]
    schema["properties"]["hourly_basis"] = deepcopy(schema["properties"]["zone_name"])
    schema["required"].append("hourly_basis")
    week = calculate(
        positions, zones, collectors, zone="B", definition=definition
    ).facts
    assert week["hourly_basis"]["value"] == "7일 누적 ENTER / 피크 시간대 강조"
    partial = calculate(
        positions,
        zones,
        collectors,
        zone="B",
        definition=definition,
        start=datetime.fromisoformat("2025-09-01T23:00:00+09:00"),
        end=datetime.fromisoformat("2025-09-02T01:00:00+09:00"),
    ).facts
    assert partial["hourly_basis"]["value"] == "2일 누적 ENTER / 피크 시간대 강조"


def test_신규_표시명_정의와_등록_인쇄_프로필_해시가_일치한다():
    from app.core.contracts import SCHEMAS, digest, validate
    from app.modules.report.public_print_layout import (
        PUBLIC_LAYOUT_SOURCE_HASHES,
        load_profile,
    )

    path = FIXTURES / "D06-02-current-definition.json"
    definition = json.loads(path.read_text())
    validate(SCHEMAS["TemplateDefinition"], definition)
    definition[FLOW_VERIFICATION_METADATA] = {
        "source_sha256": PUBLIC_LAYOUT_SOURCE_HASHES["D06-02"],
        "definition_sha256": digest(definition),
    }
    assert load_profile(definition) is not None


def extended_definition():
    definition = deepcopy(DEFINITION)
    properties = definition["facts_schema"]["properties"]
    for name in ("dwell_median_min", "dwell_q25_min", "dwell_q75_min"):
        properties[name] = deepcopy(properties["mean_dwell_min"])
    for name in ("daily_reach_min_pct", "daily_reach_max_pct", "peak_hour_share_pct"):
        properties[name] = deepcopy(properties["reach_pct"])
    properties["peak_concurrent_at"] = deepcopy(properties["period_start"])
    return definition


def test_상세_체류통계와_최초_동시체류시각을_실제_방문에서_계산한다():
    definition = extended_definition()
    result = calculate(
        b"log_id,timestamp,device_id,zone_id,event_type,collector_id\n"
        b"1,2025-09-01 10:00:00,a,B,ENTER,CB\n"
        b"2,2025-09-01 10:01:00,a,B,LEAVE,CB\n"
        b"3,2025-09-01 10:01:00,b,B,ENTER,CB\n"
        b"4,2025-09-01 10:04:00,b,B,LEAVE,CB\n"
        b"5,2025-09-01 10:02:00,c,B,ENTER,CB\n"
        b"6,2025-09-01 10:07:00,c,B,LEAVE,CB\n"
        b"7,2025-09-01 10:04:00,d,B,ENTER,CB\n"
        b"8,2025-09-01 10:13:00,d,B,LEAVE,CB\n"
        b"9,2025-09-01 09:00:00,a,E,ENTER,CE\n"
        b"10,2025-09-01 09:01:00,b,E,ENTER,CE\n"
        b"11,2025-09-01 09:02:00,c,E,ENTER,CE\n"
        b"12,2025-09-01 09:03:00,d,E,ENTER,CE\n"
        b"13,2025-09-02 09:00:00,e,E,ENTER,CE\n",
        b"zone_id,zone_name,booth_name,zone_type,collector_id\n"
        b"B,sample booth,sample booth,BOOTH,CB\n"
        b"E,sample entrance,sample entrance,ENTRANCE,CE\n",
        b"collector_id,zone_id,collector_type\nCB,B,WiFi_AP\nCE,E,WiFi_AP\n",
        zone="B",
        definition=definition,
    )
    facts = result.facts
    assert facts["peak_concurrent_at"]["value"] == "2025-09-01T10:02:00+09:00"
    assert facts["max_concurrent"]["value"] == 2
    assert [
        facts[name]["value"]
        for name in ("dwell_q25_min", "dwell_median_min", "dwell_q75_min")
    ] == ["2.5", "4", "6"]
    assert [
        facts[name]["value"]
        for name in (
            "daily_reach_min_pct",
            "daily_reach_max_pct",
            "peak_hour_share_pct",
        )
    ] == ["0", "100", "100"]
    peak_proof = result.provenance[facts["peak_hour_share_pct"]["evidence_ids"][0]]
    assert (peak_proof["numerator"], peak_proof["denominator"]) == ("4", "4")


def test_체류와_입장이_없으면_상세값을_미관측으로_남긴다():
    facts = calculate(
        b"log_id,timestamp,device_id,zone_id,event_type,collector_id\n",
        b"zone_id,zone_name,booth_name,zone_type,collector_id\n"
        b"B,sample booth,sample booth,BOOTH,CB\n"
        b"E,sample entrance,sample entrance,ENTRANCE,CE\n",
        b"collector_id,zone_id,collector_type\nCB,B,WiFi_AP\nCE,E,WiFi_AP\n",
        zone="B",
        definition=extended_definition(),
    ).facts
    for name in (
        "peak_concurrent_at",
        "dwell_median_min",
        "dwell_q25_min",
        "dwell_q75_min",
        "daily_reach_min_pct",
        "daily_reach_max_pct",
        "peak_hour_share_pct",
    ):
        assert facts[name]["value"] is None
        assert facts[name]["status"] == "not_observed"


def test_체류구간은_경계_초를_중복없이_분류한다():
    from datetime import timedelta

    start = datetime.fromisoformat("2025-09-01T10:00:00")
    lines = ["log_id,timestamp,device_id,zone_id,event_type,collector_id"]
    for index, seconds in enumerate((119, 120, 299, 300, 599, 600)):
        enter = start + timedelta(hours=index)
        leave = enter + timedelta(seconds=seconds)
        lines.append(f"{2 * index + 1},{enter.isoformat()},device{index},B,ENTER,CB")
        lines.append(f"{2 * index + 2},{leave.isoformat()},device{index},B,LEAVE,CB")
    facts = calculate(
        ("\n".join(lines) + "\n").encode(),
        b"zone_id,zone_name,booth_name,zone_type,collector_id\nB,booth,booth,BOOTH,CB\nE,entrance,entrance,ENTRANCE,CE\n",
        b"collector_id,zone_id,collector_type\nCB,B,WiFi_AP\nCE,E,WiFi_AP\n",
        zone="B",
        definition=extended_definition(),
    ).facts
    buckets = facts["dwell_buckets"]
    assert [buckets["rows"][row]["count"]["value"] for row in buckets["order"]] == [
        1,
        2,
        2,
        1,
    ]
    assert facts["valid_dwell_visits"]["value"] == 6
    assert facts["dwell_ge_5min_pct"]["value"] == "50"
    assert facts["reach_pct"]["status"] == "not_observed"
