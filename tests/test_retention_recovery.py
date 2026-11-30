"""PostgreSQL과 실제 테스트 파일 저장소로 보존 만료와 삭제 복구를 검증한다."""

from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.document.service import download
from app.modules.report.service import revision_access
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import (
    LocalStorage,
    create_ref,
    file_access,
    read_ref,
    read_snapshot,
    ref_snapshot,
)
from app.workers.engine import recover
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
    )
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    runtime = SimpleNamespace(
        engine=engine,
        config=config,
        storage=LocalStorage(config.storage_dir),
        adapters=_Adapters(config),
        search=_DocumentIndex(),
    )
    try:
        yield runtime
    finally:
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
    fail = True

    def fail_first_once(key):
        calls.append(key)
        if key == first_blob["object_key"] and fail:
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

    # A fresh runtime represents a restarted worker, using the same DB and store.
    fail = False
    restarted = SimpleNamespace(**vars(runtime))
    recover(restarted)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        assert u.one("file_blobs", id=first["blob_id"], live=False) is None
        assert u.one("file_blobs", id=second["blob_id"], live=False) is None
    assert not (runtime.storage.root / first_blob["object_key"]).exists()
    assert calls.count(second_blob["object_key"]) == 1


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
