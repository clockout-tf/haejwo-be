"""PostgreSQL과 실제 테스트 파일 저장소로 보존 만료와 삭제 복구를 검증한다."""

from datetime import timedelta
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Config
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.delivery import service as delivery
from app.modules.document.service import download
from app.modules.report.service import audience, revision_access
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.observability import Telemetry
from app.platform.storage.files import (
    LocalStorage,
    create_ref,
    file_access,
    read_ref,
    read_snapshot,
    ref_snapshot,
)
from app.workers.engine import execute, recover
from tests.api_contract_checks import assert_error, assert_success
from tests.fixtures.adapters import TestAdapters as _Adapters
from tests.fixtures.adapters import TestDocumentIndex as _DocumentIndex


@pytest.fixture
def retention_runtime(postgres_database_url, tmp_path):
    config = Config(
        _env_file=None,
        app_env="test",
        database_url=postgres_database_url,
        storage_dir=tmp_path / "objects",
        use_test_adapters=True,
        document_index_backend="memory",
        session_secret="test-retention-session-secret",
        cookie_secure=False,
        origin="http://testserver",
    )
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    runtime = SimpleNamespace(
        engine=engine,
        config=config,
        storage=LocalStorage(config.storage_dir),
        adapters=_Adapters(config),
        search=_DocumentIndex(),
        telemetry=Telemetry(config),
    )
    try:
        yield runtime
    finally:
        runtime.telemetry.shutdown()
        engine.dispose()


def _user(u):
    return u.add(
        "users",
        google_sub=str(uuid4()),
        email=f"{uuid4()}@example.test",
        display_name="보존 테스트 사용자",
        status="active",
        state_version=1,
    )


def _expire_ref(u, ref):
    created = u.timestamp - timedelta(days=90, seconds=1)
    u.change(
        "file_refs",
        {"id": ref["id"]},
        created_at=created,
        expires_at=created + timedelta(days=90),
    )


def test_공유_파일의_만료된_참조만_차단하고_마지막_참조까지_바이트를_보존한다(
    retention_runtime,
):
    runtime = retention_runtime
    content = b"same bytes, independent retention"
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        first, second = _user(u), _user(u)
        expired = create_ref(
            u,
            runtime.storage,
            first["id"],
            "source",
            str(uuid4()),
            "first.txt",
            "text/plain",
            content,
        )
        live = create_ref(
            u,
            runtime.storage,
            second["id"],
            "source",
            str(uuid4()),
            "second.txt",
            "text/plain",
            content,
        )
        assert expired["blob_id"] == live["blob_id"]
        snapshot = ref_snapshot(u, expired)
        verified = {expired["id"]: (snapshot, read_snapshot(runtime.storage, snapshot))}
        _expire_ref(u, expired)

    # A read prepared before expiry cannot bypass the current access check.
    with runtime.engine.begin() as conn:
        with pytest.raises(AppError) as error:
            download(
                UnitOfWork(conn),
                first["id"],
                {},
                {"file_ref_id": expired["id"]},
                {},
                runtime,
                verified=verified,
            )
        assert error.value.status == 404

    recover(runtime)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        assert u.one("file_refs", id=expired["id"], live=False) is None
        assert (
            read_ref(u, runtime.storage, file_access(u, second["id"], live["id"]))
            == content
        )
        blob = u.get("file_blobs", live["blob_id"])
        assert runtime.storage.read(blob["object_key"]) == content
        _expire_ref(u, live)

    recover(runtime)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        assert u.one("file_refs", id=live["id"], live=False) is None
        assert u.one("file_blobs", id=live["blob_id"], live=False) is None
    assert not (runtime.storage.root / blob["object_key"]).exists()


