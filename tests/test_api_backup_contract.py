"""백업 준비·재등록·보존 선택의 HTTP 계약을 검증한다."""

import base64
import json
from hashlib import sha256
from uuid import uuid4

import boto3
import pytest
from botocore.stub import Stubber
from fastapi.testclient import TestClient

from app.core.contracts import digest
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.lifecycle import deletion
from app.modules.lifecycle.signing import KMS_ALGORITHM, ManifestSigner
from app.modules.settings.service import initialize
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import read_ref
from app.use_cases import review_flow
from app.workers.engine import execute
from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ("tests.test_report_edit_conflicts",)


def _headers(runtime, token, *, key=None):
    return {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, token),
        "Idempotency-Key": key or str(uuid4()),
    }


def _upload_backup_files(client, runtime, token, files):
    client.cookies.set("haejwo_session", token)
    uploads = {}
    for key, content in files.items():
        headers = _headers(runtime, token)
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
    return uploads


def _import_backup(client, runtime, token, files, **choices):
    uploads = _upload_backup_files(client, runtime, token, files)
    return client.post(
        "/api/v1/backups/imports",
        json={
            "pdf_upload_id": uploads["pdf"],
            "json_upload_id": uploads["json_file"],
            "manifest_upload_id": uploads["manifest"],
            **choices,
        },
        headers=_headers(runtime, token),
    )


