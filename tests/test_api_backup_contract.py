"""백업 준비·재등록·보존 선택의 HTTP 계약을 검증한다."""

import json
from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.lifecycle import deletion
from app.modules.settings.service import initialize
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import read_ref
from app.use_cases import review_flow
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


def test_삭제된_승인보고서를_백업으로_복원한다(review_http_case):
    runtime, seeded, outputs, _, post = review_http_case
    recipient_email = seeded["config"]["recipients"][0]["email"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        recipient = u.add(
            "users",
            google_sub=str(uuid4()),
            email=recipient_email,
            display_name="백업 테스트 수신자",
            status="active",
            state_version=0,
        )
        initialize(u, recipient["id"])
        recipient_token = issue_session(u, recipient["id"])
        owner_token = issue_session(u, seeded["owner_id"])
        summary = review_flow.request_review(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "output_ids": [output["id"] for output in outputs],
            },
            {"report_id": seeded["report_id"]},
            {},
            runtime,
        )

    approved = post(
        "reviewer",
        f"/api/v1/review-requests/{summary['id']}/approve",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_config_digest": summary["config_digest"],
        },
        str(uuid4()),
    )
    assert approved.status_code == 201, approved.json()
    approval = approved.json()["data"]
    [message_id] = approval["delivery_message_ids"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        send_job = u.one("jobs", kind="send_message", target_id=message_id)
    assert execute(runtime, send_job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        old = u.one("delivery_recipients", message_id=message_id)
        assert old["user_id_at_delivery"] == recipient["id"]
        assert old["membership_fixed_at"] is not None
        assert u.one("receipts", recipient_id=old["id"]) is not None
        message = u.get("delivery_messages", message_id)
        assert message["status"] == "accepted"
        old_pdf = u.one(
            "approval_files",
            approval_id=approval["id"],
            audience_key=message["audience_key"],
            role="pdf",
        )

    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api) as client:
        client.cookies.set("haejwo_session", recipient_token)
        received = assert_success(
            "/received-reports", "get", client.get("/api/v1/received-reports")
        )
        assert {item["recipient_id"] for item in received["items"]} == {old["id"]}
        assert client.get(f"/api/v1/received-reports/{old['id']}").status_code == 200
        assert client.get(f"/api/v1/files/{old_pdf['file_ref_id']}").status_code == 200

        client.cookies.set("haejwo_session", owner_token)
        backup_response = client.post(
            f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
            json={},
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, owner_token),
                "Idempotency-Key": str(uuid4()),
            },
        )
        backup_job = assert_success(
            "/report-revisions/{revision_id}/backups", "post", backup_response, 202
        )
        assert execute(runtime, backup_job["job_id"])
        packages = assert_success(
            "/report-revisions/{revision_id}/backups",
            "get",
            client.get(f"/api/v1/report-revisions/{seeded['revision_id']}/backups"),
        )
        [package] = packages["items"]
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            files = {
                key: read_ref(
                    u,
                    runtime.storage,
                    u.get("file_refs", package[key]["id"]),
                )
                for key in ("pdf", "json_file", "manifest")
            }

        backup_data = json.loads(files["json_file"])
        assert backup_data["workflow_id"] == seeded["workflow_id"]
        with runtime.engine.begin() as connection:
            original_template_id = UnitOfWork(connection).get(
                "report_revisions", seeded["revision_id"]
            )["template_id"]
        assert backup_data["template_id"] == original_template_id
        assert backup_data["revision_id"] == seeded["revision_id"]
        assert backup_data["report_id"] == seeded["report_id"]

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            original = u.get("report_revisions", seeded["revision_id"])
            original_body = original["body"]
            original_title = original["title"]
            original_version = original["version_no"]
            original_workflow_id = original["workflow_id"]
            preview = deletion.preview(
                u,
                seeded["owner_id"],
                {
                    "target_kind": "report",
                    "target_id": seeded["report_id"],
                    "scope": "include_derived",
                },
                {},
                {},
                runtime,
            )
            deletion.confirm(
                u,
                seeded["owner_id"],
                {
                    "confirmed": True,
                    "impact_digest": preview["impact_digest"],
                    "remember_scope": False,
                },
                {"deletion_id": preview["id"]},
                {},
                runtime,
            )
            purge_job = u.one("jobs", kind="purge_data", target_id=preview["id"])
        assert execute(runtime, purge_job["id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert (
                u.one("report_revisions", id=seeded["revision_id"], live=False) is None
            )

        client.cookies.set("haejwo_session", recipient_token)
        assert client.get(f"/api/v1/received-reports/{old['id']}").status_code == 404
        assert client.get(f"/api/v1/files/{old_pdf['file_ref_id']}").status_code == 404

        uploads = {}
        for key, content in files.items():
            headers = {
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, owner_token),
                "Idempotency-Key": str(uuid4()),
            }
            client.cookies.set("haejwo_session", owner_token)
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

        imported = client.post(
            "/api/v1/backups/imports",
            json={
                "pdf_upload_id": uploads["pdf"],
                "json_upload_id": uploads["json_file"],
                "manifest_upload_id": uploads["manifest"],
            },
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, owner_token),
                "Idempotency-Key": str(uuid4()),
            },
        )
        restored_backup = assert_success("/backups/imports", "post", imported)
        assert restored_backup["status"] == "registered"
        assert restored_backup["report_id"] == seeded["report_id"]
        assert restored_backup["revision_id"] == seeded["revision_id"]

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            revision = u.get("report_revisions", seeded["revision_id"])
            assert revision["owner_id"] == seeded["owner_id"]
            assert revision["report_id"] == seeded["report_id"]
            assert revision["workflow_id"] == original_workflow_id
            assert revision["title"] == original_title
            assert revision["body"] == original_body
            assert revision["version_no"] == original_version
            assert revision["model_meta"]["restored_backup"]
            assert revision["delivery_config"]["recipients"] == []
            assert revision["delivery_config"]["attachment_ref_ids"] == []
            assert revision["delivery_config"]["output_source_ids"] == []
            assert not u.rows("approvals", revision_id=seeded["revision_id"])
            assert u.get("reports", seeded["report_id"])["latest_revision_id"] is None

        client.cookies.set("haejwo_session", recipient_token)
        assert client.get(f"/api/v1/received-reports/{old['id']}").status_code == 404
        assert client.get(f"/api/v1/files/{old_pdf['file_ref_id']}").status_code == 404

        client.cookies.set("haejwo_session", owner_token)
        restored = client.post(
            f"/api/v1/reports/{seeded['report_id']}/restore",
            json={
                "source_version_id": seeded["revision_id"],
                "expected_latest_id": None,
            },
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, owner_token),
                "Idempotency-Key": str(uuid4()),
            },
        )
        assert restored.status_code == 201, restored.json()
        new_revision = restored.json()["data"]
        assert new_revision["id"] != seeded["revision_id"]
        assert new_revision["version_no"] > original_version

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            restored_revision = u.get("report_revisions", new_revision["id"])
            assert restored_revision["restored_from_id"] == seeded["revision_id"]
            assert restored_revision["owner_id"] == seeded["owner_id"]
            assert restored_revision["report_id"] == seeded["report_id"]
            assert not u.rows("approvals", revision_id=new_revision["id"])
            assert (
                u.get("reports", seeded["report_id"])["latest_revision_id"]
                == new_revision["id"]
            )
        assert client.get(f"/api/v1/received-reports/{old['id']}").status_code == 404
        assert client.get(f"/api/v1/files/{old_pdf['file_ref_id']}").status_code == 404
