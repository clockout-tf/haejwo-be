"""등록된 제한 연산이 원자료의 변화와 미관측을 구별하는지 확인한다."""

import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError

FIXTURES = Path(__file__).with_name("fixtures") / "reports"


def _calculate(raw: bytes):
    from app.modules.report.calculations import PreparedInput, calculate

    definition = json.loads((FIXTURES / "personal_fixture.json").read_bytes())
    source = PreparedInput("tasks", str(uuid4()), "csv", raw)
    timezone = ZoneInfo("Asia/Seoul")
    return calculate(
        definition["calculation_plan"],
        [source],
        datetime(2025, 1, 1, tzinfo=timezone),
        datetime(2025, 3, 1, tzinfo=timezone),
    )


@pytest.mark.parametrize(
    ("file", "value", "completed", "all_items"),
    [
        ("personal_a.csv", "80", 8, 10),
        ("personal_b.csv", "25", 3, 12),
    ],
)
def test_실제_CSV가_달라지면_집계와_근거가_갱신된다(file, value, completed, all_items):
    calculated = _calculate((FIXTURES / file).read_bytes())
    result = calculated.facts["completion_rate"]
    assert (result["value"], result["unit"], result["status"]) == (
        value,
        "percent",
        "available",
    )
    assert calculated.facts["completed_count"]["value"] == completed
    assert calculated.facts["planned_count"]["value"] == all_items
    evidence = calculated.provenance[result["evidence_ids"][0]]
    validate(SCHEMAS["Evidence"], evidence)
    assert (evidence["numerator"], evidence["denominator"]) == (
        str(completed),
        str(all_items),
    )


def test_0_분모를_실제_0퍼센트로_저장하지_않는다():
    result = _calculate(b"task_id,date,state\n").facts["completion_rate"]
    assert result["value"] is None
    assert result["status"] == "not_observed"


def test_업무_키_중복을_조용히_집계하지_않는다():
    with pytest.raises(AppError) as duplicate:
        _calculate(
            b"task_id,date,state\nA,2025-01-01,planned\nA,2025-01-01,completed\n"
        )
    assert duplicate.value.info["code"] == "INVALID_CONTENT"
