"""한 입력 역할에는 계산 모드와 관계없이 파일 하나만 연결한다."""

import json
from datetime import datetime
from pathlib import Path

import pytest

from app.core.exceptions import AppError
from app.modules.report.calculations import (
    PreparedInput,
    calculate,
    validate_role_dataset,
)
from app.use_cases.input_flow import (
    RoleInputVerification,
    RoleSelectionVerificationContext,
    input_ready,
    verify_role_selection,
)

PLAN = json.loads(
    (
        Path(__file__).parent / "fixtures" / "reports" / "personal_fixture.json"
    ).read_text()
)["calculation_plan"]
START = datetime.fromisoformat("2025-02-01T00:00:00+09:00")
END = datetime.fromisoformat("2025-03-01T00:00:00+09:00")
CONTENT = b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n"


def _input(version_id: str, content: bytes = CONTENT) -> PreparedInput:
    return PreparedInput("tasks", version_id, "csv", content)


def test_declarative_role_calculates_one_file():
    result = calculate(PLAN, [_input("version-1")], START, END)

    assert result.facts["completion_rate"]["value"] == "0"
    assert result.facts["completion_rate"]["evidence_ids"]


@pytest.mark.parametrize("mode", ["declarative", "domain"])
def test_role_dataset_rejects_multiple_files_for_each_calculation_mode(mode: str):
    with pytest.raises(AppError) as error:
        validate_role_dataset(
            mode,
            PLAN["input_roles"][0],
            [_input("version-1"), _input("version-2", CONTENT + b"\n")],
        )

    assert error.value.status == 422
    assert error.value.info["code"] == "INVALID_CONTENT"


def test_declarative_calculation_rejects_multiple_files_for_one_role():
    with pytest.raises(AppError) as error:
        calculate(
            PLAN,
            [_input("version-1"), _input("version-2", CONTENT + b"\n")],
            START,
            END,
        )

    assert error.value.status == 422
    assert error.value.info["code"] == "INVALID_CONTENT"


def test_old_verified_multi_input_role_cannot_pass_readiness():
    run = {
        "input_selection_closed_at": "closed",
        "selection_finalized_at": "finalized",
        "settings_snapshot": {
            "input_modes": ["direct"],
            "_verified_role_inputs": {"tasks": {"inputs": {"first": {}, "second": {}}}},
        },
    }
    inputs = [
        {
            "id": input_id,
            "status": "valid",
            "role_id": "tasks",
            "source_kind": "direct",
            "document_version_id": f"version-{index}",
        }
        for index, input_id in enumerate(("first", "second"), start=1)
    ]

    assert not input_ready(
        run,
        inputs,
        required_role_ids={"tasks"},
        role_defined=True,
    )


def test_optional_role_still_rejects_failed_and_valid_duplicates():
    run = {
        "input_selection_closed_at": "closed",
        "selection_finalized_at": "finalized",
        "settings_snapshot": {"input_modes": ["direct"]},
    }
    inputs = [
        {
            "id": "valid",
            "status": "valid",
            "role_id": "tasks",
            "source_kind": "direct",
        },
        {
            "id": "failed",
            "status": "failed",
            "role_id": "tasks",
            "source_kind": "direct",
        },
    ]

    assert not input_ready(
        run,
        inputs,
        optional_role_ids={"tasks"},
        role_defined=True,
    )


def test_role_selection_rejects_multiple_snapshots_before_reading_storage():
    class Storage:
        reads = 0

        def read(self, _key: str) -> bytes:
            self.reads += 1
            return CONTENT

    context = RoleSelectionVerificationContext(
        run_id="run",
        role_id="tasks",
        expected_state_version=1,
        plan_mode="declarative",
        role_digest="unused-before-file-limit-check",
        role=PLAN["input_roles"][0],
        inputs=(
            RoleInputVerification("first", "version-1", (), "first.csv", "csv"),
            RoleInputVerification("second", "version-2", (), "second.csv", "csv"),
        ),
    )
    storage = Storage()

    with pytest.raises(AppError) as error:
        verify_role_selection(storage, context)

    assert error.value.status == 422
    assert error.value.info["code"] == "INVALID_CONTENT"
    assert storage.reads == 0
