"""Drive와 PC의 백업 검사 결과가 부재와 미확인을 구분하는지 검증한다."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.workflow import register_job
from app.modules.workflow.pc import claim as claim_pc_command
from app.platform.database.store import UnitOfWork
from app.use_cases.pc_flow import result as submit_pc_result
from tests.fixtures.adapters import TestAdapters as _TestAdapters

pytest_plugins = ("tests.test_drive_storage",)


@pytest.mark.parametrize(
    (
        "drive_accessible",
        "pc_outcome",
        "expected_drive_presence",
        "expected_pc_presence",
        "expected_pc_restorability",
    ),
    [
        (True, "succeeded", "absent", "absent", "not_restorable"),
        (True, "failed", "absent", "unverified", "unverified"),
        (False, "failed", "unverified", "unverified", "unverified"),
    ],
)
def test_drive와_pc_백업확인결과가_부재와_미확인을_전달한다(
    drive_storage_worker_case,
    monkeypatch,
    drive_accessible,
    pc_outcome,
    expected_drive_presence,
    expected_pc_presence,
    expected_pc_restorability,
):
    case = drive_storage_worker_case
    runtime = SimpleNamespace(
        engine=case["engine"],
        config=case["config"],
        storage=case["storage"],
        adapters=_TestAdapters(case["config"]),
        telemetry=case["telemetry"],
    )
    if not drive_accessible:

        def unavailable(*_args, **_kwargs):
            raise AppError("SOURCE_ACCESS_FAILED", 422)

        monkeypatch.setattr(runtime.adapters, "read_backup_file", unavailable)

    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        store_job = unit_of_work.get("jobs", case["job_id"])
        revision = unit_of_work.one("report_revisions", owner_id=case["owner_id"])
        device = unit_of_work.add(
            "devices",
            user_id=case["owner_id"],
            last_seen_at=unit_of_work.timestamp,
        )
        pc_source = unit_of_work.add(
            "sources",
            user_id=case["owner_id"],
            kind="pc",
            purpose="output",
            integration_id=None,
            device_id=device["id"],
            locator="test-backup-folder",
            status="active",
        )
        check_job = register_job(
            unit_of_work,
            "check_backup",
            revision["id"],
            case["owner_id"],
            workflow_id=revision["workflow_id"],
            input_ref={"source_ids": [case["source_id"], pc_source["id"]]},
            effect_key=f"check-backup:{revision['id']}:{uuid4()}",
        )
        assert store_job["kind"] == "store_backup"

    from app.workers.engine import execute

    assert execute(runtime, check_job["id"]) is True

    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        pc_commands = unit_of_work.rows("pc_commands", job_id=check_job["id"])
        assert len(pc_commands) == 3

    for command in pc_commands:
        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            claim_result = claim_pc_command(
                unit_of_work,
                case["owner_id"],
                {"device_id": device["id"]},
                {"command_id": command["id"]},
                {},
                runtime,
            )
            submit_pc_result(
                unit_of_work,
                case["owner_id"],
                {
                    "device_id": device["id"],
                    "claim_token": claim_result["claim_token"],
                    "outcome": pc_outcome,
                    "files": [],
                },
                {"command_id": command["id"]},
                {},
                runtime,
            )

    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        drive_check = unit_of_work.one(
            "backup_checks", revision_id=revision["id"], source_id=case["source_id"]
        )
        pc_check = unit_of_work.one(
            "backup_checks", revision_id=revision["id"], source_id=pc_source["id"]
        )
        assert drive_check["pdf_presence"] == expected_drive_presence
        assert drive_check["json_presence"] == expected_drive_presence
        assert drive_check["manifest_presence"] == expected_drive_presence
        assert pc_check["pdf_presence"] == expected_pc_presence
        assert pc_check["json_presence"] == expected_pc_presence
        assert pc_check["manifest_presence"] == expected_pc_presence
        assert pc_check["restorability"] == expected_pc_restorability
        assert {
            command["status"]
            for command in unit_of_work.rows("pc_commands", job_id=check_job["id"])
        } == {pc_outcome}
