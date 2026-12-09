from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Config
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.service import issue_session
from app.modules.delivery.service import register_approved_storage
from app.modules.lifecycle.signing import ManifestSigner
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.observability import Telemetry
from app.platform.storage.files import LocalStorage, create_ref
from app.workers.engine import execute
from scripts.seed import seed
from tests.fixtures.adapters import TestAdapters as _Adapters


class _StorageMutationAdapter(_Adapters):
    def __init__(self, config, engine, task_id, source_id, alternate_ref, mutation):
        super().__init__(config)
        self.engine = engine
        self.task_id = task_id
        self.source_id = source_id
        self.alternate_ref = alternate_ref
        self.mutation = mutation
        self.allocate_calls = 0
        self.write_calls = 0
        self.injected = False

    def allocate_backup_id(self, integration, folder, name, media, data):
        self.allocate_calls += 1
        external_ref = super().allocate_backup_id(
            integration, folder, name, media, data
        )
        if self.mutation == "source_before_write" and not self.injected:
            with self.engine.begin() as connection:
                u = UnitOfWork(connection)
                u.change(
                    "sources",
                    {"id": self.source_id},
                    locator="changed-folder",
                    updated_at=u.timestamp,
                )
            self.injected = True
        return external_ref

    def write_backup_file(self, integration, folder, name, media, data, target_id=None):
        self.write_calls += 1
        external_ref = super().write_backup_file(
            integration, folder, name, media, data, target_id
        )
        if (
            self.mutation in {"external_ref_after_write", "file_ref_after_write"}
            and not self.injected
        ):
            with self.engine.begin() as connection:
                u = UnitOfWork(connection)
                item = u.one(
                    "storage_items", storage_task_id=self.task_id, status="writing"
                )
                if self.mutation == "external_ref_after_write":
                    u.change(
                        "storage_items",
                        {"id": item["id"]},
                        external_ref="changed-external-reference",
                    )
                else:
                    u.change(
                        "storage_items",
                        {"id": item["id"]},
                        file_ref_id=self.alternate_ref,
                    )
            self.injected = True
        return external_ref