def _prepare_backup_files(client, runtime, revision_id, token):
    client.cookies.set("haejwo_session", token)
    response = client.post(
        f"/api/v1/report-revisions/{revision_id}/backups",
        json={},
        headers=_headers(runtime, token),
    )
    job = assert_success(
        "/report-revisions/{revision_id}/backups", "post", response, 202
    )
    assert execute(runtime, job["job_id"])
    packages = assert_success(
        "/report-revisions/{revision_id}/backups",
        "get",
        client.get(f"/api/v1/report-revisions/{revision_id}/backups"),
    )
    [package] = packages["items"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        return {
            key: read_ref(
                u,
                runtime.storage,
                u.get("file_refs", package[key]["id"]),
            )
            for key in ("pdf", "json_file", "manifest")
        }


def _resign_backup(runtime, files, data, *, owner_id=None):
    json_file = json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
    envelope = json.loads(files["manifest"])
    facts = envelope["manifest"]
    facts["revision_id"] = data["revision_id"]
    facts["json_sha256"] = sha256(json_file).hexdigest()
    if owner_id:
        facts["owner_id"] = owner_id
    manifest, signature = ManifestSigner(runtime.config).sign(facts)
    return {
        **files,
        "json_file": json_file,
        "manifest": json.dumps(
            {"manifest": manifest, "signature": signature},
            sort_keys=True,
        ).encode(),
    }


def _purge_report(runtime, actor, report_id):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        preview = deletion.preview(
            u,
            actor,
            {
                "target_kind": "report",
                "target_id": report_id,
                "scope": "include_derived",
            },
            {},
            {},
            runtime,
        )
        deletion.confirm(
            u,
            actor,
            {
                "confirmed": True,
                "impact_digest": preview["impact_digest"],
                "remember_scope": False,
            },
            {"deletion_id": preview["id"]},
            {},
            runtime,
        )
        job = u.one("jobs", kind="purge_data", target_id=preview["id"])
    assert execute(runtime, job["id"])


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
        backup_key = str(uuid4())
        backup_headers = {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
            "Idempotency-Key": backup_key,
        }
        backup = client.post(
            f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
            json={},
            headers=backup_headers,
        )
        job = assert_success(
            "/report-revisions/{revision_id}/backups", "post", backup, 202
        )
        backup_conflict = client.post(
            f"/api/v1/report-revisions/{seeded['revision_id']}/backups",
            params={"conflict_probe": "different-request"},
            json={},
            headers=backup_headers,
        )
        assert_error(backup_conflict, 409, "IDEMPOTENCY_CONFLICT")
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

        files = _prepare_backup_files(
            client, runtime, seeded["revision_id"], owner_token
        )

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
        _purge_report(runtime, seeded["owner_id"], seeded["report_id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert (
                u.one("report_revisions", id=seeded["revision_id"], live=False) is None
            )

        client.cookies.set("haejwo_session", recipient_token)
        assert client.get(f"/api/v1/received-reports/{old['id']}").status_code == 404
        assert client.get(f"/api/v1/files/{old_pdf['file_ref_id']}").status_code == 404

        imported = _import_backup(client, runtime, owner_token, files)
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
            headers=_headers(runtime, owner_token),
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
        client.cookies.set("haejwo_session", recipient_token)
        assert client.get(f"/api/v1/received-reports/{old['id']}").status_code == 404
        assert client.get(f"/api/v1/files/{old_pdf['file_ref_id']}").status_code == 404


def test_백업가져오기_실패업로드는_만료정리에서_용량과_임시객체를_반환한다(
    review_http_case,
):
    from datetime import timedelta

    from app.modules.lifecycle.maintenance import expire_temporary
    from app.platform.storage.files import purge_staged_objects

    runtime, seeded, _, _, _ = review_http_case
    with runtime.engine.begin() as connection:
        owner_token = issue_session(UnitOfWork(connection), seeded["owner_id"])
    app = create_app(runtime.config)
    app.state.runtime = runtime

    with TestClient(app) as client:
        files = _prepare_backup_files(
            client, runtime, seeded["revision_id"], owner_token
        )
        envelope = json.loads(files["manifest"])
        envelope["signature"] = "0" * 64
        files["manifest"] = json.dumps(envelope, sort_keys=True).encode()

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            reserved_before = u.one("storage_usage", owner_id=seeded["owner_id"])[
                "reserved_bytes"
            ]

        uploads = _upload_backup_files(client, runtime, owner_token, files)
        upload_ids = list(uploads.values())
        import_body = {
            "pdf_upload_id": uploads["pdf"],
            "json_upload_id": uploads["json_file"],
            "manifest_upload_id": uploads["manifest"],
        }
        rejected = client.post(
            "/api/v1/backups/imports",
            json=import_body,
            headers=_headers(runtime, owner_token),
        )
        assert_error(rejected, 422, "BACKUP_INVALID")

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            reservations = [
                u.get("upload_reservations", upload_id) for upload_id in upload_ids
            ]
            staged_keys = {row["staged_object_key"] for row in reservations}
            assert all(row["status"] == "staged" for row in reservations)
            assert all(runtime.storage.read_if_exists(key) for key in staged_keys)
            reserved_during = u.one("storage_usage", owner_id=seeded["owner_id"])[
                "reserved_bytes"
            ]
            assert reserved_during > reserved_before

            expired_at = u.timestamp - timedelta(seconds=1)
            for upload_id in upload_ids:
                u.change(
                    "upload_reservations",
                    {"id": upload_id},
                    expires_at=expired_at,
                )
            expire_temporary(u, runtime)

            expired = [
                u.one("upload_reservations", id=upload_id, live=False)
                for upload_id in upload_ids
            ]
            assert all(row["status"] == "expired" for row in expired)
            assert all(row["staged_object_key"] is None for row in expired)
            assert (
                u.one("storage_usage", owner_id=seeded["owner_id"])["reserved_bytes"]
                == reserved_before
            )
            assert {
                row["object_key"] for row in u.rows("pending_object_deletions")
            } >= staged_keys

        assert purge_staged_objects(runtime)
        assert all(runtime.storage.read_if_exists(key) is None for key in staged_keys)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert not any(
                u.one("pending_object_deletions", object_key=key) for key in staged_keys
            )


@pytest.mark.parametrize("tamper", ["pdf", "json", "signature", "owner"])
def test_잘못된_백업은_승인이나_최신본을_만들지_않는다(review_http_case, tamper):
    runtime, seeded, _, _, _ = review_http_case
    with runtime.engine.begin() as connection:
        owner_token = issue_session(UnitOfWork(connection), seeded["owner_id"])
    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api) as client:
        files = _prepare_backup_files(
            client, runtime, seeded["revision_id"], owner_token
        )
        if tamper == "pdf":
            files["pdf"] += b"tampered"
        elif tamper == "json":
            files["json_file"] += b" "
        elif tamper == "signature":
            envelope = json.loads(files["manifest"])
            envelope["signature"] = "0" * 64
            files["manifest"] = json.dumps(envelope, sort_keys=True).encode()
        else:
            data = json.loads(files["json_file"])
            files = _resign_backup(runtime, files, data, owner_id=str(uuid4()))

        response = _import_backup(client, runtime, owner_token, files)
        assert_error(response, 422, "BACKUP_INVALID")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            u.get("reports", seeded["report_id"])["latest_revision_id"]
            == (seeded["revision_id"])
        )
        assert u.rows("report_revisions", report_id=seeded["report_id"]) == [
            u.get("report_revisions", seeded["revision_id"])
        ]
        assert not u.rows("approvals", revision_id=seeded["revision_id"])


