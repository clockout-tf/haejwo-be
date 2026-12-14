"""D10-03 monthly security risk with deterministic joins and scoring."""

import json
import os
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from uuid import UUID
from zipfile import ZipFile

import pytest

from app.modules.report.audit_risk import _risk_level
from app.modules.report.calculations import PreparedInput
from app.modules.report.domain_calculations import compute
from tests.test_poc_registered_calculation import FIXTURES

DEFINITION = json.loads((FIXTURES / "D10-03-definition.json").read_bytes())
ROLES = [role["id"] for role in DEFINITION["calculation_plan"]["input_roles"]]
PERIOD = {
    "period_start": "2025-06-01T00:00:00+09:00",
    "period_end": "2025-07-01T00:00:00+09:00",
}
SCOPE = {"month": "2025-06"}


def sample(*, no_access=False):
    events = (
        (
            ("00:00:00", "low", "Fail", "burst_failed_login"),
            ("00:04:00", "low", "Fail", "burst_failed_login"),
            ("00:10:00", "low", "Fail", "burst_failed_login"),
            ("01:00:00", "high", "Success", "after_hours_access"),
            ("02:00:00", "low", "Fail", "privilege_escalation"),
            ("03:00:00", "high", "Success", "privilege_escalation"),
            ("04:00:00", "high", "Success", "normal"),
        )
        if not no_access
        else ()
    )
    return {
        ROLES[0]: (
            "request_id,timestamp,user_id,resource_id,action,result,ip_address,role_after\n"
            + "".join(
                f"{i},2025-06-01 {time},user01,{resource},view,{result},192.0.2.10,\n"
                for i, (time, resource, result, _) in enumerate(events)
            )
        ).encode(),
        ROLES[1]: (
            "request_id,scenario_type\n"
            + "".join(f"{i},{label}\n" for i, (_, _, _, label) in enumerate(events))
        ).encode(),
        ROLES[2]: b"user_id,base_role,department\nuser01,Member,Fixture\n",
        ROLES[
            3
        ]: b"resource_id,resource_type,criticality,owner_team\nlow,ERP,low,Fixture\nhigh,DB,high,Fixture\n",
    }


def calculate(data, definition=DEFINITION, period=PERIOD):
    sources = [
        PreparedInput(role, str(UUID(int=index)), "csv", data[role])
        for index, role in enumerate(ROLES, 1)
    ]
    return compute(
        definition,
        sources,
        SCOPE,
        datetime.fromisoformat(period["period_start"]),
        datetime.fromisoformat(period["period_end"]),
    )


def test_5분_간격의_실패_사건을_구별하고_무로그일은_점수를_부여하지_않는다():
    facts = calculate(sample()).facts
    assert facts["avg_daily_risk"]["value"] == "34"
    assert facts["important_success"]["value"] == 2
    assert facts["observed_days"]["value"] == 1
    assert (
        facts["daily_risk"]["rows"]["2025-06-02"]["score"]["status"] == "not_observed"
    )
    assert facts["peak_days"]["order"] == ["2025-06-01"]


def test_시스템은_중요_성공_내림차순이고_동률은_이름순이다():
    data = sample()
    data[ROLES[3]] = data[ROLES[3]].replace(b"low,ERP,low", b"low,AAA,low")
    systems = calculate(data).facts["systems"]
    assert [systems["rows"][key]["system"]["value"] for key in systems["order"]] == [
        "DB",
        "AAA",
    ]


def test_동률_시스템은_입력순과_무관하게_이름순이다():
    data = sample()
    data[ROLES[0]] = data[ROLES[0]].replace(
        b"3,2025-06-01 01:00:00,user01,high",
        b"3,2025-06-01 01:00:00,user01,low",
    )
    data[ROLES[3]] = data[ROLES[3]].replace(b"low,ERP,low", b"low,ZZZ,high")
    for reverse in (False, True):
        rows = data[ROLES[0]].splitlines(keepends=True)
        candidate = {
            **data,
            ROLES[0]: b"".join(
                [rows[0], *(reversed(rows[1:]) if reverse else rows[1:])]
            ),
        }
        systems = calculate(candidate).facts["systems"]
        assert [
            systems["rows"][key]["system"]["value"] for key in systems["order"]
        ] == ["DB", "ZZZ"]
        assert [
            systems["rows"][key]["important"]["value"] for key in systems["order"]
        ] == [1, 1]


