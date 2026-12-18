"""같은 구조화 역할의 다중 파일을 안전하게 합산한다."""

import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.report.calculations import PreparedInput, calculate

PLAN = json.loads(
    (
        Path(__file__).parent / "fixtures" / "reports" / "personal_fixture.json"
    ).read_text()
)["calculation_plan"]
START = datetime.fromisoformat("2025-02-01T00:00:00+09:00")
END = datetime.fromisoformat("2025-03-01T00:00:00+09:00")


def _plan(duplicate_policy: str) -> dict:
    return {
        **PLAN,
        "input_roles": [
            {**PLAN["input_roles"][0], "duplicate_policy": duplicate_policy}
        ],
    }


def _input(version_id: str, content: bytes) -> PreparedInput:
    return PreparedInput("tasks", version_id, "csv", content)


def _completion_rate(plan: dict, inputs: list[PreparedInput]) -> tuple[str, dict]:
    result = calculate(plan, inputs, START, END)
    fact = result.facts["completion_rate"]
    evidence = result.provenance[fact["evidence_ids"][0]]
    return fact["value"], evidence


def test_같은_키_역할의_서로다른_파일을_하나의_데이터셋으로_계산한다():
    first = b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n"
    second = b"task_id,date,state\nt2,2025-02-04T09:00:00+09:00,completed\n"

    rate, evidence = _completion_rate(
        _plan("reject"), [_input("version-1", first), _input("version-2", second)]
    )

    assert rate == "50"
    assert evidence["input_version_ids"] == ["version-1", "version-2"]
    expected_hashes = sorted(
        {hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest()}
    )
    assert evidence["input_digest"] == digest(expected_hashes)


def test_같은_SHA의_다른_참조는_데이터를_한번만_계산하고_근거는_보존한다():
    content = (
        b"task_id,date,state\n"
        b"t1,2025-02-03T09:00:00+09:00,planned\n"
        b"t2,2025-02-04T09:00:00+09:00,completed\n"
    )

    rate, evidence = _completion_rate(
        _plan("reject"), [_input("version-a", content), _input("version-b", content)]
    )

    assert rate == "50"
    assert evidence["input_version_ids"] == ["version-a", "version-b"]
    assert evidence["input_digest"] == digest([hashlib.sha256(content).hexdigest()])


def test_중복_사업키는_정책에따라_동일행만_제거한다():
    first = b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n"
    identical = first + b"\n"
    conflicting = b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,completed\n"

    rate, evidence = _completion_rate(
        _plan("dedupe_identical"),
        [_input("version-a", first), _input("version-b", identical)],
    )
    assert rate == "0"
    assert evidence["input_version_ids"] == ["version-a", "version-b"]

    with pytest.raises(AppError) as error:
        _completion_rate(
            _plan("dedupe_identical"),
            [_input("version-a", first), _input("version-c", conflicting)],
        )
    assert error.value.status == 422


def test_사업키_없는_역할은_복수파일_결합을_거부한다():
    plan = _plan("reject")
    plan["input_roles"][0]["key_columns"] = []
    first = b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n"
    second = b"task_id,date,state\nt2,2025-02-04T09:00:00+09:00,completed\n"

    with pytest.raises(AppError) as error:
        calculate(
            plan,
            [_input("version-1", first), _input("version-2", second)],
            START,
            END,
        )
    assert error.value.status == 422