def test_삭제된_백업을_다시_가져와도_같은_버전을_반환한다(review_http_case):
    runtime, seeded, _, _, _ = review_http_case
    with runtime.engine.begin() as connection:
        owner_token = issue_session(UnitOfWork(connection), seeded["owner_id"])
    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api) as client:
        files = _prepare_backup_files(
            client, runtime, seeded["revision_id"], owner_token
        )
        _purge_report(runtime, seeded["owner_id"], seeded["report_id"])
        first = assert_success(
            "/backups/imports",
            "post",
            _import_backup(client, runtime, owner_token, files),
        )
        second = assert_success(
            "/backups/imports",
            "post",
            _import_backup(client, runtime, owner_token, files),
        )
        assert first["status"] == second["status"] == "registered"
        assert first["revision_id"] == second["revision_id"] == seeded["revision_id"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert len(u.rows("report_revisions", report_id=seeded["report_id"])) == 1
        assert u.get("reports", seeded["report_id"])["latest_revision_id"] is None


def test_같은_버전_번호의_다른_백업은_충돌로_반환한다(review_http_case):
    runtime, seeded, _, _, _ = review_http_case
    with runtime.engine.begin() as connection:
        owner_token = issue_session(UnitOfWork(connection), seeded["owner_id"])
    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api) as client:
        files = _prepare_backup_files(
            client, runtime, seeded["revision_id"], owner_token
        )
        data = json.loads(files["json_file"])
        data["revision_id"] = str(uuid4())
        files = _resign_backup(runtime, files, data)
        conflict = assert_success(
            "/backups/imports",
            "post",
            _import_backup(client, runtime, owner_token, files),
        )
        assert conflict["status"] == "conflict"
        assert conflict["conflicting_revision_ids"] == [seeded["revision_id"]]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            u.get("reports", seeded["report_id"])["latest_revision_id"]
            == (seeded["revision_id"])
        )
        assert len(u.rows("report_revisions", report_id=seeded["report_id"])) == 1


