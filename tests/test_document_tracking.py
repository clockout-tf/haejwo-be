"""중요 원본 추적의 외부 변경 시각과 제한 상태를 검증한다."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import Config
from app.modules.auth.service import SCOPES
from app.modules.document import service as document
from app.modules.document import tracking
from app.modules.document.extraction import txt_extract
from app.modules.workflow.pc import claim as claim_pc_command
from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.google_adapter import GoogleAdapter
from app.platform.storage.files import (
    LocalStorage,
    create_ref,
    grant,
    reserve,
    stage,
)
from app.use_cases.document_flow import list_documents as list_documents_use_case
from app.workers.engine import claim as claim_job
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


@pytest.fixture
def tracking_case(postgres_database_url, tmp_path):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    storage = LocalStorage(tmp_path / "objects")
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        integration = u.one("integrations", user_id=ids["author"], provider="google")
        source = u.add(
            "sources",
            user_id=ids["author"],
            kind="drive",
            purpose="input",
            integration_id=integration["id"],
            device_id=None,
            locator="fixture-folder",
            status="active",
        )
        doc = u.add(
            "documents",
            owner_id=ids["author"],
            source_id=source["id"],
            external_id="fixture-file",
            title="추적 문서",
            latest_version_id=None,
            tracked=True,
            expires_at=u.timestamp + timedelta(days=90),
        )
    yield {
        "engine": engine,
        "ids": ids,
        "storage": storage,
        "source": source,
        "integration": integration,
        "doc": doc,
    }
    engine.dispose()


def _tracking_document(u, case, *, kind="drive", tracked=True):
    if kind == "drive":
        integration = case["integration"]
        device_id = None
    else:
        integration = None
        device = u.add(
            "devices",
            user_id=case["ids"]["author"],
            last_seen_at=u.timestamp,
            revoked_at=None,
        )
        device_id = device["id"]
    source = u.add(
        "sources",
        user_id=case["ids"]["author"],
        kind=kind,
        purpose="input",
        integration_id=integration["id"] if integration else None,
        device_id=device_id,
        locator="fixture-folder" if kind == "drive" else "fixture-pc",
        status="active",
    )
    doc = u.add(
        "documents",
        owner_id=case["ids"]["author"],
        source_id=source["id"],
        external_id="fixture-file.txt",
        title="추적 문서",
        latest_version_id=None,
        tracked=tracked,
        expires_at=u.timestamp + timedelta(days=90),
    )
    return doc, source


def test_drive_원본수집은제공자변경시각을보존한다(monkeypatch):
    adapter = GoogleAdapter(SimpleNamespace())
    metadata = {
        "id": "drive-file",
        "name": "보고서.txt",
        "mimeType": "text/plain",
        "parents": ["input-folder"],
        "capabilities": {"canDownload": True},
        "modifiedTime": "2026-11-30T10:11:12.123Z",
    }

    def request(_integration, _method, _url, *, params):
        if params.get("alt") == "media":
            return SimpleNamespace(content="원본 내용".encode())
        return SimpleNamespace(json=lambda: metadata)

    monkeypatch.setattr(adapter, "_request", request)

    data, name, media, modified_at = adapter.collect({}, "input-folder", "drive-file")

    assert data == "원본 내용".encode()
    assert name == "보고서.txt"
    assert media == "text/plain"
    assert modified_at == datetime(
        2026, 11, 30, 10, 11, 12, 123000, tzinfo=timezone.utc
    )


def test_소유자에게현재연동제한과마지막성공시각을반환한다(tracking_case):
    case = tracking_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        last_success = u.timestamp - timedelta(minutes=5)
        u.change(
            "documents",
            {"id": case["doc"]["id"]},
            last_successful_check_at=last_success,
        )
        u.change(
            "integrations",
            {"id": case["integration"]["id"]},
            status="disconnected",
        )

        result = document.list_documents(
            u, case["ids"]["author"], {}, {}, {}, _test_app()
        )

        assert result["items"][0]["tracking_reason"] == "integration_disconnected"
        assert (
            result["items"][0]["last_successful_check_at"] == last_success.isoformat()
        )


def test_추적을꺼도마지막성공시각은보존하고제한사유만숨긴다(tracking_case):
    case = tracking_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        last_success = u.timestamp - timedelta(minutes=5)
        u.change(
            "documents",
            {"id": case["doc"]["id"]},
            last_successful_check_at=last_success,
        )

        result = document.track(
            u,
            case["ids"]["author"],
            {"tracked": False},
            {"document_id": case["doc"]["id"]},
            {},
            _test_app(),
        )

        assert result["tracking_reason"] is None
        assert result["last_successful_check_at"] == last_success.isoformat()
        assert (
            u.get("documents", case["doc"]["id"])["last_successful_check_at"]
            == last_success
        )


def test_문서접근권한이있는공유사용자에게추적정보를노출하지않는다(
    tracking_case,
):
    case = tracking_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        owner, reviewer = case["ids"]["author"], case["ids"]["reviewer"]
        workflow = u.add("workflows", owner_id=owner, start_key=str(uuid4()))
        u.add(
            "review_assignments",
            workflow_id=workflow["id"],
            reviewer_id=reviewer,
            assigned_by=owner,
            assigned_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=30),
        )
        version_id = str(uuid4())
        ref = create_ref(
            u,
            case["storage"],
            owner,
            "source",
            version_id,
            "source.txt",
            "text/plain",
            b"shared source",
        )
        version = u.add(
            "document_versions",
            id=version_id,
            owner_id=owner,
            document_id=case["doc"]["id"],
            version_no=1,
            parent_version_id=None,
            source_version_ref=None,
            file_ref_id=ref["id"],
            extraction_version=None,
            extracted_text="shared source",
            extraction_metadata={},
            source_modified_at=None,
        )
        u.change(
            "documents",
            {"id": case["doc"]["id"]},
            latest_version_id=version["id"],
            last_successful_check_at=u.timestamp,
        )
        grant(u, ref, reviewer, f"review:{workflow['id']}")

        result = list_documents_use_case(u, reviewer, {}, {}, {}, _test_app())

        assert result["items"][0]["tracking_reason"] is None
        assert result["items"][0]["last_successful_check_at"] is None


@pytest.mark.parametrize(
    ("error_code", "expected"),
    [
        ("SOURCE_ACCESS_FAILED", "permission_required"),
        ("OAUTH_SCOPE_REQUIRED", "permission_required"),
        ("RESULT_UNKNOWN", "cannot_verify"),
    ],
)
def test_추적검사오류를문서상태로반환한다(tracking_case, error_code, expected):
    case = tracking_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        job = register_job(
            u,
            "track_document",
            case["doc"]["id"],
            case["ids"]["author"],
            effect_key=f"test:{uuid4()}",
        )
        u.change("jobs", {"id": job["id"]}, status="failed", error_code=error_code)

        result = document.list_documents(
            u, case["ids"]["author"], {}, {}, {}, _test_app()
        )

        assert result["items"][0]["tracking_reason"] == expected


def test_다중Google연동은문서에연결된연동으로상태를판정한다(tracking_case):
    case = tracking_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        linked = u.add(
            "integrations",
            user_id=case["ids"]["author"],
            provider="google",
            account_ref="another-google-account",
            granted_scopes=[SCOPES["drive_read"]],
            encrypted_credentials={},
            status="active",
        )
        u.change(
            "sources",
            {"id": case["source"]["id"]},
            integration_id=linked["id"],
        )

        result = document.list_documents(
            u, case["ids"]["author"], {}, {}, {}, _test_app()
        )

        assert result["items"][0]["tracking_reason"] is None


def test_활성Google연동에읽기범위가없으면권한부족으로표시한다(tracking_case):
    case = tracking_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "integrations",
            {"id": case["integration"]["id"]},
            granted_scopes=["openid", "email", "profile"],
        )

        result = document.list_documents(
            u, case["ids"]["author"], {}, {}, {}, _test_app()
        )

        assert result["items"][0]["tracking_reason"] == "permission_required"


def test_문서연동이끊기면대체Google연동이있어도연동해제로표시한다(tracking_case):
    case = tracking_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "integrations",
            user_id=case["ids"]["author"],
            provider="google",
            account_ref="alternate-google-account",
            granted_scopes=[SCOPES["drive_read"]],
            encrypted_credentials={},
            status="active",
        )
        u.change(
            "integrations",
            {"id": case["integration"]["id"]},
            status="disconnected",
            encrypted_credentials={},
            granted_scopes=[],
        )

        result = document.list_documents(
            u, case["ids"]["author"], {}, {}, {}, _test_app()
        )

        assert result["items"][0]["tracking_reason"] == "integration_disconnected"


def test_활성PC가90초간확인되지않으면추적제한을표시한다(tracking_case):
    case = tracking_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        doc, source = _tracking_document(u, case, kind="pc")
        device = u.get("devices", source["device_id"])
        u.change(
            "devices",
            {"id": device["id"]},
            last_seen_at=u.timestamp - timedelta(seconds=90),
        )

        result = document.list_documents(
            u, case["ids"]["author"], {}, {}, {}, _test_app()
        )
        row = next(item for item in result["items"] if item["id"] == doc["id"])

        assert row["tracking_reason"] == "pc_offline"


def test_접근권한이폐기된PC는연결대기가아니라권한제한으로표시한다(tracking_case):
    case = tracking_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        doc, source = _tracking_document(u, case, kind="pc")
        u.change(
            "devices",
            {"id": source["device_id"]},
            revoked_at=u.timestamp,
        )

        result = document.list_documents(
            u, case["ids"]["author"], {}, {}, {}, _test_app()
        )
        row = next(item for item in result["items"] if item["id"] == doc["id"])
        assert row["tracking_reason"] == "permission_required"


def test_Drive_성공은동일내용이어도성공시각을갱신하고재전달은거절한다(
    tracking_case,
):
    case = tracking_case
    adapter = SimpleNamespace(
        collect=None,
        extract=lambda data, *_: txt_extract(data),
    )
    runtime = SimpleNamespace(
        engine=case["engine"],
        adapters=adapter,
        storage=case["storage"],
        config=_test_config(),
    )
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        linked = u.add(
            "integrations",
            user_id=case["ids"]["author"],
            provider="google",
            account_ref="tracking-test-account",
            granted_scopes=[SCOPES["drive_read"]],
            encrypted_credentials={},
            status="active",
        )
        u.change(
            "sources",
            {"id": case["source"]["id"]},
            integration_id=linked["id"],
        )

        def collect(integration, *_):
            assert integration["id"] == linked["id"]
            return (
                b"tracked source",
                "source.txt",
                "text/plain",
                datetime(2026, 11, 30, tzinfo=timezone.utc),
            )

        adapter.collect = collect
        job = register_job(
            u,
            "track_document",
            case["doc"]["id"],
            case["ids"]["author"],
            effect_key=f"drive-success:{uuid4()}",
        )
    claimed = claim_job(runtime, job["id"], "tracking-test")

    tracking.execute(runtime, claimed)

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        saved_at = u.get("documents", case["doc"]["id"])["last_successful_check_at"]
        assert saved_at is not None
        assert u.get("jobs", job["id"])["status"] == "succeeded"
        assert len(u.rows("document_versions", document_id=case["doc"]["id"])) == 1

    with pytest.raises(Exception):
        tracking.execute(runtime, claimed)
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        assert (
            u.get("documents", case["doc"]["id"])["last_successful_check_at"]
            == saved_at
        )


def test_Drive_원본이수집도중교체되면지연된결과를반영하지않는다(tracking_case):
    from threading import Event, Thread

    case = tracking_case
    entered, release = Event(), Event()
    outcomes = []

    def collect(*_):
        entered.set()
        assert release.wait(10)
        return b"stale content", "source.txt", "text/plain", None

    adapter = SimpleNamespace(
        collect=collect,
        extract=lambda data, *_: txt_extract(data),
    )
    runtime = SimpleNamespace(
        engine=case["engine"],
        adapters=adapter,
        storage=case["storage"],
        config=_test_config(),
    )
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        job = register_job(
            u,
            "track_document",
            case["doc"]["id"],
            case["ids"]["author"],
            effect_key=f"drive-late:{uuid4()}",
        )
    claimed = claim_job(runtime, job["id"], "tracking-test")

    def execute():
        try:
            tracking.execute(runtime, claimed)
        except Exception as error:
            outcomes.append(error)

    thread = Thread(target=execute)
    thread.start()
    assert entered.wait(10)
    with case["engine"].begin() as connection:
        UnitOfWork(connection).change(
            "documents", {"id": case["doc"]["id"]}, external_id="replacement"
        )
    release.set()
    thread.join(15)

    assert not thread.is_alive()
    assert outcomes
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("documents", case["doc"]["id"])["last_successful_check_at"] is None
        assert not u.rows("document_versions", document_id=case["doc"]["id"])


def test_PC_실제명령결과확정에서만성공시각을기록한다(tracking_case):
    from app.use_cases.pc_flow import perform_read
    from app.use_cases.pc_flow import result as submit_pc_result

    case = tracking_case
    content = b"pc tracked source"
    runtime = SimpleNamespace(
        engine=case["engine"],
        storage=case["storage"],
        adapters=SimpleNamespace(extract=lambda data, *_: txt_extract(data)),
        config=_test_config(),
    )
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        doc, source = _tracking_document(u, case, kind="pc")
        job = register_job(
            u,
            "track_document",
            doc["id"],
            case["ids"]["author"],
            effect_key=f"pc-track:{uuid4()}",
        )
    claimed_job = claim_job(runtime, job["id"], "tracking-test")
    tracking.execute(runtime, claimed_job)

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("documents", doc["id"])["last_successful_check_at"] is None
        command = u.one("pc_commands", job_id=job["id"], action="read")
        claim = claim_pc_command(
            u,
            case["ids"]["author"],
            {"device_id": source["device_id"]},
            {"command_id": command["id"]},
            {},
            _test_app(),
        )
        token = claim["claim_token"]
        upload = reserve(
            u,
            case["ids"]["author"],
            {
                "purpose": "pc_result",
                "size_bytes": len(content),
                "sha256": None,
                "filename": "pc.txt",
                "media_type": "text/plain",
                "target_id": command["id"],
            },
            f"pc-upload:{uuid4()}",
        )
        stage(u, case["ids"]["author"], upload["id"], content, case["storage"])
        upload = u.get("upload_reservations", upload["id"])
        upload_id = upload["id"]
        command_id = command["id"]
        device_id = source["device_id"]
        body = {
            "device_id": device_id,
            "claim_token": token,
            "outcome": "succeeded",
            "upload_ids": [upload_id],
            "files": [
                {
                    "relative_locator": doc["external_id"],
                    "sha256": upload["sha256"],
                    "size_bytes": upload["actual_bytes"],
                    "modified_at": "2026-11-30T10:00:00Z",
                }
            ],
        }
        prepared = perform_read(runtime, upload)

    with case["engine"].begin() as connection:
        submit_pc_result(
            UnitOfWork(connection),
            case["ids"]["author"],
            body,
            {"command_id": command_id},
            {},
            runtime,
            prepared=prepared,
        )
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        success_at = u.get("documents", doc["id"])["last_successful_check_at"]
        assert success_at is not None
        assert u.get("jobs", job["id"])["status"] == "succeeded"
        assert len(u.rows("document_versions", document_id=doc["id"])) == 1

        with pytest.raises(Exception):
            submit_pc_result(
                u,
                case["ids"]["author"],
                body,
                {"command_id": command_id},
                {},
                runtime,
                prepared=prepared,
            )
        assert u.get("documents", doc["id"])["last_successful_check_at"] == success_at


def test_PC_실패결과는마지막성공시각을유지하고권한제한을표시한다(tracking_case):
    from app.use_cases.pc_flow import result as submit_pc_result

    case = tracking_case
    runtime = SimpleNamespace(
        engine=case["engine"], storage=case["storage"], config=_test_config()
    )
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        doc, source = _tracking_document(u, case, kind="pc")
        old_success = u.timestamp - timedelta(minutes=1)
        u.change("documents", {"id": doc["id"]}, last_successful_check_at=old_success)
        job = register_job(
            u,
            "track_document",
            doc["id"],
            case["ids"]["author"],
            effect_key=f"pc-track-failure:{uuid4()}",
        )
    claimed_job = claim_job(runtime, job["id"], "tracking-test")
    tracking.execute(runtime, claimed_job)

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        command = u.one("pc_commands", job_id=job["id"], action="read")
        claim = claim_pc_command(
            u,
            case["ids"]["author"],
            {"device_id": source["device_id"]},
            {"command_id": command["id"]},
            {},
            _test_app(),
        )
        token = claim["claim_token"]
        command_id = command["id"]
        device_id = source["device_id"]

    with case["engine"].begin() as connection:
        submit_pc_result(
            UnitOfWork(connection),
            case["ids"]["author"],
            {
                "device_id": device_id,
                "claim_token": token,
                "outcome": "failed",
                "error_code": "PC_PERMISSION_REVOKED",
                "files": [],
            },
            {"command_id": command_id},
            {},
            runtime,
        )

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        current_doc = u.get("documents", doc["id"])
        assert current_doc["last_successful_check_at"] == old_success
        assert u.get("jobs", job["id"])["status"] == "failed"
        result = document.list_documents(
            u, case["ids"]["author"], {}, {}, {}, _test_app()
        )
        row = next(item for item in result["items"] if item["id"] == doc["id"])
        assert row["tracking_reason"] == "permission_required"
        assert row["last_successful_check_at"] == old_success.isoformat()
