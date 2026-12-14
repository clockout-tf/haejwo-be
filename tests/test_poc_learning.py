"""D05-01은 세션을 최초 이벤트의 달과 주에 귀속한다."""

import csv
import json
import os
from datetime import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path
from uuid import UUID
from zipfile import ZipFile

import pytest

from app.modules.report.calculations import PreparedInput
from app.modules.report.domain_calculations import compute
from tests.test_poc_registered_calculation import FIXTURES

DEFINITION = json.loads((FIXTURES / "D05-01-definition.json").read_bytes())
ROLE = DEFINITION["calculation_plan"]["input_roles"][0]["id"]
SAMPLE = (
    b"event_id,event_time,event_name,user_id,org_id,course_id,session_id,progress_rate\n"
    b"e0,2024-12-31 23:59:00,video_start,u1,o,c,s0,0\n"
    b"e1,2025-01-01 00:10:00,video_start,u2,o,c,s1,0\n"
    b"e2,2025-01-01 00:11:00,course_complete,u1,o,c,s0,1\n"
    b"e3,2025-01-31 23:50:00,video_start,u2,o,c,s2,0\n"
    b"e4,2025-02-01 00:00:00,course_complete,u2,o,c,s2,1\n"
)


def calculate(content, month, start, end, *, filename=None):
    return compute(
        DEFINITION,
        [PreparedInput(ROLE, str(UUID(int=1)), "csv", content, filename)],
        {"month": month},
        datetime.fromisoformat(start + "T00:00:00+09:00"),
        datetime.fromisoformat(end + "T00:00:00+09:00"),
    )


def test_첫_이벤트_월로_세션을_집계하고_관측_없는_6주를_구별한다():
    facts = calculate(SAMPLE, "2025-01", "2025-01-01", "2025-02-01").facts
    assert (
        facts["event_count"]["value"],
        facts["sessions"]["value"],
        facts["completed_sessions"]["value"],
        facts["active_users"]["value"],
    ) == (3, 2, 1, 2)
    assert facts["completion_rate"]["value"] == "50"
    assert facts["median_dwell_min"]["value"] == "5"
    assert facts["period_label"]["value"] == "2025년 01월 | 월간 운영 보고"
    assert facts["coverage"]["value"] == (
        "2025-01-01 ~ 2025-01-31 | 경영기획팀 · 교육운영팀"
    )
    assert facts["org_course_note"]["value"] == "조직 1 · 과정 1"
    assert "세션 경과시간 중앙값 5.0분" in facts["session_note"]["value"]
    assert facts["source_names"]["status"] == "not_observed"
    named = calculate(
        SAMPLE,
        "2025-01",
        "2025-01-01",
        "2025-02-01",
        filename=r"private\uploads\events.csv",
    ).facts
    assert named["source_names"]["value"] == "출처: events.csv"
    assert len(facts["weeks"]["order"]) == 5
    march = calculate(SAMPLE, "2025-03", "2025-03-01", "2025-04-01").facts
    assert len(march["weeks"]["order"]) == 6
    assert march["event_count"]["value"] == 0
    assert march["completion_rate"]["status"] == "not_observed"
    assert march["org_course_note"]["value"] == "조직 0 · 과정 0"
    assert "중앙값 미관측" in march["session_note"]["value"]
    february = calculate(SAMPLE, "2021-02", "2021-02-01", "2021-03-01").facts
    assert len(february["weeks"]["order"]) == 4


@pytest.mark.skipif(
    "HAEJWO_POC_D05_HANDOFF" not in os.environ, reason="handoff dataset is opt-in"
)
def test_실제_교육_로그를_독립_오라클로_대조한다():
    root = Path(os.environ["HAEJWO_POC_D05_HANDOFF"])
    expected = json.loads((root / "verification/reference_oracles.json").read_bytes())[
        "values"
    ]["D05-01"]
    with ZipFile(root / "reference/datasets.zip") as archive:
        source = archive.read("D05/smartwork_edu_events_clean.csv")
    facts = calculate(source, "2025-01", "2025-01-01", "2025-02-01").facts
    for key, oracle in (
        ("event_count", "events"),
        ("sessions", "sessions"),
        ("completed_sessions", "completed_sessions"),
        ("active_users", "active_users"),
    ):
        assert facts[key]["value"] == expected[oracle], key
    for key in ("completion_rate", "median_dwell_min"):
        assert Decimal(facts[key]["value"]) == Decimal(expected[key])
    assert facts["weeks"]["order"] == [row["start"] for row in expected["weeks"]]
    month_start = datetime.fromisoformat("2025-01-01T00:00:00")
    month_end = datetime.fromisoformat("2025-02-01T00:00:00")
    from_month = []
    for row in csv.DictReader(StringIO(source.decode("utf-8-sig"))):
        timestamp = datetime.fromisoformat(row["event_time"])
        if month_start <= timestamp < month_end:
            from_month.append(row)
    unique_orgs = {row["org_id"] for row in from_month if row["org_id"]}
    unique_courses = {row["course_id"] for row in from_month if row["course_id"]}
    assert facts["org_course_note"]["value"] == (
        f"조직 {len(unique_orgs):,} · 과정 {len(unique_courses):,}"
    )
    for row in expected["weeks"]:
        actual = facts["weeks"]["rows"][row["start"]]
        for key in ("events", "sessions", "users", "completed"):
            assert actual[key]["value"] == row[key], (row["start"], key)
        assert Decimal(actual["rate"]["value"]) == Decimal(row["rate_pct"])