@pytest.fixture
def drive_storage_worker_case(postgres_database_url, tmp_path):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    config = Config(
        _env_file=None,
        app_env="test",
        database_url=postgres_database_url,
        storage_dir=tmp_path / "objects",
        use_test_adapters=True,
        document_index_backend="memory",
        session_secret="test-delivery-storage-secret",
    )
    storage = LocalStorage(config.storage_dir)
    telemetry = Telemetry(config)
    values = {}
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        owner_id = ids["author"]
        integration = u.one("integrations", user_id=owner_id, provider="google")
        workflow_id, report_id, revision_id, request_id, approval_id = (
            str(uuid4()) for _ in range(5)
        )
        u.add("workflows", id=workflow_id, owner_id=owner_id, start_key=str(uuid4()))
        u.add(
            "reports",
            id=report_id,
            workflow_id=workflow_id,
            owner_id=owner_id,
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        revision = u.add(
            "report_revisions",
            id=revision_id,
            owner_id=owner_id,
            workflow_id=workflow_id,
            report_id=report_id,
            version_no=1,
            title="승인된 외부 저장 보고서",
            body={},
            source_refs=[],
            delivery_config={"output_source_ids": []},
            created_by=owner_id,
        )
        u.change("reports", {"id": report_id}, latest_revision_id=revision_id)
        request = u.add(
            "review_requests",
            id=request_id,
            revision_id=revision_id,
            workflow_id=workflow_id,
            reviewer_id=ids["reviewer"],
            status="approved",
            assigned_at=u.timestamp,
            requested_at=u.timestamp,
            config_digest="fixture-config-digest",
        )
        approval = u.add(
            "approvals",
            id=approval_id,
            review_request_id=request["id"],
            revision_id=revision_id,
            approved_at=u.timestamp,
            snapshot={},
            snapshot_sha256="0" * 64,
        )
        source = u.add(
            "sources",
            user_id=owner_id,
            kind="drive",
            purpose="output",
            integration_id=integration["id"],
            device_id=None,
            locator="test-folder",
            status="active",
        )
        package_id = str(uuid4())
        package_refs = {}
        for role, filename, content, media_type in (
            ("pdf", "approved.pdf", b"approved pdf bytes", "application/pdf"),
            ("json", "approved.json", b"approved json bytes", "application/json"),
            ("manifest", "manifest.json", b"signed manifest bytes", "application/json"),
        ):
            ref = create_ref(
                u,
                storage,
                owner_id,
                "backup_package",
                package_id,
                filename,
                media_type,
                content,
            )
            package_refs[role] = ref["id"]
        package = u.add(
            "backup_packages",
            id=package_id,
            revision_id=revision_id,
            owner_id=owner_id,
            pdf_ref_id=package_refs["pdf"],
            json_ref_id=package_refs["json"],
            manifest_ref_id=package_refs["manifest"],
            schema_version="test-v1",
            signature_ref=None,
            package_digest="fixture-package-digest",
        )
        alternate = create_ref(
            u,
            storage,
            owner_id,
            "backup_package",
            package_id,
            "alternate.json",
            "application/json",
            b"changed approved snapshot",
        )
        register_approved_storage(u, approval["id"], revision, source["id"])
        task = u.one("storage_tasks", approval_id=approval["id"])
        job = u.one("jobs", kind="store_backup", target_id=task["id"])
        values.update(
            owner_id=owner_id,
            other_user_id=ids["reviewer"],
            source_id=source["id"],
            task_id=task["id"],
            job_id=job["id"],
            alternate_ref=alternate["id"],
        )
        assert package["id"] == package_id

    yield {
        **values,
        "engine": engine,
        "config": config,
        "storage": storage,
        "telemetry": telemetry,
    }
    telemetry.shutdown()
    engine.dispose()


def _execute_drive_storage(case, mutation=None):
    adapters = _StorageMutationAdapter(
        case["config"],
        case["engine"],
        case["task_id"],
        case["source_id"],
        case["alternate_ref"],
        mutation,
    )
    runtime = SimpleNamespace(
        engine=case["engine"],
        config=case["config"],
        storage=case["storage"],
        adapters=adapters,
        telemetry=case["telemetry"],
    )
    return runtime, adapters, execute(runtime, case["job_id"])


def test_drive_저장_완료는_세_백업파일을_한번씩_기록한다(drive_storage_worker_case):
    case = drive_storage_worker_case
    _, adapters, succeeded = _execute_drive_storage(case)

    assert succeeded
    assert adapters.write_calls == 3
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job_id"])
        task = u.get("storage_tasks", case["task_id"])
        items = u.rows("storage_items", storage_task_id=task["id"])
        attempt = u.one("job_attempts", job_id=job["id"])
        assert job["status"] == "succeeded"
        assert task["status"] == "succeeded"
        assert {item["status"] for item in items} == {"succeeded"}
        assert all(item["verified_sha256"] and item["external_ref"] for item in items)
        assert attempt["effect_started_at"] is not None


def test_drive_저장_전_출처가_변경되면_실제_외부쓰기를_시작하지_않는다(
    drive_storage_worker_case,
):
    case = drive_storage_worker_case
    _, adapters, succeeded = _execute_drive_storage(case, "source_before_write")

    assert not succeeded
    assert adapters.allocate_calls == 1
    assert adapters.write_calls == 0
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job_id"])
        attempt = u.one("job_attempts", job_id=job["id"])
        assert job["status"] == "failed"
        assert job["error_code"] == "INVALID_STATE"
        assert attempt["effect_started_at"] is None


@pytest.mark.parametrize(
    "mutation", ["external_ref_after_write", "file_ref_after_write"]
)
def test_drive_저장_후_외부참조나_승인파일이_바뀌면_unknown으로_두고_재쓰지_않는다(
    drive_storage_worker_case, mutation
):
    case = drive_storage_worker_case
    runtime, adapters, succeeded = _execute_drive_storage(case, mutation)

    assert not succeeded
    assert adapters.write_calls == 1
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job_id"])
        task = u.get("storage_tasks", case["task_id"])
        attempt = u.one("job_attempts", job_id=job["id"])
        assert job["status"] == "unknown"
        assert job["error_code"] == "RESULT_UNKNOWN"
        assert task["status"] == "unknown"
        assert attempt["outcome"] == "unknown"
        assert attempt["effect_started_at"] is not None

    assert not execute(runtime, case["job_id"])
    assert adapters.write_calls == 1


def _fail_before_storage_start(case, monkeypatch, *, legacy):
    from app.workers import engine as worker_engine

    original = worker_engine.ensure_package

    def unavailable(*args, **kwargs):
        options = (
            {}
            if legacy
            else {
                "retryable": True,
                "auto_retry": False,
                "external_result": "not_started",
            }
        )
        raise AppError(
            "INTEGRATION_UNAVAILABLE",
            503,
            "별도 백업 서명 KMS 키 ARN을 설정하세요.",
            **options,
        )

    monkeypatch.setattr(worker_engine, "ensure_package", unavailable)
    runtime, adapters, succeeded = _execute_drive_storage(case)
    monkeypatch.setattr(worker_engine, "ensure_package", original)

    assert not succeeded
    assert adapters.write_calls == 0
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job_id"])
        task = u.get("storage_tasks", case["task_id"])
        attempts = u.rows("job_attempts", job_id=job["id"], live=False)
        assert job["status"] == "failed"
        assert task["status"] == "failed"
        assert job["error_code"] == "INTEGRATION_UNAVAILABLE"
        assert job["error_info"]["message"] == "별도 백업 서명 KMS 키 ARN을 설정하세요."
        assert job["error_info"]["retryable"] is (not legacy)
        assert job["error_info"]["external_result"] == (
            "not_applicable" if legacy else "not_started"
        )
        assert not u.rows("storage_items", storage_task_id=task["id"], live=False)
        assert attempts
        assert any(attempt["lease_epoch"] == job["lease_epoch"] for attempt in attempts)
        assert all(attempt["effect_started_at"] is None for attempt in attempts)
        assert all(
            not attempt["provider_result_ref"] and attempt["outcome"] == "failed"
            for attempt in attempts
        )
    return runtime, adapters


def test_백업서명_설정오류는_명시적_재시도만_허용한다():
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=False,
        backup_signing_key_id="",
    )

    with pytest.raises(AppError) as error:
        ManifestSigner(config).sign({})

    assert error.value.status == 503
    assert error.value.info["code"] == "INTEGRATION_UNAVAILABLE"
    assert error.value.info["retryable"] is True
    assert error.value.info["external_result"] == "not_started"
    assert error.value.auto_retry is False