def test_파일_삭제가_일부_실패하면_재시작_후_남은_파일만_삭제한다(
    retention_runtime, monkeypatch, caplog
):
    runtime = retention_runtime
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        owner = _user(u)
        first = create_ref(
            u,
            runtime.storage,
            owner["id"],
            "source",
            str(uuid4()),
            "first.txt",
            "text/plain",
            b"first expired file",
        )
        second = create_ref(
            u,
            runtime.storage,
            owner["id"],
            "source",
            str(uuid4()),
            "second.txt",
            "text/plain",
            b"second expired file",
        )
        first_blob = u.get("file_blobs", first["blob_id"])
        second_blob = u.get("file_blobs", second["blob_id"])
        _expire_ref(u, first)
        _expire_ref(u, second)

    delete = runtime.storage.delete
    calls = []

    def fail_first_once(key):
        calls.append(key)
        if key == first_blob["object_key"]:
            raise OSError("injected storage failure")
        delete(key)

    monkeypatch.setattr(runtime.storage, "delete", fail_first_once)
    recover(runtime)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        pending = u.one("file_blobs", id=first["blob_id"], live=False)
        assert pending["state"] == "purge_pending"
        assert u.one("file_blobs", id=second["blob_id"], live=False) is None
        with pytest.raises(AppError) as error:
            file_access(u, owner["id"], first["id"])
        assert error.value.status == 404
    assert "object purge pending" in caplog.text
    assert (runtime.storage.root / first_blob["object_key"]).exists()
    assert not (runtime.storage.root / second_blob["object_key"]).exists()

    # Reopen the same database and object directory through new instances.
    restarted_engine = create_engine(runtime.config.database_url)
    restarted_storage = LocalStorage(runtime.storage.root)
    restarted = SimpleNamespace(
        engine=restarted_engine,
        config=runtime.config,
        storage=restarted_storage,
        adapters=_Adapters(runtime.config),
        search=_DocumentIndex(),
    )
    assert restarted.engine is not runtime.engine
    assert restarted.storage is not runtime.storage
    restarted_delete = restarted_storage.delete

    def record_restart_delete(key):
        calls.append(key)
        restarted_delete(key)

    monkeypatch.setattr(restarted_storage, "delete", record_restart_delete)
    try:
        with restarted_engine.begin() as conn:
            u = UnitOfWork(conn)
            assert u.one("file_blobs", id=first["blob_id"], live=False)["state"] == (
                "purge_pending"
            )
        recover(restarted)
        with restarted_engine.begin() as conn:
            u = UnitOfWork(conn)
            assert u.one("file_blobs", id=first["blob_id"], live=False) is None
            assert u.one("file_blobs", id=second["blob_id"], live=False) is None
        assert not (restarted_storage.root / first_blob["object_key"]).exists()
        assert calls.count(first_blob["object_key"]) == 2
        assert calls.count(second_blob["object_key"]) == 1
    finally:
        restarted_engine.dispose()


