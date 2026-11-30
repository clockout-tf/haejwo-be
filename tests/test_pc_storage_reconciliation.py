"""PC 외부 저장 결과 대조 계약을 격리 PostgreSQL에서 검증한다."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.auth.service import token_digest
from app.modules.delivery.storage_jobs import (
    pc_reconcile_result,
    pc_result,
    queue_pc_reconciliation,
)
from app.modules.workflow.pc import authorize_result
from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from scripts.seed import seed


@pytest.fixture
def pc_storage_case(postgres_database_url):
    engine = create_engine(str(postgres_database_url))
    metadata.create_all(engine)
    ids = seed(engine)
    values = {}
    content = b"approved backup bytes"
    digest = sha256(content).hexdigest()
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        device = u.add(
            "devices", user_id=ids["author"], last_seen_at=u.timestamp, revoked_at=None
        )
        source = u.add(
            "sources",
            user_id=ids["author"],
            kind="pc",
            purpose="output",
            integration_id=None,
            device_id=device["id"],
            locator="fixture-folder",
            status="active",
        )
        workflow_id, run_id, report_id, revision_id = (str(uuid4()) for _ in range(4))
        now = u.timestamp
        u.add(
            "workflows", id=workflow_id, owner_id=ids["author"], start_key=str(uuid4())
        )
        u.add(
            "workflow_runs",
            id=run_id,
            workflow_id=workflow_id,
            owner_id=ids["author"],
            kind="manual",
            status="approved",
            settings_snapshot={},
            period_start=datetime(2026, 1, 1, tzinfo=timezone.utc),
            period_end=datetime(2026, 1, 2, tzinfo=timezone.utc),
            state_version=1,
        )
        u.add(
            "reports",
            id=report_id,
            workflow_id=workflow_id,
            owner_id=ids["author"],
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        u.add(
            "report_revisions",
            id=revision_id,
            owner_id=ids["author"],
            workflow_id=workflow_id,
            report_id=report_id,
            run_id=run_id,
            version_no=1,
            title="Approved test backup",
            body={},
            source_refs=[],
            delivery_config={},
            created_by=ids["author"],
        )
        review_request = u.add(
            "review_requests",
            revision_id=revision_id,
            workflow_id=workflow_id,
            reviewer_id=ids["reviewer"],
            status="approved",
            assigned_at=now,
            requested_at=now,
            config_digest="fixture-config-digest",
        )
        approval = u.add(
            "approvals",
            review_request_id=review_request["id"],
            revision_id=revision_id,
            approved_at=now,
            snapshot={},
            snapshot_sha256="0" * 64,
        )
        task = u.add(
            "storage_tasks",
            approval_id=approval["id"],
            source_id=source["id"],
            status="unknown",
            destination_key="fixture-folder",
            error_code="RESULT_UNKNOWN",
        )
        job = register_job(u, "store_backup", task["id"], ids["author"])
        u.change(
            "jobs",
            {"id": job["id"]},
            status="unknown",
            unknown_since=u.timestamp,
            reconcile_count=0,
            lease_epoch=4,
        )
        blob = u.add(
            "file_blobs",
            sha256=digest,
            size_bytes=len(content),
            object_key="fixture/approved.bin",
            state="available",
        )
        ref = u.add(
            "file_refs",
            blob_id=blob["id"],
            owner_id=ids["author"],
            kind="backup_package",
            resource_id=task["id"],
            filename="approved.bin",
            media_type="application/octet-stream",
            access_state="active",
            expires_at=u.timestamp + timedelta(days=90),
        )
        item = u.add(
            "storage_items",
            storage_task_id=task["id"],
            file_ref_id=ref["id"],
            role="pdf",
            status="unknown",
        )
        target = {
            "relative_locator": "Haejwo/approved.pdf",
            "file_ref_id": ref["id"],
            "sha256": digest,
            "size_bytes": len(content),
            "storage_item_id": item["id"],
        }
        original = u.add(
            "pc_commands",
            owner_id=ids["author"],
            job_id=job["id"],
            device_id=device["id"],
            source_id=source["id"],
            action="write",
            status="unknown",
            command_key=f"pc:store:{item['id']}:0",
            target=target,
        )
        values.update(
            ids=ids,
            device=device,
            source=source,
            task=task,
            job=job,
            blob=blob,
            ref=ref,
            item=item,
            original=original,
            target=target,
            digest=digest,
            size=len(content),
        )
    yield engine, values
    engine.dispose()


def test_unknown_write_queues_only_idempotent_read_checks(pc_storage_case):
    engine, case = pc_storage_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job"]["id"])
        queue_pc_reconciliation(u, job)
        queue_pc_reconciliation(u, job)
        commands = u.rows("pc_commands", job_id=job["id"])
        checks = [command for command in commands if command["action"] == "check"]
        assert len(checks) == 1
        assert checks[0]["target"]["original_command_id"] == case["original"]["id"]
        assert (
            checks[0]["target"]["relative_locator"]
            == case["target"]["relative_locator"]
        )
        assert not [
            command
            for command in commands
            if command["action"] == "write" and command["status"] == "pending"
        ]
        assert u.get("jobs", job["id"])["reconcile_count"] == 1


@pytest.mark.parametrize(
    ("outcome", "files", "expected_item", "expected_job"),
    [
        (
            "succeeded",
            [
                {
                    "relative_locator": "Haejwo/approved.pdf",
                    "sha256": "a" * 64,
                    "size_bytes": 22,
                }
            ],
            "unknown",
            "unknown",
        ),
        ("failed", [], "unknown", "unknown"),
        ("unknown", [], "unknown", "unknown"),
        (
            "succeeded",
            [
                {
                    "relative_locator": "Haejwo/approved.pdf",
                    "sha256": "b" * 64,
                    "size_bytes": 22,
                }
            ],
            "unknown",
            "unknown",
        ),
    ],
)
def test_unverified_reconciliation_never_marks_backup_succeeded(
    pc_storage_case, outcome, files, expected_item, expected_job
):
    engine, case = pc_storage_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        queue_pc_reconciliation(u, u.get("jobs", case["job"]["id"]))
        check = u.one("pc_commands", job_id=case["job"]["id"], action="check")
        u.change(
            "pc_commands",
            {"id": check["id"]},
            status="claimed",
            claim_token_digest="fixture-token-digest",
            claim_until=u.timestamp + timedelta(minutes=2),
        )
        check = u.get("pc_commands", check["id"])
        pc_reconcile_result(
            u,
            u.get("jobs", case["job"]["id"]),
            check,
            {"outcome": outcome, "files": files},
        )
        assert u.get("storage_items", case["item"]["id"])["status"] == expected_item
        assert u.get("jobs", case["job"]["id"])["status"] == expected_job
        assert u.get("storage_tasks", case["task"]["id"])["status"] == "unknown"


def test_matching_reconciliation_confirms_external_result(pc_storage_case):
    engine, case = pc_storage_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        queue_pc_reconciliation(u, u.get("jobs", case["job"]["id"]))
        check = u.one("pc_commands", job_id=case["job"]["id"], action="check")
        u.change(
            "pc_commands",
            {"id": check["id"]},
            status="claimed",
            claim_token_digest="fixture-token-digest",
            claim_until=u.timestamp + timedelta(minutes=2),
        )
        pc_reconcile_result(
            u,
            u.get("jobs", case["job"]["id"]),
            u.get("pc_commands", check["id"]),
            {
                "outcome": "succeeded",
                "files": [
                    {
                        "relative_locator": case["target"]["relative_locator"],
                        "sha256": case["digest"],
                        "size_bytes": case["size"],
                    }
                ],
            },
        )
        item = u.get("storage_items", case["item"]["id"])
        assert item["status"] == "succeeded"
        assert item["verified_sha256"] == case["digest"]
        assert item["external_ref"] == case["target"]["relative_locator"]
        assert u.get("storage_tasks", case["task"]["id"])["status"] == "succeeded"
        assert u.get("jobs", case["job"]["id"])["status"] == "succeeded"


@pytest.mark.parametrize("field", ["relative_locator", "sha256", "size_bytes"])
def test_경로_해시_크기_중_하나라도_다르면_저장을_확정하지_않는다(
    pc_storage_case, field
):
    engine, case = pc_storage_case
    observed = {
        "relative_locator": case["target"]["relative_locator"],
        "sha256": case["digest"],
        "size_bytes": case["size"],
    }
    observed[field] = {
        "relative_locator": "Haejwo/other.pdf",
        "sha256": "a" * 64,
        "size_bytes": case["size"] + 1,
    }[field]
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        queue_pc_reconciliation(u, u.get("jobs", case["job"]["id"]))
        check = u.one("pc_commands", job_id=case["job"]["id"], action="check")
        u.change(
            "pc_commands",
            {"id": check["id"]},
            status="claimed",
            claim_token_digest="fixture-token-digest",
            claim_until=u.timestamp + timedelta(minutes=2),
        )

        def reconcile():
            pc_reconcile_result(
                u,
                u.get("jobs", case["job"]["id"]),
                u.get("pc_commands", check["id"]),
                {"outcome": "succeeded", "files": [observed]},
            )

        if field == "relative_locator":
            with pytest.raises(AppError, match="INVALID_CONTENT"):
                reconcile()
        else:
            reconcile()
        assert u.get("storage_items", case["item"]["id"])["status"] == "unknown"
        assert u.get("jobs", case["job"]["id"])["status"] == "unknown"


@pytest.mark.parametrize(
    ("outcome", "expected_item", "expected_task", "expected_job"),
    [
        ("succeeded", "succeeded", "succeeded", "succeeded"),
        ("failed", "failed", "failed", "failed"),
        ("unknown", "unknown", "unknown", "unknown"),
    ],
)
def test_write_response_updates_only_its_confirmed_outcome(
    pc_storage_case, outcome, expected_item, expected_task, expected_job
):
    engine, case = pc_storage_case
    files = (
        [
            {
                "relative_locator": case["target"]["relative_locator"],
                "sha256": case["digest"],
                "size_bytes": case["size"],
            }
        ]
        if outcome == "succeeded"
        else []
    )
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        command = u.get("pc_commands", case["original"]["id"])
        u.change(
            "pc_commands",
            {"id": command["id"]},
            status="claimed",
            claim_token_digest="fixture-token-digest",
            claim_until=u.timestamp + timedelta(minutes=2),
        )
        pc_result(
            u,
            u.get("jobs", case["job"]["id"]),
            u.get("pc_commands", command["id"]),
            {"outcome": outcome, "files": files},
        )
        assert u.get("storage_items", case["item"]["id"])["status"] == expected_item
        assert u.get("storage_tasks", case["task"]["id"])["status"] == expected_task
        assert u.get("jobs", case["job"]["id"])["status"] == expected_job


def test_late_result_cannot_use_expired_or_completed_write_claim(pc_storage_case):
    engine, case = pc_storage_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        command = case["original"]
        u.change(
            "pc_commands",
            {"id": command["id"]},
            status="unknown",
            claim_token_digest=None,
            claim_until=u.timestamp - timedelta(seconds=1),
        )
        with pytest.raises(AppError, match="PC_COMMAND_CONFLICT"):
            authorize_result(
                u,
                case["ids"]["author"],
                {"device_id": case["device"]["id"], "claim_token": "late-token"},
                {"command_id": command["id"]},
                {},
                None,
            )


def test_late_write_response_after_verified_check_is_rejected(pc_storage_case):
    engine, case = pc_storage_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        queue_pc_reconciliation(u, u.get("jobs", case["job"]["id"]))
        u.change(
            "pc_commands",
            {"id": case["original"]["id"]},
            claim_token_digest=token_digest("late-token"),
            claim_until=u.timestamp + timedelta(minutes=2),
        )
        check = u.one("pc_commands", job_id=case["job"]["id"], action="check")
        u.change(
            "pc_commands",
            {"id": check["id"]},
            status="claimed",
            claim_token_digest="check-token-digest",
            claim_until=u.timestamp + timedelta(minutes=2),
        )
        pc_reconcile_result(
            u,
            u.get("jobs", case["job"]["id"]),
            u.get("pc_commands", check["id"]),
            {
                "outcome": "succeeded",
                "files": [
                    {
                        "relative_locator": case["target"]["relative_locator"],
                        "sha256": case["digest"],
                        "size_bytes": case["size"],
                    }
                ],
            },
        )
        with pytest.raises(AppError, match="PC_COMMAND_CONFLICT"):
            authorize_result(
                u,
                case["ids"]["author"],
                {
                    "device_id": case["device"]["id"],
                    "claim_token": "late-token",
                },
                {"command_id": case["original"]["id"]},
                {},
                None,
            )
