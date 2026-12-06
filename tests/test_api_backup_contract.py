"""백업 준비·재등록·보존 선택의 HTTP 계약을 검증한다."""

from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import read_ref
from app.workers.engine import execute
from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ("tests.test_report_edit_conflicts",)


def test_백업을_준비하고_재등록하며_확인된_PDF만_보존한다(review_http_case):
    runtime, seeded, _, _, _ = review_http_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        outsider_id = str(uuid4())
        unit_of_work.add(
            "users",
            id=outsider_id,
            google_sub=f"backup-contract-{outsider_id}",
            email=f"{outsider_id}@example.test",
            display_name="다른 사용자",
            status="active",
            state_version=0,
        )
        owner = issue_session(unit_of_work, seeded["owner_id"])
        outsider = issue_session(unit_of_work, outsider_id)
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", outsider)
        denied = client.post(
            f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
            json={},
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, outsider),
                "Idempotency-Key": str(uuid4()),
            },
        )
        assert_error(denied, 404, "RESOURCE_NOT_FOUND")
        client.cookies.set("haejwo_session", owner)
        backup = client.post(
            f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
            json={},
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
                "Idempotency-Key": str(uuid4()),
            },
        )
        job = assert_success(
            "/report-revisions/{revision_id}/backups", "post", backup, 202
        )
        assert job["status"] == "pending"
        assert execute(runtime, job["job_id"]) is True
        packages = assert_success(
            "/report-revisions/{revision_id}/backups",
            "get",
            client.get(f"/api/v1/report-revisions/{seeded['revision_id']}/backups"),
        )
        assert len(packages["items"]) == 1
        package = packages["items"][0]
        assert package["pdf"] and package["json_file"] and package["manifest"]
        detail = client.get(f"/api/v1/backups/{package['id']}")
        assert assert_success("/backups/{backup_id}", "get", detail) == package
        client.cookies.set("haejwo_session", outsider)
        assert_error(
            client.get(f"/api/v1/backups/{package['id']}"), 404, "RESOURCE_NOT_FOUND"
        )
        client.cookies.set("haejwo_session", owner)

        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            files = {
                key: read_ref(
                    unit_of_work,
                    runtime.storage,
                    unit_of_work.get("file_refs", package[key]["id"]),
                )
                for key in ("pdf", "json_file", "manifest")
            }
        uploads = {}
        for key, content in files.items():
            headers = {
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
                "Idempotency-Key": str(uuid4()),
            }
            reservation = client.post(
                "/api/v1/uploads",
                json={
                    "purpose": "backup",
                    "filename": f"{key}.bin",
                    "media_type": "application/octet-stream",
                    "size_bytes": len(content),
                },
                headers=headers,
            )
            upload = assert_success("/uploads", "post", reservation, 201)
            headers["Idempotency-Key"] = str(uuid4())
            headers["Content-Type"] = "application/octet-stream"
            staged = client.put(
                f"/api/v1/uploads/{upload['id']}/content",
                content=content,
                headers=headers,
            )
            assert_success("/uploads/{upload_id}/content", "put", staged)
            uploads[key] = upload["id"]
        import_body = {
            "pdf_upload_id": uploads["pdf"],
            "json_upload_id": uploads["json_file"],
            "manifest_upload_id": uploads["manifest"],
        }
        client.cookies.set("haejwo_session", outsider)
        denied = client.post(
            "/api/v1/backups/imports",
            json=import_body,
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, outsider),
                "Idempotency-Key": str(uuid4()),
            },
        )
        assert_error(denied, 404, "RESOURCE_NOT_FOUND")
        client.cookies.set("haejwo_session", owner)
        assert_error(
            client.post(
                "/api/v1/backups/imports",
                json={key: uploads["pdf"] for key in import_body},
                headers={
                    "Origin": runtime.config.origin,
                    "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
                    "Idempotency-Key": str(uuid4()),
                },
            ),
            422,
            "BACKUP_INVALID",
        )
        imported = client.post(
            "/api/v1/backups/imports",
            json=import_body,
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
                "Idempotency-Key": str(uuid4()),
            },
        )
        restored = assert_success("/backups/imports", "post", imported)
        assert restored["status"] == "registered"
        assert restored["revision_id"] == seeded["revision_id"]

        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            device = unit_of_work.add(
                "devices",
                user_id=seeded["owner_id"],
                last_seen_at=unit_of_work.timestamp,
            )
            source = unit_of_work.add(
                "sources",
                user_id=seeded["owner_id"],
                kind="pc",
                purpose="output",
                device_id=device["id"],
                locator="test-folder",
                status="active",
            )
        headers = {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
            "Idempotency-Key": str(uuid4()),
        }
        client.cookies.set("haejwo_session", outsider)
        denied = client.post(
            "/api/v1/backup-checks",
            json={"revision_id": seeded["revision_id"], "source_ids": [source["id"]]},
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, outsider),
                "Idempotency-Key": str(uuid4()),
            },
        )
        assert_error(denied, 404, "RESOURCE_NOT_FOUND")
        client.cookies.set("haejwo_session", owner)
        with runtime.engine.begin() as connection:
            UnitOfWork(connection).change(
                "sources", {"id": source["id"]}, status="disconnected"
            )
        assert_error(
            client.post(
                "/api/v1/backup-checks",
                json={
                    "revision_id": seeded["revision_id"],
                    "source_ids": [source["id"]],
                },
                headers={**headers, "Idempotency-Key": str(uuid4())},
            ),
            409,
            "INVALID_STATE",
        )
        with runtime.engine.begin() as connection:
            UnitOfWork(connection).change(
                "sources", {"id": source["id"]}, status="active"
            )
        checked = client.post(
            "/api/v1/backup-checks",
            json={"revision_id": seeded["revision_id"], "source_ids": [source["id"]]},
            headers=headers,
        )
        assert (
            assert_success("/backup-checks", "post", checked, 202)["status"]
            == "pending"
        )
        preserve_path = (
            f"/api/v1/report-revisions/{seeded['revision_id']}/backup-preservation"
        )
        choice = {"choice": "pdf_only", "confirmed": True}
        headers["Idempotency-Key"] = str(uuid4())
        unverified = client.post(preserve_path, json=choice, headers=headers)
        assert_error(unverified, 422, "BACKUP_INVALID")
        # 외부 백업이 검증된 이후를 DB 시험 자료로 구성한다.
        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            unit_of_work.add(
                "backup_checks",
                package_id=package["id"],
                owner_id=seeded["owner_id"],
                source_id=source["id"],
                document_id=seeded["report_id"],
                revision_id=seeded["revision_id"],
                pdf_presence="present",
                byte_match="match",
                json_presence="missing",
                manifest_presence="missing",
                integrity="verified",
                restorability="unrestorable",
                checked_at=unit_of_work.timestamp,
            )
        headers["Idempotency-Key"] = str(uuid4())
        preserved = client.post(preserve_path, json=choice, headers=headers)
        assert (
            assert_success(
                "/report-revisions/{revision_id}/backup-preservation", "post", preserved
            )["choice"]
            == "pdf_only"
        )
