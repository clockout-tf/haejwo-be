"""업로드 예약과 바이트 전송의 HTTP 계약 및 소유권을 검증한다."""

from hashlib import sha256
from uuid import uuid4

from fastapi.testclient import TestClient

from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import MAX_QUOTA, create_ref
from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ("tests.test_security_boundaries",)


def test_업로드_무결성과_소유권을_확인하고_예약을_해제한다(clients):
    app, runtime, ids = clients
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        sessions = {
            role: issue_session(unit_of_work, ids[role])
            for role in ("author", "outsider")
        }
        existing_usage = unit_of_work.one("storage_usage", owner_id=ids["author"])
        reserved_before = existing_usage["reserved_bytes"] if existing_usage else 0
    content = b"backup fixture"
    reservation = {
        "purpose": "backup",
        "filename": "backup.json",
        "media_type": "application/json",
        "size_bytes": len(content),
        "sha256": sha256(content).hexdigest(),
    }

    def headers(session):
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, session),
            "Idempotency-Key": str(uuid4()),
        }

    with TestClient(app) as client:
        client.cookies.set("haejwo_session", sessions["author"])
        for size in (0, 50_000_001):
            denied = client.post(
                "/api/v1/uploads",
                json={**reservation, "size_bytes": size},
                headers=headers(sessions["author"]),
            )
            assert_error(denied, 413, "FILE_SIZE_LIMIT")
        with runtime.engine.begin() as connection:
            usage = UnitOfWork(connection).one("storage_usage", owner_id=ids["author"])
            assert (usage["reserved_bytes"] if usage else 0) == reserved_before
        response = client.post(
            "/api/v1/uploads", json=reservation, headers=headers(sessions["author"])
        )
        upload = assert_success("/uploads", "post", response, 201)
        path = f"/api/v1/uploads/{upload['id']}"
        assert upload["status"] == "reserved"

        client.cookies.set("haejwo_session", sessions["outsider"])
        denied = client.delete(path, headers=headers(sessions["outsider"]))
        assert_error(denied, 404, "RESOURCE_NOT_FOUND")

        client.cookies.set("haejwo_session", sessions["author"])
        content_headers = {
            **headers(sessions["author"]),
            "Content-Type": "application/octet-stream",
        }
        bad = client.put(
            path + "/content", content=b"x" * len(content), headers=content_headers
        )
        assert_error(bad, 422, "INVALID_CONTENT")

        content_headers["Idempotency-Key"] = str(uuid4())
        response = client.put(
            path + "/content", content=content, headers=content_headers
        )
        staged = assert_success("/uploads/{upload_id}/content", "put", response, 200)
        assert staged["status"] == "staged"
        assert staged["sha256"] == reservation["sha256"]
        response = client.delete(path, headers=headers(sessions["author"]))
        assert_success("/uploads/{upload_id}", "delete", response, 200)
        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            assert (
                unit_of_work.get("upload_reservations", upload["id"])["status"]
                == "released"
            )
            usage = unit_of_work.one("storage_usage", owner_id=ids["author"])
            assert usage["reserved_bytes"] == reserved_before
        reserved = client.post(
            "/api/v1/uploads", json=reservation, headers=headers(sessions["author"])
        )
        committed_upload = assert_success("/uploads", "post", reserved, 201)
        committed_path = f"/api/v1/uploads/{committed_upload['id']}"
        assert_success(
            "/uploads/{upload_id}/content",
            "put",
            client.put(
                committed_path + "/content",
                content=content,
                headers={
                    **headers(sessions["author"]),
                    "Content-Type": "application/octet-stream",
                },
            ),
        )
        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            staged_upload = unit_of_work.get(
                "upload_reservations", committed_upload["id"]
            )
            create_ref(
                unit_of_work,
                runtime.storage,
                ids["author"],
                "backup",
                str(uuid4()),
                reservation["filename"],
                reservation["media_type"],
                content,
                reservation=staged_upload,
            )
        assert_error(
            client.delete(committed_path, headers=headers(sessions["author"])),
            409,
            "INVALID_STATE",
        )
        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            usage = unit_of_work.one("storage_usage", owner_id=ids["author"])
            remaining = MAX_QUOTA - usage["used_bytes"]
            unit_of_work.change(
                "storage_usage", {"owner_id": ids["author"]}, reserved_bytes=remaining
            )
        denied = client.post(
            "/api/v1/uploads", json=reservation, headers=headers(sessions["author"])
        )
        assert_error(denied, 413, "STORAGE_QUOTA_EXCEEDED")
        with runtime.engine.begin() as connection:
            usage = UnitOfWork(connection).one("storage_usage", owner_id=ids["author"])
            assert usage["reserved_bytes"] == remaining