@pytest.mark.parametrize("choice", ["keep_existing", "use_imported"])
def test_백업_충돌_선택은_선택한_내용으로_새_버전을_만든다(review_http_case, choice):
    runtime, seeded, _, _, _ = review_http_case
    with runtime.engine.begin() as connection:
        owner_token = issue_session(UnitOfWork(connection), seeded["owner_id"])
        original = UnitOfWork(connection).get("report_revisions", seeded["revision_id"])
        original_body = original["body"]
        original_title = original["title"]
        original_version = original["version_no"]
    imported_title = "가져온 충돌 보고서"
    imported_text = "외부 백업에서 선택한 내용"
    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api) as client:
        files = _prepare_backup_files(
            client, runtime, seeded["revision_id"], owner_token
        )
        data = json.loads(files["json_file"])
        data["revision_id"] = str(uuid4())
        data["title"] = imported_title
        data["body"]["sections"][0]["text"] = imported_text
        files = _resign_backup(runtime, files, data)
        result = assert_success(
            "/backups/imports",
            "post",
            _import_backup(
                client,
                runtime,
                owner_token,
                files,
                conflict_choice=choice,
            ),
        )
        assert result["status"] == "registered"
        assert result["revision_id"] != seeded["revision_id"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = u.get("report_revisions", result["revision_id"])
        assert revision["version_no"] == original_version + 1
        if choice == "keep_existing":
            assert revision["title"] == original_title
            assert revision["body"] == original_body
            assert revision["restored_from_id"] == seeded["revision_id"]
        else:
            assert revision["title"] == imported_title
            assert revision["body"]["sections"][0]["text"] == imported_text
            assert revision["restored_from_id"] is None
        assert (
            u.get("reports", seeded["report_id"])["latest_revision_id"]
            == (revision["id"])
        )


def test_kms_서명검증_장애는_연동불가로_반환한다(review_http_case, monkeypatch):
    runtime, seeded, _, _, _ = review_http_case
    owner = str(uuid4())
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        outsider = u.add(
            "users",
            id=owner,
            google_sub=f"kms-stub-{owner}",
            email=f"{owner}@example.test",
            display_name="KMS 검증 대역",
            status="active",
            state_version=0,
        )
        owner_token = issue_session(u, seeded["owner_id"])
        del outsider
    api = create_app(runtime.config)
    api.state.runtime = runtime
    signing_key = (
        "arn:aws:kms:ap-northeast-2:123456789012:key/"
        "11111111-1111-1111-1111-111111111111"
    )
    encryption_key = (
        "arn:aws:kms:ap-northeast-2:123456789012:key/"
        "22222222-2222-2222-2222-222222222222"
    )
    with TestClient(api) as client:
        files = _prepare_backup_files(
            client, runtime, seeded["revision_id"], owner_token
        )
        envelope = json.loads(files["manifest"])
        envelope["manifest"].update(
            {
                "schema_version": "2",
                "algorithm": KMS_ALGORITHM,
                "key_id": signing_key,
            }
        )
        signature = base64.b64encode(b"stubbed-signature").decode("ascii")
        envelope["signature"] = signature
        files["manifest"] = json.dumps(envelope, sort_keys=True).encode()
        runtime.config = runtime.config.model_copy(
            update={
                "use_test_adapters": False,
                "backup_signing_key_id": signing_key,
                "backup_verify_key_ids": signing_key,
                "kms_key_id": encryption_key,
            }
        )
        kms = boto3.client(
            "kms",
            region_name=runtime.config.aws_region,
            aws_access_key_id="stubbed",
            aws_secret_access_key="stubbed",
        )
        with Stubber(kms) as stubber:
            stubber.add_client_error(
                "verify",
                service_error_code="KMSInternalException",
                service_message="stubbed verification outage",
                expected_params={
                    "KeyId": signing_key,
                    "Message": bytes.fromhex(digest(envelope["manifest"])),
                    "MessageType": "DIGEST",
                    "Signature": base64.b64decode(signature),
                    "SigningAlgorithm": KMS_ALGORITHM,
                },
            )
            monkeypatch.setattr(ManifestSigner, "_kms", lambda _self: kms)
            response = _import_backup(client, runtime, owner_token, files)
        assert_error(response, 503, "INTEGRATION_UNAVAILABLE")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            u.get("reports", seeded["report_id"])["latest_revision_id"]
            == (seeded["revision_id"])
        )
        assert not u.rows("approvals", revision_id=seeded["revision_id"])


def test_타인_소유_업로드는_백업_재등록에서_404로_숨긴다(review_http_case):
    runtime, seeded, _, _, _ = review_http_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        owner_token = issue_session(u, seeded["owner_id"])
        foreign_id = str(uuid4())
        u.add(
            "users",
            id=foreign_id,
            google_sub=f"foreign-backup-{foreign_id}",
            email=f"{foreign_id}@example.test",
            display_name="다른 사용자",
            status="active",
            state_version=0,
        )
        foreign_token = issue_session(u, foreign_id)
    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api) as client:
        files = _prepare_backup_files(
            client, runtime, seeded["revision_id"], owner_token
        )
        uploads = _upload_backup_files(client, runtime, foreign_token, files)
        client.cookies.set("haejwo_session", owner_token)
        response = client.post(
            "/api/v1/backups/imports",
            json={
                "pdf_upload_id": uploads["pdf"],
                "json_upload_id": uploads["json_file"],
                "manifest_upload_id": uploads["manifest"],
            },
            headers=_headers(runtime, owner_token),
        )
        assert_error(response, 404, "RESOURCE_NOT_FOUND")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            u.get("reports", seeded["report_id"])["latest_revision_id"]
            == (seeded["revision_id"])
        )
