"""PC 외부 저장 결과 대조 계약을 격리 PostgreSQL에서 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.encoders import jsonable_encoder
from jsonschema import Draft202012Validator, FormatChecker

from app.core.config import Config
from app.core.contracts import CONTRACT, resolve
from app.core.exceptions import AppError
from app.modules.auth.service import token_digest
from app.modules.delivery.storage_jobs import (
    name_for,
    pc_reconcile_result,
    pc_result,
    queue_pc,
    queue_pc_reconciliation,
    refresh_pc_storage_status,
)
from app.modules.lifecycle.maintenance import expire_temporary
from app.modules.workflow.jobs import RECONCILE_DELAYS
from app.modules.workflow.pc import authorize_result, claim
from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage, ref_snapshot
from app.use_cases.pc_flow import result as submit_pc_result
from app.use_cases.workflow_flow import reconcile_unknown
from app.workers.reconciliation import reconcile_due
from scripts.seed import seed


def _test_config() -> Config:
    return Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="test",
        use_test_adapters=True,
    )


def _test_app() -> SimpleNamespace:
    return SimpleNamespace(config=_test_config())


def _test_runtime(engine, **dependencies) -> SimpleNamespace:
    return SimpleNamespace(engine=engine, config=_test_config(), **dependencies)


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
            revision_id=revision_id,
            target=target,
            digest=digest,
            size=len(content),
            content=content,
        )
    yield engine, values
    engine.dispose()


def test_PC_저장_대조는_소유자만_요청하고_새_쓰기없이_확인만_등록한다(pc_storage_case):
    engine, case = pc_storage_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as error:
            reconcile_unknown(
                u,
                case["ids"]["outsider"],
                {"resolution": "request_reconciliation"},
                {"job_id": case["job"]["id"]},
                {},
                _test_app(),
            )
        assert error.value.status == 404
        assert len(u.rows("pc_commands", job_id=case["job"]["id"])) == 1

        result = reconcile_unknown(
            u,
            case["ids"]["author"],
            {"resolution": "request_reconciliation"},
            {"job_id": case["job"]["id"]},
            {},
            _test_app(),
        )
        assert result["status"] == "unknown"
        commands = u.rows("pc_commands", job_id=case["job"]["id"])
        assert (
            len([command for command in commands if command["action"] == "check"]) == 1
        )
        assert not [
            command
            for command in commands
            if command["action"] == "write" and command["status"] == "pending"
        ]


def test_PC_대조_재시도는_누락된_오류코드를_정상화하고_응답계약을_지킨다(
    pc_storage_case,
):
    from app.modules.workflow.service import job_dto

    engine, case = pc_storage_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job"]["id"])
        task = u.get("storage_tasks", case["task"]["id"])
        u.change(
            "jobs",
            {"id": job["id"]},
            error_code=None,
            error_info=AppError(
                None, 409, stage="storage", external_result="unknown"
            ).info,
        )
        legacy = u.get("jobs", job["id"])
        legacy_dto = job_dto(legacy)
        assert legacy_dto["error_code"] == "RESULT_UNKNOWN"
        assert legacy_dto["error"]["code"] == "RESULT_UNKNOWN"
        schema = resolve(
            CONTRACT["paths"]["/jobs/{job_id}/reconcile"]["post"]["responses"]["202"]
        )["content"]["application/json"]["schema"]

        def validate_job_response(data):
            response = {
                "data": data,
                "request_id": str(uuid4()),
                "server_time": u.timestamp,
                "state_version": 1,
            }
            Draft202012Validator(
                {**schema, "components": CONTRACT["components"]},
                format_checker=FormatChecker(),
            ).validate(jsonable_encoder(response))

        validate_job_response(legacy_dto)

        result = reconcile_unknown(
            u,
            case["ids"]["author"],
            {"resolution": "request_reconciliation"},
            {"job_id": job["id"]},
            {},
            _test_app(),
        )
        assert result["status"] == "unknown"
        validate_job_response(result)

        commands = u.rows("pc_commands", job_id=job["id"])
        assert (
            len([command for command in commands if command["action"] == "check"]) == 1
        )
        assert not [
            command
            for command in commands
            if command["action"] == "write" and command["status"] == "pending"
        ]

        refresh_pc_storage_status(u, job, task, None)
        refreshed = u.get("jobs", job["id"])
        assert refreshed["error_code"] == "RESULT_UNKNOWN"
        assert refreshed["error_info"]["code"] == "RESULT_UNKNOWN"

        validate_job_response(job_dto(refreshed))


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


@pytest.mark.parametrize("order", ["automatic_first", "manual_first", "concurrent"])
def test_자동_수동_PC_대조_중복을_차단한다(pc_storage_case, order):
    engine, case = pc_storage_case
    job_id = case["job"]["id"]
    owner = case["ids"]["author"]
    runtime = _test_runtime(engine)
    barrier = Barrier(2)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("jobs", {"id": job_id}, next_reconcile_at=u.timestamp)
        u.change(
            "devices",
            {"id": case["device"]["id"]},
            last_seen_at=u.timestamp,
        )

    def automatic():
        if order == "concurrent":
            barrier.wait(timeout=5)
        reconcile_due(runtime)

    def manual():
        if order == "concurrent":
            barrier.wait(timeout=5)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            return reconcile_unknown(
                u,
                owner,
                {"resolution": "request_reconciliation"},
                {"job_id": job_id},
                {},
                runtime,
            )

    if order == "automatic_first":
        automatic()
        manual()
    elif order == "manual_first":
        manual()
        automatic()
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(automatic), pool.submit(manual)]
            for future in futures:
                future.result(timeout=10)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        commands = u.rows("pc_commands", job_id=job_id)
        checks = [command for command in commands if command["action"] == "check"]
        writes = [command for command in commands if command["action"] == "write"]

        assert len(checks) == 1
        assert len(writes) == 1
        assert checks[0]["status"] == "pending"
        assert writes[0]["status"] == "unknown"
        assert writes[0]["id"] == case["original"]["id"]
        assert checks[0]["target"]["original_command_id"] == case["original"]["id"]

        job = u.get("jobs", job_id)
        assert job["status"] == "unknown"
        assert job["reconcile_count"] == 1

        check_id = checks[0]["id"]
        acquired = claim(
            u,
            owner,
            {"device_id": case["device"]["id"]},
            {"command_id": check_id},
            {},
            _test_app(),
        )
        assert acquired["claim_token"]

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as error:
            claim(
                u,
                owner,
                {"device_id": case["device"]["id"]},
                {"command_id": check_id},
                {},
                _test_app(),
            )
        assert error.value.status == 409
        assert error.value.info["code"] == "PC_COMMAND_CONFLICT"

        reconcile_unknown(
            u,
            owner,
            {"resolution": "request_reconciliation"},
            {"job_id": job_id},
            {},
            runtime,
        )

        assert len(u.rows("pc_commands", job_id=job_id, action="check")) == 1
        assert len(u.rows("pc_commands", job_id=job_id, action="write")) == 1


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

        with pytest.raises(AppError) as error:
            reconcile_unknown(
                u,
                case["ids"]["author"],
                {"resolution": "request_reconciliation"},
                {"job_id": case["job"]["id"]},
                {},
                _test_app(),
            )

        assert error.value.status == 409
        assert error.value.info["code"] == "INVALID_STATE"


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
                _test_app(),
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
                _test_app(),
            )


def test_획득한_PC_쓰기_실행권이_만료되면_unknown_전환후_지연응답을_거절한다(
    pc_storage_case, tmp_path
):
    engine, case = pc_storage_case
    runtime = SimpleNamespace(config=_test_config(), storage=LocalStorage(tmp_path))
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        command = u.get("pc_commands", case["original"]["id"])
        u.change(
            "jobs",
            {"id": case["job"]["id"]},
            status="blocked",
            unknown_since=None,
            next_reconcile_at=None,
            reconcile_count=0,
        )
        u.change("storage_tasks", {"id": case["task"]["id"]}, status="writing")
        u.change("storage_items", {"id": case["item"]["id"]}, status="writing")
        u.change(
            "pc_commands",
            {"id": command["id"]},
            status="pending",
            claim_token_digest=None,
            claim_until=None,
        )
        acquired = claim(
            u,
            case["ids"]["author"],
            {"device_id": case["device"]["id"]},
            {"command_id": command["id"]},
            {},
            _test_app(),
        )
        late_token = acquired["claim_token"]
        u.change(
            "pc_commands",
            {"id": command["id"]},
            claim_until=u.timestamp - timedelta(seconds=1),
        )

        expire_temporary(u, runtime)
        expired = u.get("pc_commands", command["id"])
        unknown_job = u.get("jobs", case["job"]["id"])
        assert expired["status"] == "unknown"
        assert expired["claim_token_digest"] is None
        assert unknown_job["status"] == "unknown"
        assert unknown_job["next_reconcile_at"] == (
            unknown_job["unknown_since"] + timedelta(seconds=RECONCILE_DELAYS[0])
        )
        assert u.get("storage_items", case["item"]["id"])["status"] == "unknown"
        assert u.get("storage_tasks", case["task"]["id"])["status"] == "unknown"

        with pytest.raises(AppError, match="PC_COMMAND_CONFLICT"):
            submit_pc_result(
                u,
                case["ids"]["author"],
                {
                    "device_id": case["device"]["id"],
                    "claim_token": late_token,
                    "outcome": "succeeded",
                    "files": [
                        {
                            "relative_locator": case["target"]["relative_locator"],
                            "sha256": case["digest"],
                            "size_bytes": case["size"],
                        }
                    ],
                },
                {"command_id": command["id"]},
                {},
                _test_app(),
            )


def test_PC_저장_불명확_대조를_30초_2분_10분에_최대_세번_자동실행한다(
    pc_storage_case,
):
    assert RECONCILE_DELAYS == (30, 120, 600)
    engine, case = pc_storage_case
    runtime = _test_runtime(engine)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job"]["id"])
        unknown_since = job["unknown_since"]
        first_due = unknown_since + timedelta(seconds=RECONCILE_DELAYS[0])
        u.change("jobs", {"id": job["id"]}, next_reconcile_at=first_due)

    for index, delay in enumerate(RECONCILE_DELAYS):
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", case["job"]["id"])
            expected_due = unknown_since + timedelta(seconds=delay)
            assert job["next_reconcile_at"] == expected_due
            # 대기 시간을 실제로 소비하지 않고 스케줄러의 due 경로를 검증한다.
            u.change("jobs", {"id": job["id"]}, next_reconcile_at=u.timestamp)
            u.change(
                "devices",
                {"id": case["device"]["id"]},
                last_seen_at=u.timestamp,
            )

        reconcile_due(runtime)

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", case["job"]["id"])
            checks = u.rows("pc_commands", job_id=job["id"], action="check")
            check = checks[-1]
            assert job["reconcile_count"] == index + 1
            assert job["next_reconcile_at"] is None
            assert check["status"] == "pending"
            assert check["target"]["original_command_id"] == case["original"]["id"]

            acquired = claim(
                u,
                case["ids"]["author"],
                {"device_id": case["device"]["id"]},
                {"command_id": check["id"]},
                {},
                _test_app(),
            )
            submit_pc_result(
                u,
                case["ids"]["author"],
                {
                    "device_id": case["device"]["id"],
                    "claim_token": acquired["claim_token"],
                    "outcome": "unknown",
                    "files": [],
                },
                {"command_id": check["id"]},
                {},
                _test_app(),
            )
            updated = u.get("jobs", case["job"]["id"])
            next_delay = (
                RECONCILE_DELAYS[index + 1]
                if index + 1 < len(RECONCILE_DELAYS)
                else None
            )
            assert updated["unknown_since"] == unknown_since
            assert updated["next_reconcile_at"] == (
                unknown_since + timedelta(seconds=next_delay)
                if next_delay is not None
                else None
            )

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job"]["id"])
        u.change("jobs", {"id": job["id"]}, next_reconcile_at=u.timestamp)
    reconcile_due(runtime)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job"]["id"])
        checks = u.rows("pc_commands", job_id=job["id"], action="check")
        assert len(checks) == len(RECONCILE_DELAYS) == 3
        assert job["reconcile_count"] == 3
        assert job["next_reconcile_at"] is None


def test_PC_백업_일부성공_재개는_완료파일을_건너뛰고_미완료만_저장한다(
    pc_storage_case,
):
    engine, case = pc_storage_case
    new_contents = {"json": b"approved report json", "manifest": b"signed manifest"}
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        pdf_item = u.get("storage_items", case["item"]["id"])
        u.change(
            "storage_items",
            {"id": pdf_item["id"]},
            status="succeeded",
            external_ref=case["target"]["relative_locator"],
            verified_sha256=case["digest"],
            written_at=u.timestamp,
        )
        verified = {case["ref"]["id"]: (ref_snapshot(u, case["ref"]), case["content"])}
        expected_item_ids = set()
        for role, content in new_contents.items():
            blob_digest = sha256(content).hexdigest()
            blob = u.add(
                "file_blobs",
                sha256=blob_digest,
                size_bytes=len(content),
                object_key=f"fixture/{role}.bin",
                state="available",
            )
            ref = u.add(
                "file_refs",
                blob_id=blob["id"],
                owner_id=case["ids"]["author"],
                kind="backup_package",
                resource_id=case["task"]["id"],
                filename=f"approved.{role}",
                media_type="application/json",
            )
            u.add(
                "storage_items",
                storage_task_id=case["task"]["id"],
                file_ref_id=ref["id"],
                role=role,
                status="pending",
            )
            expected_item_ids.add(
                u.one(
                    "storage_items",
                    storage_task_id=case["task"]["id"],
                    file_ref_id=ref["id"],
                )["id"]
            )
            verified[ref["id"]] = (ref_snapshot(u, ref), content)

        attempt = u.add(
            "job_attempts",
            job_id=case["job"]["id"],
            recovery_round=0,
            attempt_no=1,
            lease_epoch=case["job"]["lease_epoch"],
            started_at=u.timestamp,
        )
        job = {**u.get("jobs", case["job"]["id"]), "attempt_id": attempt["id"]}
        queue_pc(
            u,
            job,
            u.get("storage_tasks", case["task"]["id"]),
            u.get("report_revisions", case["revision_id"]),
            u.get("sources", case["source"]["id"]),
            SimpleNamespace(storage=None, config=_test_config()),
            verified,
        )

        pending_writes = [
            command
            for command in u.rows("pc_commands", job_id=case["job"]["id"])
            if command["action"] == "write" and command["status"] == "pending"
        ]
        queued_items = {
            command["target"]["storage_item_id"] for command in pending_writes
        }
        successful_pdf = u.get("storage_items", pdf_item["id"])
        assert successful_pdf["status"] == "succeeded"
        assert successful_pdf["verified_sha256"] == case["digest"]
        assert u.get("jobs", case["job"]["id"])["status"] == "blocked"

    assert len(pending_writes) == 2
    assert queued_items == expected_item_ids
    assert all(
        command["target"]["relative_locator"].endswith((".json", ".manifest.json"))
        for command in pending_writes
    )


def test_PC_JSON_unknown_대조후_성공한_PDF_JSON은_건너뛰고_manifest만_쓴다(
    pc_storage_case,
):
    engine, case = pc_storage_case
    content_by_role = {
        "json": b"approved report json",
        "manifest": b"signed manifest",
    }
    verified = {}
    items = {}
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        pdf_item = u.get("storage_items", case["item"]["id"])
        pdf_ref = u.get("file_refs", pdf_item["file_ref_id"])
        pdf_target = {
            **case["target"],
            "relative_locator": name_for(case["revision_id"], "pdf"),
            "size_bytes": case["size"],
        }
        u.change("storage_tasks", {"id": case["task"]["id"]}, status="writing")
        u.change("storage_items", {"id": pdf_item["id"]}, status="writing")
        u.change(
            "pc_commands",
            {"id": case["original"]["id"]},
            status="pending",
            target=pdf_target,
            claim_token_digest=None,
            claim_until=None,
        )
        verified[pdf_ref["id"]] = (ref_snapshot(u, pdf_ref), case["content"])
        for role, content in content_by_role.items():
            digest = sha256(content).hexdigest()
            blob = u.add(
                "file_blobs",
                sha256=digest,
                size_bytes=len(content),
                object_key=f"fixture/{role}.bin",
                state="available",
            )
            ref = u.add(
                "file_refs",
                blob_id=blob["id"],
                owner_id=case["ids"]["author"],
                kind="backup_package",
                resource_id=case["task"]["id"],
                filename=f"approved.{role}",
                media_type="application/json",
            )
            item = u.add(
                "storage_items",
                storage_task_id=case["task"]["id"],
                file_ref_id=ref["id"],
                role=role,
                status="pending",
            )
            items[role] = {"item": item, "ref": ref, "digest": digest, "data": content}
            verified[ref["id"]] = (ref_snapshot(u, ref), content)

        attempt = u.add(
            "job_attempts",
            job_id=case["job"]["id"],
            recovery_round=0,
            attempt_no=1,
            lease_epoch=case["job"]["lease_epoch"],
            started_at=u.timestamp,
        )
        job = {**u.get("jobs", case["job"]["id"]), "attempt_id": attempt["id"]}
        queue_pc(
            u,
            job,
            u.get("storage_tasks", case["task"]["id"]),
            u.get("report_revisions", case["revision_id"]),
            u.get("sources", case["source"]["id"]),
            SimpleNamespace(storage=None, config=_test_config()),
            verified,
        )
        initial_writes = {
            command["target"]["storage_item_id"]: command
            for command in u.rows("pc_commands", job_id=job["id"], action="write")
            if command["status"] == "pending"
        }
        assert set(initial_writes) == {
            pdf_item["id"],
            items["json"]["item"]["id"],
            items["manifest"]["item"]["id"],
        }

    def pc_command_result(command_id, outcome, files):
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            acquired = claim(
                u,
                case["ids"]["author"],
                {"device_id": case["device"]["id"]},
                {"command_id": command_id},
                {},
                _test_app(),
            )
            submit_pc_result(
                u,
                case["ids"]["author"],
                {
                    "device_id": case["device"]["id"],
                    "claim_token": acquired["claim_token"],
                    "outcome": outcome,
                    "files": files,
                },
                {"command_id": command_id},
                {},
                _test_app(),
            )

    def matched_file(role):
        return {
            "relative_locator": name_for(case["revision_id"], role),
            "sha256": case["digest"] if role == "pdf" else items[role]["digest"],
            "size_bytes": case["size"] if role == "pdf" else len(items[role]["data"]),
        }

    pdf_command = initial_writes[case["item"]["id"]]
    pc_command_result(pdf_command["id"], "succeeded", [matched_file("pdf")])

    json_item = items["json"]["item"]
    json_command = initial_writes[json_item["id"]]
    pc_command_result(json_command["id"], "unknown", [])

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job"]["id"])
        assert job["status"] == "unknown"
        assert u.get("storage_items", case["item"]["id"])["status"] == "succeeded"
        assert u.get("storage_items", json_item["id"])["status"] == "unknown"
        assert (
            u.get("storage_items", items["manifest"]["item"]["id"])["status"]
            == "pending"
        )
        u.change("jobs", {"id": job["id"]}, next_reconcile_at=u.timestamp)
        u.change("devices", {"id": case["device"]["id"]}, last_seen_at=u.timestamp)

    reconcile_due(_test_runtime(engine))

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        checks = u.rows("pc_commands", job_id=case["job"]["id"], action="check")
        assert len(checks) == 1
        check = checks[0]
        assert check["target"]["original_command_id"] == json_command["id"]
        assert check["target"]["storage_item_id"] == json_item["id"]
        assert check["status"] == "pending"

    pc_command_result(check["id"], "succeeded", [matched_file("json")])

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        pdf_item = u.get("storage_items", case["item"]["id"])
        reconciled_json = u.get("storage_items", json_item["id"])
        manifest_item = u.get("storage_items", items["manifest"]["item"]["id"])
        assert pdf_item["status"] == reconciled_json["status"] == "succeeded"
        assert pdf_item["verified_sha256"] == case["digest"]
        assert reconciled_json["verified_sha256"] == items["json"]["digest"]
        assert manifest_item["status"] == "pending"
        pending_writes = [
            command
            for command in u.rows(
                "pc_commands", job_id=case["job"]["id"], action="write"
            )
            if command["status"] == "pending"
        ]
        assert len(pending_writes) == 1
        assert pending_writes[0]["target"]["storage_item_id"] == manifest_item["id"]
        manifest_command = pending_writes[0]

    pc_command_result(manifest_command["id"], "succeeded", [matched_file("manifest")])

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        items_by_role = {
            item["role"]: item
            for item in u.rows("storage_items", storage_task_id=case["task"]["id"])
        }
        writes = u.rows("pc_commands", job_id=case["job"]["id"], action="write")
        writes_by_role = {
            command["target"]["storage_item_id"]: command for command in writes
        }
        assert len(writes) == len(writes_by_role) == 3
        assert {role: item["status"] for role, item in items_by_role.items()} == {
            "pdf": "succeeded",
            "json": "succeeded",
            "manifest": "succeeded",
        }
        assert {
            role: items_by_role[role]["verified_sha256"] for role in items_by_role
        } == {
            "pdf": case["digest"],
            "json": items["json"]["digest"],
            "manifest": items["manifest"]["digest"],
        }
        assert writes_by_role[case["item"]["id"]]["status"] == "succeeded"
        assert writes_by_role[json_item["id"]]["status"] == "unknown"
        assert writes_by_role[items["manifest"]["item"]["id"]]["status"] == "succeeded"
        assert u.get("storage_tasks", case["task"]["id"])["status"] == "succeeded"
        assert u.get("jobs", case["job"]["id"])["status"] == "succeeded"