def test_안전한_과거_서명오류는_GET에서_명시적_재시도를_표시한다(
    drive_storage_worker_case, monkeypatch
):
    from tests.api_contract_checks import assert_success

    case = drive_storage_worker_case
    runtime, _ = _fail_before_storage_start(case, monkeypatch, legacy=True)
    with runtime.engine.begin() as connection:
        session = issue_session(UnitOfWork(connection), case["owner_id"])

    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api) as client:
        client.cookies.set("haejwo_session", session)
        job = assert_success(
            "/jobs/{job_id}",
            "get",
            client.get(f"/api/v1/jobs/{case['job_id']}"),
        )

    assert job["error"]["retryable"] is True
    with runtime.engine.begin() as connection:
        saved = UnitOfWork(connection).get("jobs", case["job_id"])
        assert saved["error_info"]["retryable"] is False


@pytest.mark.parametrize("unsafe_state", ["effect_started", "different_message"])
def test_안전성증거가_없는_과거오류는_GET에서_재시도를_숨긴다(
    drive_storage_worker_case, monkeypatch, unsafe_state
):
    from tests.api_contract_checks import assert_success

    case = drive_storage_worker_case
    runtime, _ = _fail_before_storage_start(case, monkeypatch, legacy=True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job_id"])
        if unsafe_state == "effect_started":
            attempt = u.one("job_attempts", job_id=job["id"])
            u.change(
                "job_attempts", {"id": attempt["id"]}, effect_started_at=u.timestamp
            )
        else:
            u.change(
                "jobs",
                {"id": job["id"]},
                error_info={**job["error_info"], "message": "other failure"},
            )
        session = issue_session(u, case["owner_id"])

    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api) as client:
        client.cookies.set("haejwo_session", session)
        job = assert_success(
            "/jobs/{job_id}",
            "get",
            client.get(f"/api/v1/jobs/{case['job_id']}"),
        )

    assert job["error"]["retryable"] is False