def test_같은_위험점수는_날짜순이고_미관측일은_제외한다():
    data = sample()
    logs = data[ROLES[0]].decode().splitlines()
    labels = data[ROLES[1]].decode().splitlines()
    for day in (3, 2):
        for line in logs[1:8]:
            identity, rest = line.split(",", 1)
            shifted = rest.replace("2025-06-01", f"2025-06-{day:02}")
            data[ROLES[0]] += f"{day}-{identity},{shifted}\n".encode()
        for line in labels[1:8]:
            identity, kind = line.split(",", 1)
            data[ROLES[1]] += f"{day}-{identity},{kind}\n".encode()
    peaks = calculate(data).facts["peak_days"]
    assert peaks["order"] == ["2025-06-01", "2025-06-02", "2025-06-03"]
    assert [peaks["rows"][day]["score"]["value"] for day in peaks["order"]] == [
        "34"
    ] * 3


def test_위험_유형_점수에_중요_성공_가산을_한번만_포함한다():
    facts = calculate(sample()).facts
    types = facts["risk_types"]
    assert types["order"] == [
        "burst_failed_login",
        "after_hours_access",
        "privilege_escalation",
    ]
    assert [types["rows"][key]["raw_points"]["value"] for key in types["order"]] == [
        4,
        10,
        20,
    ]
    assert sum(row["raw_points"]["value"] for row in types["rows"].values()) == 34
    assert types["rows"]["burst_failed_login"]["groups"]["status"] == "available"
    for kind in ("after_hours_access", "privilege_escalation"):
        assert types["rows"][kind]["groups"]["value"] == 0
        assert types["rows"][kind]["groups"]["status"] == "available"
    assert facts["avg_daily_risk"]["value"] == "34"


def test_새_정의는_비적용_사건을_실제_0과_구분한다():
    definition = deepcopy(DEFINITION)
    definition["calculation_plan"]["outputs"].append("important_privilege_success")
    schema = definition["facts_schema"]
    schema["properties"]["important_privilege_success"] = deepcopy(
        schema["properties"]["access_count"]
    )
    schema["required"].append("important_privilege_success")
    types = calculate(sample(), definition).facts["risk_types"]["rows"]
    assert types["burst_failed_login"]["groups"]["value"] == 2
    for kind in ("after_hours_access", "privilege_escalation"):
        assert types[kind]["groups"]["value"] is None
        assert types[kind]["groups"]["status"] == "not_applicable"


@pytest.mark.parametrize(
    ("score", "level"),
    [
        (0, "낮음"),
        (24, "낮음"),
        (25, "주의"),
        (49, "주의"),
        (50, "높음"),
        (74, "높음"),
        (75, "심각"),
        (100, "심각"),
    ],
)
def test_위험_등급은_정책_경계에서_변한다(score, level):
    assert _risk_level(score) == level


def test_집중일_등급은_신규_행_스키마에만_제공한다():
    old = calculate(sample()).facts["peak_days"]["rows"]["2025-06-01"]
    assert "level" not in old
    definition = deepcopy(DEFINITION)
    schema = definition["facts_schema"]["properties"]
    row = schema["peak_days"]["properties"]["rows"]["additionalProperties"]
    type_schema = schema["risk_types"]["properties"]["rows"]["additionalProperties"][
        "properties"
    ]["type"]
    row["properties"]["level"] = deepcopy(type_schema)
    row["required"].append("level")
    new = calculate(sample(), definition).facts["peak_days"]["rows"]["2025-06-01"]
    assert new["score"] == old["score"]
    assert new["level"]["value"] == "주의"
    assert new["level"]["evidence_ids"] == old["score"]["evidence_ids"]


