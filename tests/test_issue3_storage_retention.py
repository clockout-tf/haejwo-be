"""Verify account withdrawal preserves another owner's shared file blob."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import sqlalchemy as sa

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.lifecycle import deletion
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import LocalStorage, create_ref, file_access, read_ref
from app.workers.engine import recover
from tests.fixtures.adapters import TestAdapters as _Adapters
from tests.fixtures.adapters import TestDocumentIndex as _DocumentIndex


def _user(u, email: str) -> dict:
    return u.add(
        "users",
        google_sub=str(uuid4()),
        email=email,
        display_name="회귀 테스트 사용자",
        status="active",
        state_version=1,
    )


def _document(u, owner_id: str, title: str) -> tuple[dict, dict]:
    document = u.add(
        "documents",
        owner_id=owner_id,
        source_id=None,
        external_id=None,
        title=title,
        latest_version_id=None,
        tracked=False,
    )
    version = u.add(
        "document_versions",
        owner_id=owner_id,
        document_id=document["id"],
        version_no=1,
        parent_version_id=None,
        source_version_ref=None,
        file_ref_id=None,
        extraction_version="test-v1",
        extracted_text="독립 문서 본문",
        extraction_metadata={},
        source_modified_at=None,
    )
    u.change("documents", {"id": document["id"]}, latest_version_id=version["id"])
    return document, version


def test_drive_해제와_탈퇴의_경합후_다른사용자의_공유파일과_독립문서가_보존된다(
    postgres_database_url, tmp_path: Path, monkeypatch
):
    engine = sa.create_engine(postgres_database_url, hide_parameters=True)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "objects")
    config = Config(
        app_env="test",
        database_url=postgres_database_url,
        storage_dir=tmp_path / "runtime-objects",
        use_test_adapters=True,
        document_index_backend="memory",
    )
    runtime = SimpleNamespace(
        engine=engine,
        config=config,
        storage=storage,
        adapters=_Adapters(config),
        search=_DocumentIndex(),
    )
    try:
        original = b"shared content: independent owner's document\n"
        with engine.begin() as conn:
            u = UnitOfWork(conn)
            withdrawing = _user(u, "withdrawing@example.test")
            survivor = _user(u, "survivor@example.test")
            integration = u.add(
                "integrations",
                user_id=withdrawing["id"],
                provider="google",
                account_ref="drive-account-test",
                granted_scopes=["https://www.googleapis.com/auth/drive.readonly"],
                encrypted_credentials={"test": "synthetic"},
                status="active",
                expires_at=None,
            )
            _, withdrawing_version = _document(u, withdrawing["id"], "탈퇴 사용자 문서")
            survivor_document, survivor_version = _document(
                u, survivor["id"], "생존 사용자 독립 문서"
            )
            withdrawing_ref = create_ref(
                u,
                storage,
                withdrawing["id"],
                "document_version",
                withdrawing_version["id"],
                "shared.txt",
                "text/plain",
                original,
            )
            survivor_ref = create_ref(
                u,
                storage,
                survivor["id"],
                "document_version",
                survivor_version["id"],
                "shared.txt",
                "text/plain",
                original,
            )
            u.change(
                "document_versions",
                {"id": withdrawing_version["id"]},
                file_ref_id=withdrawing_ref["id"],
            )
            u.change(
                "document_versions",
                {"id": survivor_version["id"]},
                file_ref_id=survivor_ref["id"],
            )
            assert withdrawing_ref["blob_id"] == survivor_ref["blob_id"]

            preview = deletion.preview(
                u,
                withdrawing["id"],
                {
                    "target_kind": "account",
                    "target_id": withdrawing["id"],
                    "scope": "account",
                },
                {},
                {},
                runtime,
            )
        # Hold Drive's update transaction while withdrawal reaches the same
        # user's lock. PostgreSQL must serialize the lifecycle writes.
        disconnect_written = Event()
        allow_disconnect_commit = Event()
        withdrawal_locking_user = Event()
        original_get = UnitOfWork.get

        def signal_withdrawal_user_lock(u, name, id, *, lock=False):
            if name == "users" and id == withdrawing["id"] and lock:
                withdrawal_locking_user.set()
            return original_get(u, name, id, lock=lock)

        monkeypatch.setattr(UnitOfWork, "get", signal_withdrawal_user_lock)

        def confirm_withdrawal():
            backend_pid = None
            try:
                with engine.begin() as conn:
                    backend_pid = conn.execute(
                        sa.text("SELECT pg_backend_pid()")
                    ).scalar_one()
                    result = deletion.confirm(
                        UnitOfWork(conn),
                        withdrawing["id"],
                        {
                            "confirmed": True,
                            "remember_scope": False,
                            "impact_digest": preview["impact_digest"],
                        },
                        {"deletion_id": preview["id"]},
                        {},
                        runtime,
                    )
                    return backend_pid, "confirmed", result
            except AppError as error:
                return backend_pid, error.info["code"], None

        def disconnect_drive():
            backend_pid = None
            try:
                with engine.begin() as conn:
                    backend_pid = conn.execute(
                        sa.text("SELECT pg_backend_pid()")
                    ).scalar_one()
                    result = deletion.disconnect(
                        UnitOfWork(conn),
                        withdrawing["id"],
                        {"delete_collected_data": False},
                        {"integration_id": integration["id"]},
                        {},
                        runtime,
                    )
                    disconnect_written.set()
                    if not allow_disconnect_commit.wait(timeout=10):
                        raise TimeoutError(
                            "Drive 해제 트랜잭션 완료 신호를 받지 못했습니다."
                        )
                    return backend_pid, "disconnected", result
            except AppError as error:
                return backend_pid, error.info["code"], None
            finally:
                # Wake the coordinator even if the operation failed before
                # it reached the commit hold.
                disconnect_written.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            disconnect_future = pool.submit(disconnect_drive)
            try:
                assert disconnect_written.wait(timeout=10)
                withdrawal_future = pool.submit(confirm_withdrawal)
                try:
                    assert withdrawal_locking_user.wait(timeout=10)
                finally:
                    allow_disconnect_commit.set()
                disconnect_result = disconnect_future.result(timeout=20)
                withdrawal_result = withdrawal_future.result(timeout=20)
            finally:
                allow_disconnect_commit.set()
        assert withdrawal_result[0] != disconnect_result[0]
        assert withdrawal_result[1] in {"confirmed", "DELETE_IMPACT_CHANGED"}
        assert disconnect_result[1] == "disconnected"

        # If the concurrent write invalidated the original confirmation,
        # recompute the impact from committed state and confirm that version.
        if withdrawal_result[1] != "confirmed":
            with engine.begin() as conn:
                u = UnitOfWork(conn)
                refreshed = deletion.preview(
                    u,
                    withdrawing["id"],
                    {
                        "target_kind": "account",
                        "target_id": withdrawing["id"],
                        "scope": "account",
                    },
                    {},
                    {},
                    runtime,
                )
            with engine.begin() as conn:
                deletion.confirm(
                    UnitOfWork(conn),
                    withdrawing["id"],
                    {
                        "confirmed": True,
                        "remember_scope": False,
                        "impact_digest": refreshed["impact_digest"],
                    },
                    {"deletion_id": refreshed["id"]},
                    {},
                    runtime,
                )
        recover(runtime)

        with engine.begin() as conn:
            u = UnitOfWork(conn)
            assert u.one("users", id=withdrawing["id"], live=False) is None
            assert u.one("documents", id=survivor_document["id"], live=False)
            assert u.one("document_versions", id=survivor_version["id"], live=False)
            survivor_ref = file_access(u, survivor["id"], survivor_ref["id"])
            assert read_ref(u, storage, survivor_ref) == original
            assert (
                sha256(read_ref(u, storage, survivor_ref)).hexdigest()
                == sha256(original).hexdigest()
            )
            assert (
                storage.read(u.get("file_blobs", survivor_ref["blob_id"])["object_key"])
                == original
            )
    finally:
        runtime.engine.dispose()
        engine.dispose()