@pytest.mark.parametrize("legacy", [True, False])
def test_서명설정_복구후_동일한_저장작업을_재개한다(
    drive_storage_worker_case, monkeypatch, legacy
):
    from app.use_cases.workflow_flow import retry_job

    case = drive_storage_worker_case
    runtime, adapters = _fail_before_storage_start(case, monkeypatch, legacy=legacy)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        task = u.get("storage_tasks", case["task_id"])
        approval_id = task["approval_id"]
        result = retry_job(
            u,
            case["owner_id"],
            {},
            {"job_id": case["job_id"]},
            {},
            runtime,
        )
        assert result["status"] == "pending"
        assert result["id"] == case["job_id"]

    assert execute(runtime, case["job_id"])
    assert adapters.write_calls == 3

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job_id"])
        task = u.get("storage_tasks", case["task_id"])
        items = u.rows("storage_items", storage_task_id=task["id"])
        assert job["status"] == "succeeded"
        assert task["status"] == "succeeded"
        assert task["approval_id"] == approval_id
        assert u.rows(
            "jobs", kind="store_backup", target_id=task["id"], live=False
        ) == [job]
        assert {item["role"] for item in items} == {"pdf", "json", "manifest"}
        assert {item["status"] for item in items} == {"succeeded"}

    assert not execute(runtime, case["job_id"])
    assert adapters.write_calls == 3


@pytest.mark.parametrize(
    "unsafe_state",
    [
        "different_message",
        "effect_started",
        "provider_result",
        "pc_write",
        "expired_item",
        "no_attempt",
        "unknown",
        "succeeded",
    ],
)
def test_저장미시작을_증명할수없는_과거작업은_재시도하지_않는다(
    drive_storage_worker_case, monkeypatch, unsafe_state
):
    from app.use_cases.workflow_flow import retry_job

    case = drive_storage_worker_case
    runtime, _ = _fail_before_storage_start(case, monkeypatch, legacy=True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job_id"])
        attempts = u.rows("job_attempts", job_id=job["id"], live=False)
        if unsafe_state == "different_message":
            u.change(
                "jobs",
                {"id": job["id"]},
                error_info={**job["error_info"], "message": "other failure"},
            )
        elif unsafe_state == "effect_started":
            u.change(
                "job_attempts",
                {"id": attempts[0]["id"]},
                effect_started_at=u.timestamp,
            )
        elif unsafe_state == "provider_result":
            u.change(
                "job_attempts",
                {"id": attempts[0]["id"]},
                provider_result_ref="provider-result",
            )
        elif unsafe_state == "pc_write":
            u.add(
                "pc_commands",
                owner_id=case["owner_id"],
                job_id=job["id"],
                device_id=None,
                source_id=case["source_id"],
                action="write",
                status="failed",
                command_key=f"test:backup-write:{uuid4()}",
                target={},
            )
        elif unsafe_state == "expired_item":
            task = u.get("storage_tasks", case["task_id"])
            approval = u.get("approvals", task["approval_id"])
            package = u.one("backup_packages", revision_id=approval["revision_id"])
            item = u.add(
                "storage_items",
                storage_task_id=task["id"],
                file_ref_id=package["pdf_ref_id"],
                role="pdf",
                status="pending",
                expires_at=u.timestamp - timedelta(seconds=1),
                access_state="expired",
            )
            assert not u.rows("storage_items", id=item["id"])
            assert u.rows("storage_items", id=item["id"], live=False)
        elif unsafe_state == "no_attempt":
            for attempt in attempts:
                u.remove("job_attempts", id=attempt["id"])
        elif unsafe_state in {"unknown", "succeeded"}:
            status = unsafe_state
            u.change("jobs", {"id": job["id"]}, status=status)

    with runtime.engine.begin() as connection:
        with pytest.raises(AppError) as error:
            retry_job(
                UnitOfWork(connection),
                case["owner_id"],
                {},
                {"job_id": case["job_id"]},
                {},
                runtime,
            )
        assert error.value.status == 409
        assert error.value.info["code"] == "JOB_NOT_RETRYABLE"


def test_다른_사용자는_실패한_저장작업을_재시도할수없다(
    drive_storage_worker_case, monkeypatch
):
    from app.use_cases.workflow_flow import retry_job

    case = drive_storage_worker_case
    runtime, _ = _fail_before_storage_start(case, monkeypatch, legacy=True)

    with runtime.engine.begin() as connection:
        with pytest.raises(AppError) as error:
            retry_job(
                UnitOfWork(connection),
                case["other_user_id"],
                {},
                {"job_id": case["job_id"]},
                {},
                runtime,
            )
        assert error.value.status == 404
        assert error.value.info["code"] == "RESOURCE_NOT_FOUND"