def test_관측일과_상세기간은_요청_기간과_관측일을_사용하고_구형에는_추가하지_않는다():
    old = calculate(sample()).facts
    assert "observed_comparison" not in old and "detail_period" not in old
    definition = deepcopy(DEFINITION)
    schema = definition["facts_schema"]
    text_schema = schema["properties"]["risk_types"]["properties"]["rows"][
        "additionalProperties"
    ]["properties"]["type"]
    for name in ("observed_comparison", "detail_period"):
        definition["calculation_plan"]["outputs"].append(name)
        schema["properties"][name] = deepcopy(text_schema)
        schema["required"].append(name)
    facts = calculate(sample(), definition).facts
    assert facts["observed_comparison"]["value"] == "관측일 1/30일 · 직전 0/31일"
    assert (
        facts["detail_period"]["value"]
        == "2025-06-01 ~ 2025-06-30 KST · 이상 라벨 기준, 사고 확정 아님"
    )
    assert (
        calculate(sample(no_access=True), definition).facts["observed_comparison"][
            "value"
        ]
        == "관측일 0/30일 · 직전 0/31일"
    )


def test_표시_월과_직전_범위는_실제_계산_기간을_따르고_구형에는_없다():
    old = calculate(sample()).facts
    assert "report_month_label" not in old and "previous_month_label" not in old
    definition = deepcopy(DEFINITION)
    schema = definition["facts_schema"]
    text_schema = schema["properties"]["risk_types"]["properties"]["rows"][
        "additionalProperties"
    ]["properties"]["type"]
    for name in ("report_month_label", "previous_month_label"):
        definition["calculation_plan"]["outputs"].append(name)
        schema["properties"][name] = deepcopy(text_schema)
        schema["required"].append(name)
    facts = calculate(sample(), definition).facts
    assert facts["report_month_label"]["value"] == "2025.06"
    assert (
        facts["previous_month_label"]["value"]
        == "직전 월 비교: 2025-05-01 ~ 2025-05-31"
    )
    partial = {
        "period_start": "2025-06-15T00:00:00+09:00",
        "period_end": "2025-06-20T00:00:00+09:00",
    }
    from app.modules.report.audit_risk import compute as compute_risk

    data = sample()
    sources = [
        PreparedInput(role, str(UUID(int=index)), "csv", data[role])
        for index, role in enumerate(ROLES, 1)
    ]
    facts = compute_risk(
        definition,
        sources,
        datetime.fromisoformat(partial["period_start"]),
        datetime.fromisoformat(partial["period_end"]),
    ).facts
    assert facts["report_month_label"]["value"] == "2025-06-15 ~ 2025-06-19"
    assert (
        facts["previous_month_label"]["value"]
        == "직전 기간 비교: 2025-06-01 ~ 2025-06-14"
    )


@pytest.mark.skipif(
    "HAEJWO_POC_D10_HANDOFF" not in os.environ, reason="handoff dataset is opt-in"
)
def test_실제_감사_데이터의_일일_점수와_월간_비율을_독립_오라클과_대조한다():
    root = Path(os.environ["HAEJWO_POC_D10_HANDOFF"])
    expected = json.loads((root / "verification/reference_oracles.json").read_bytes())[
        "values"
    ]["D10-03"]
    with ZipFile(root / "reference/datasets.zip") as archive:
        facts = calculate(
            {role: archive.read(f"D10/{role}.csv") for role in ROLES}
        ).facts
    for key in (
        "access_count",
        "anomaly_count",
        "anomaly_rate",
        "avg_daily_risk",
        "observed_days",
        "important_success",
        "unique_users",
    ):
        assert facts[key]["value"] == expected[key], key
    for day, wanted in expected["daily"].items():
        actual = facts["daily_risk"]["rows"][day]
        assert int(actual["score"]["value"]) == wanted["score"]
        assert actual["raw_score"]["value"] == wanted["raw_score"]
        assert actual["anomalies"]["value"] == wanted["anomalies"]