def test_부모_문서가_만료돼도_독립_기간이_남은_버전과_파일은_보존한다(
    retention_runtime,
):
    runtime = retention_runtime
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        owner = _user(u)
        doc = u.add(
            "documents", owner_id=owner["id"], title="만료된 부모 문서", tracked=False
        )
        version_id = str(uuid4())
        ref = create_ref(
            u,
            runtime.storage,
            owner["id"],
            "source",
            version_id,
            "live.txt",
            "text/plain",
            b"still retained",
        )
        version = u.add(
            "document_versions",
            id=version_id,
            owner_id=owner["id"],
            document_id=doc["id"],
            version_no=1,
            file_ref_id=ref["id"],
            extracted_text="still retained",
            extraction_metadata={},
        )
        u.change("documents", {"id": doc["id"]}, latest_version_id=version_id)
        u.change(
            "documents",
            {"id": doc["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )

    recover(runtime)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        parent = u.one("documents", id=doc["id"], live=False)
        assert parent["access_state"] == "purged"
        assert parent["title"] is None
        assert (
            u.get("document_versions", version_id)["extracted_text"] == "still retained"
        )
        assert (
            read_ref(u, runtime.storage, file_access(u, owner["id"], ref["id"]))
            == b"still retained"
        )
        u.change("document_versions", {"id": version["id"]}, expires_at=u.timestamp)
        u.change("file_refs", {"id": ref["id"]}, expires_at=u.timestamp)

    recover(runtime)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        assert u.one("document_versions", id=version_id, live=False) is None
        assert u.one("documents", id=doc["id"], live=False) is None


def test_최신_보고서가_만료돼도_이전_버전을_자동으로_최신으로_지정하지_않는다(
    retention_runtime,
):
    runtime = retention_runtime
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        owner = _user(u)
        workflow = u.add("workflows", owner_id=owner["id"], start_key=str(uuid4()))
        report = u.add(
            "reports",
            workflow_id=workflow["id"],
            owner_id=owner["id"],
            known_max_version=2,
            state_version=2,
        )
        common = {
            "owner_id": owner["id"],
            "workflow_id": workflow["id"],
            "report_id": report["id"],
            "title": "보고서",
            "body": {"sections": []},
            "source_refs": [],
            "delivery_config": {},
        }
        previous = u.add("report_revisions", version_no=1, **common)
        latest = u.add("report_revisions", version_no=2, **common)
        u.change("reports", {"id": report["id"]}, latest_revision_id=latest["id"])
        u.change(
            "report_revisions",
            {"id": latest["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )

    recover(runtime)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        assert u.get("reports", report["id"])["latest_revision_id"] is None
        assert revision_access(u, previous["id"], owner["id"])["version_no"] == 1
        with pytest.raises(AppError) as error:
            revision_access(u, latest["id"], owner["id"])
        assert error.value.status == 404


def test_업무_만료는_보존기한이_남은_보고서와_출력_파일을_삭제하지_않는다(
    retention_runtime,
):
    runtime = retention_runtime
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        owner = _user(u)
        workflow = u.add("workflows", owner_id=owner["id"], start_key=str(uuid4()))
        run = u.add(
            "workflow_runs",
            workflow_id=workflow["id"],
            owner_id=owner["id"],
            kind="manual",
            status="editing",
            settings_snapshot={},
            period_start=u.timestamp,
            period_end=u.timestamp + timedelta(days=1),
            state_version=1,
        )
        u.add(
            "active_slots",
            owner_id=owner["id"],
            run_id=run["id"],
            acquired_at=u.timestamp,
        )
        report = u.add(
            "reports",
            workflow_id=workflow["id"],
            owner_id=owner["id"],
            known_max_version=1,
            state_version=1,
        )
        revision = u.add(
            "report_revisions",
            owner_id=owner["id"],
            workflow_id=workflow["id"],
            report_id=report["id"],
            run_id=run["id"],
            version_no=1,
            title="보존된 보고서",
            body={"sections": []},
            source_refs=[],
            delivery_config={},
        )
        u.change("reports", {"id": report["id"]}, latest_revision_id=revision["id"])
        output_id = str(uuid4())
        ref = create_ref(
            u,
            runtime.storage,
            owner["id"],
            "report_pdf",
            output_id,
            "output.pdf",
            "application/pdf",
            b"retained output",
        )
        u.add(
            "report_outputs",
            id=output_id,
            revision_id=revision["id"],
            audience_key="all",
            config_digest="fixture",
            output_format="pdf",
            author_name="작성자",
            file_ref_id=ref["id"],
        )
        reviewer = _user(u)
        review = u.add(
            "review_requests",
            revision_id=revision["id"],
            workflow_id=workflow["id"],
            reviewer_id=reviewer["id"],
            status="approved",
            assigned_at=u.timestamp,
            requested_at=u.timestamp,
            config_digest="fixture",
        )
        approval = u.add(
            "approvals",
            review_request_id=review["id"],
            revision_id=revision["id"],
            reviewer_id=reviewer["id"],
            approved_at=u.timestamp,
            snapshot={},
            snapshot_sha256="0" * 64,
        )
        attachment_data = b"expired approval attachment"
        attachment = create_ref(
            u,
            runtime.storage,
            owner["id"],
            "source",
            str(uuid4()),
            "attachment.txt",
            "text/plain",
            attachment_data,
        )
        approval_file = u.add(
            "approval_files",
            approval_id=approval["id"],
            file_ref_id=attachment["id"],
            audience_key="all",
            role="attachment",
            frozen_sha256=sha256(attachment_data).hexdigest(),
            frozen_size=len(attachment_data),
        )
        _expire_ref(u, attachment)
        u.change("workflow_runs", {"id": run["id"]}, expires_at=u.timestamp)

    recover(runtime)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        assert u.one("workflow_runs", id=run["id"], live=False) is None
        assert u.one("active_slots", owner_id=owner["id"]) is None
        assert u.get("reports", report["id"])["latest_revision_id"] == revision["id"]
        assert revision_access(u, revision["id"], owner["id"])["run_id"] is None
        assert u.get("report_outputs", output_id)["file_ref_id"] == ref["id"]
        assert u.get("approvals", approval["id"])["revision_id"] == revision["id"]
        assert u.get("approval_files", approval_file["id"])["file_ref_id"] is None
        with pytest.raises(AppError) as error:
            file_access(u, owner["id"], attachment["id"])
        assert error.value.status == 404
        assert (
            read_ref(u, runtime.storage, file_access(u, owner["id"], ref["id"]))
            == b"retained output"
        )


def test_첨부_만료후_수신자는_보고서만_조회하고_대기중_발송은_차단된다(
    retention_runtime,
):
    runtime = retention_runtime
    attachment_bytes = b"private expired attachment"
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        owner, reviewer, first, second = (_user(u) for _ in range(4))
        integration = u.add(
            "integrations",
            user_id=owner["id"],
            provider="google",
            account_ref=str(uuid4()),
            granted_scopes=["gmail_send"],
            encrypted_credentials={"fixture": True},
            status="active",
            expires_at=None,
        )
        workflow = u.add("workflows", owner_id=owner["id"], start_key=str(uuid4()))
        report = u.add(
            "reports",
            workflow_id=workflow["id"],
            owner_id=owner["id"],
            known_max_version=1,
            state_version=1,
        )
        doc = u.add("documents", owner_id=owner["id"], title="첨부 문서", tracked=False)
        source_version_id = str(uuid4())
        attachment = create_ref(
            u,
            runtime.storage,
            owner["id"],
            "source",
            source_version_id,
            "attachment.txt",
            "text/plain",
            attachment_bytes,
        )
        u.add(
            "document_versions",
            id=source_version_id,
            owner_id=owner["id"],
            document_id=doc["id"],
            version_no=1,
            file_ref_id=attachment["id"],
            extracted_text="첨부 문서",
            extraction_metadata={},
        )
        recipients = [
            {
                "email": user["email"],
                "address_kind": "to",
                "recipient_role": "recipient",
                "required_recipient": True,
                "attachment_ref_ids": [attachment["id"]],
            }
            for user in (first, second)
        ]
        config = {"recipients": recipients, "attachment_ref_ids": [attachment["id"]]}
        revision = u.add(
            "report_revisions",
            owner_id=owner["id"],
            workflow_id=workflow["id"],
            report_id=report["id"],
            version_no=1,
            title="승인 보고서",
            body={"sections": [], "followups": []},
            source_refs=[],
            delivery_config=config,
        )
        u.change("reports", {"id": report["id"]}, latest_revision_id=revision["id"])
        review = u.add(
            "review_requests",
            revision_id=revision["id"],
            workflow_id=workflow["id"],
            reviewer_id=reviewer["id"],
            status="approved",
            assigned_at=u.timestamp,
            requested_at=u.timestamp,
            config_digest="fixture",
        )
        approval = u.add(
            "approvals",
            review_request_id=review["id"],
            revision_id=revision["id"],
            reviewer_id=reviewer["id"],
            approved_at=u.timestamp,
            snapshot={"body": {"followups": []}, "delivery_config": config},
            snapshot_sha256="0" * 64,
        )
        for recipient in recipients:
            key = audience(recipient)
            output_id = str(uuid4())
            pdf = create_ref(
                u,
                runtime.storage,
                owner["id"],
                "recipient_pdf",
                output_id,
                "report.pdf",
                "application/pdf",
                b"approved recipient pdf",
            )
            output = u.add(
                "report_outputs",
                id=output_id,
                revision_id=revision["id"],
                audience_key=key,
                config_digest="fixture",
                output_format="pdf",
                author_name="작성자",
                file_ref_id=pdf["id"],
            )
            for role, ref, data, extra in (
                ("pdf", pdf, b"approved recipient pdf", {"output_id": output["id"]}),
                (
                    "attachment",
                    attachment,
                    attachment_bytes,
                    {"source_version_id": source_version_id},
                ),
            ):
                u.add(
                    "approval_files",
                    approval_id=approval["id"],
                    file_ref_id=ref["id"],
                    audience_key=key,
                    role=role,
                    frozen_sha256=sha256(data).hexdigest(),
                    frozen_size=len(data),
                    **extra,
                )
            delivery.register_approved_delivery(
                u, approval["id"], revision, recipient, key, integration["id"]
            )
        first_message = u.one(
            "delivery_messages",
            approval_id=approval["id"],
            audience_key=audience(recipients[0]),
        )
        second_message = u.one(
            "delivery_messages",
            approval_id=approval["id"],
            audience_key=audience(recipients[1]),
        )
        first_job = u.one("jobs", kind="send_message", target_id=first_message["id"])
        second_job = u.one("jobs", kind="send_message", target_id=second_message["id"])
        token = issue_session(u, first["id"])
        other_token = issue_session(u, second["id"])

    assert execute(runtime, first_job["id"]) is True
    mail_path = runtime.adapters.root / f"{first_message['id']}.eml"
    email = BytesParser(policy=policy.default).parsebytes(mail_path.read_bytes())
    assert attachment_bytes in [
        part.get_payload(decode=True) for part in email.iter_attachments()
    ]
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        recipient = u.one("delivery_recipients", message_id=first_message["id"])
        assert recipient["user_id_at_delivery"] == first["id"]

    app = create_app(runtime.config)
    app.state.runtime = runtime
    client = TestClient(app)
    client.cookies.set("haejwo_session", other_token)
    recipient_path = f"/api/v1/received-reports/{recipient['id']}"
    other_reports = assert_success(
        "/received-reports", "get", client.get("/api/v1/received-reports")
    )
    assert recipient["id"] not in {
        item["recipient_id"] for item in other_reports["items"]
    }
    assert_error(client.get(recipient_path), 404, "RESOURCE_NOT_FOUND")
    for action in ("view", "confirm"):
        assert_error(
            client.post(
                recipient_path + "/" + action,
                json={},
                headers={
                    "Origin": runtime.config.origin,
                    "X-CSRF-Token": csrf(runtime.config.session_secret, other_token),
                    "Idempotency-Key": str(uuid4()),
                },
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
    client.cookies.set("haejwo_session", token)
    own_reports = assert_success(
        "/received-reports", "get", client.get("/api/v1/received-reports")
    )
    assert recipient["id"] in {item["recipient_id"] for item in own_reports["items"]}
    before = client.get(f"/api/v1/received-reports/{recipient['id']}")
    assert before.status_code == 200, before.text
    assert [item["id"] for item in before.json()["data"]["permitted_attachments"]] == [
        attachment["id"]
    ]
    headers = {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, token),
        "Idempotency-Key": str(uuid4()),
    }
    view = client.post(
        f"/api/v1/received-reports/{recipient['id']}/view", json={}, headers=headers
    )
    receipt = assert_success("/received-reports/{recipient_id}/view", "post", view)
    assert receipt["viewed_at"] is not None
    assert receipt["confirmed_at"] is None
    view_conflict = client.post(
        f"/api/v1/received-reports/{recipient['id']}/view",
        params={"conflict_probe": "different-request"},
        json={},
        headers=headers,
    )
    assert_error(view_conflict, 409, "IDEMPOTENCY_CONFLICT")
    headers["Idempotency-Key"] = str(uuid4())
    confirmation = client.post(
        f"/api/v1/received-reports/{recipient['id']}/confirm", json={}, headers=headers
    )
    receipt = assert_success(
        "/received-reports/{recipient_id}/confirm", "post", confirmation
    )
    confirm_conflict = client.post(
        f"/api/v1/received-reports/{recipient['id']}/confirm",
        params={"conflict_probe": "different-request"},
        json={},
        headers=headers,
    )
    assert_error(confirm_conflict, 409, "IDEMPOTENCY_CONFLICT")
    assert receipt["confirmed_at"] is not None
    before_download = client.get(f"/api/v1/files/{attachment['id']}")
    assert before_download.status_code == 200
    assert before_download.content == attachment_bytes
    with runtime.engine.begin() as conn:
        _expire_ref(UnitOfWork(conn), attachment)

    response = client.get(f"/api/v1/received-reports/{recipient['id']}")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["permitted_attachments"] == []
    assert response.json()["data"]["pdf"] is not None
    expired_download = client.get(f"/api/v1/files/{attachment['id']}")
    assert expired_download.status_code == 404
    assert expired_download.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

    recover(runtime)
    response = client.get(f"/api/v1/received-reports/{recipient['id']}")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["permitted_attachments"] == []
    assert response.json()["data"]["pdf"] is not None
    assert execute(runtime, second_job["id"]) is False
    assert not (runtime.adapters.root / f"{second_message['id']}.eml").exists()
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        assert u.get("jobs", second_job["id"])["error_code"] == "ATTACHMENT_UNAVAILABLE"
        assert u.get("delivery_messages", second_message["id"])["status"] != "accepted"
