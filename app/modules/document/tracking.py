"""중요 원본 추적. 기존 보고서/승인본은 수정하지 않는다."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from app.core.exceptions import AppError, require
from app.modules.auth.service import SCOPES
from app.modules.document.service import parse_source_modified_at, persist_document
from app.modules.workflow.service import register_job, requeue_job
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.files import (
    PreparedObject,
    clear_staged_object,
    prepare_object,
    queue_object_deletion,
    settle_reservation,
)
from app.platform.storage.files import sha as sha

if TYPE_CHECKING:
    from app.bootstrap import Runtime

Row = dict[str, object]
PreparedResult = tuple[Row, bytes, str, PreparedObject]


def mark_reauthorized(u: UnitOfWork, user_id: str, integration_id: str) -> None:
    """Record successful OAuth consent only for currently blocked tracking jobs."""
    for source in u.rows(
        "sources", user_id=user_id, integration_id=integration_id, status="active"
    ):
        for doc in u.rows(
            "documents", owner_id=user_id, source_id=source["id"], tracked=True
        ):
            for row in u.rows(
                "jobs",
                owner_id=user_id,
                target_id=doc["id"],
                kind="track_document",
                status="blocked",
                error_code="OAUTH_SCOPE_REQUIRED",
            ):
                job = u.one("jobs", id=row["id"], lock=True)
                if (
                    job
                    and job["status"] == "blocked"
                    and job["error_code"] == "OAUTH_SCOPE_REQUIRED"
                ):
                    u.change(
                        "jobs",
                        {"id": job["id"]},
                        input_ref={
                            **job["input_ref"],
                            "tracking_reauthorized_epoch": job["lease_epoch"],
                        },
                    )


def reauthorized(u: UnitOfWork, job: Row) -> bool:
    if not (
        job["kind"] == "track_document"
        and job["status"] == "blocked"
        and job["error_code"] == "OAUTH_SCOPE_REQUIRED"
        and job["input_ref"].get("tracking_reauthorized_epoch") == job["lease_epoch"]
    ):
        return False
    doc = u.one(
        "documents", id=job["target_id"], owner_id=job["owner_id"], tracked=True
    )
    source = (
        u.one(
            "sources",
            id=doc["source_id"],
            user_id=job["owner_id"],
            kind="drive",
            status="active",
            purpose="input",
        )
        if doc and doc["source_id"]
        else None
    )
    integration = (
        u.one(
            "integrations",
            id=source["integration_id"],
            user_id=job["owner_id"],
            provider="google",
            status="active",
        )
        if source and source["integration_id"]
        else None
    )
    return bool(
        integration
        and (
            SCOPES["drive_read"] in integration["granted_scopes"]
            or "drive_read" in integration["granted_scopes"]
        )
    )


def tick(u: UnitOfWork) -> None:
    for doc in u.rows("documents", tracked=True):
        source = (
            u.one("sources", id=doc["source_id"], status="active", purpose="input")
            if doc["source_id"]
            else None
        )
        if not source or not doc["external_id"]:
            continue
        if not u.one("users", id=doc["owner_id"], status="active"):
            continue
        interval = 30 if source["kind"] == "pc" else 60
        previous = u.rows("jobs", target_id=doc["id"], kind="track_document")
        for row in previous:
            if (
                row["status"] == "blocked"
                and row["error_code"] == "OAUTH_SCOPE_REQUIRED"
            ):
                job = u.one("jobs", id=row["id"], lock=True)
                if job and reauthorized(u, job):
                    requeue_job(u, job)
                    break
        if any(
            j["status"] in {"pending", "running", "retry_wait", "blocked", "unknown"}
            or j["created_at"] > u.timestamp - timedelta(seconds=interval)
            for j in previous
        ):
            continue
        if source["kind"] == "pc":
            device = u.one(
                "devices",
                id=source["device_id"],
                user_id=doc["owner_id"],
                revoked_at=None,
            )
            if (
                not device
                or device["last_seen_at"] + timedelta(seconds=90) <= u.timestamp
            ):
                continue
        register_job(
            u,
            "track_document",
            doc["id"],
            doc["owner_id"],
            effect_key=f"track:{doc['id']}:{uid()}",
        )


def current(u: UnitOfWork, j: Row, *, lock: bool = False) -> tuple[Row, Row]:
    doc = u.owner("documents", j["target_id"], j["owner_id"], lock=lock)
    require(doc["tracked"])
    source = u.owner("sources", doc["source_id"], j["owner_id"], "user_id")
    require(
        source["status"] == "active" and source["purpose"] == "input",
        "SOURCE_ACCESS_FAILED",
        422,
    )
    return doc, source


def execute(runtime: Runtime, j: Row) -> None:
    from app.modules.workflow.jobs import live_job, renewal, success

    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, j)
        doc, source = current(u, j, lock=True)
        if source["kind"] == "pc":
            from app.modules.workflow.pc import queue_external_command
            from app.modules.workflow.service import handoff_to_pc

            u.change(
                "jobs",
                {"id": j["id"]},
                input_ref={
                    **j["input_ref"],
                    "tracking_expected_latest_version_id": doc["latest_version_id"],
                },
            )
            queue_external_command(
                u,
                j,
                source,
                "read",
                f"pc:track:{j['id']}",
                {"relative_locator": doc["external_id"], "document_id": doc["id"]},
            )
            handoff_to_pc(u, j)
            u.bump(j["owner_id"])
            return
        it = u.one(
            "integrations",
            id=source["integration_id"],
            user_id=j["owner_id"],
            provider="google",
            status="active",
        )
        require(it is not None, "OAUTH_SCOPE_REQUIRED", 403)
        if (
            SCOPES["drive_read"] not in it["granted_scopes"]
            and "drive_read" not in it["granted_scopes"]
        ):
            raise AppError("OAUTH_SCOPE_REQUIRED", 403, "원본 권한을 다시 승인하세요.")
    with renewal(runtime, j):
        data, name, media, modified_at = runtime.adapters.collect(
            it, source["locator"], doc["external_id"]
        )
        text = runtime.adapters.extract(data, name, media)
        obj = prepare_object(runtime.storage, data)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, j)
        fresh, src = current(u, j, lock=True)
        require(src == source and fresh["external_id"] == doc["external_id"])
        require(
            fresh["latest_version_id"] == doc["latest_version_id"],
            "REVISION_CONFLICT",
            409,
        )
        current_it = u.one(
            "integrations",
            id=source["integration_id"],
            user_id=j["owner_id"],
            provider="google",
            status="active",
        )
        require(current_it is not None, "OAUTH_SCOPE_REQUIRED", 403)
        require(current_it["id"] == it["id"], "OAUTH_SCOPE_REQUIRED", 403)
        require(
            SCOPES["drive_read"] in current_it["granted_scopes"]
            or "drive_read" in current_it["granted_scopes"],
            "OAUTH_SCOPE_REQUIRED",
            403,
        )
        v = persist_document(
            u,
            runtime,
            {"source_id": src["id"], "external_id": fresh["external_id"]},
            {"owner_id": j["owner_id"]},
            data,
            name,
            media,
            prepared_text=text,
            prepared_object=obj,
            source_modified_at=modified_at,
        )
        u.change(
            "documents",
            {"id": fresh["id"]},
            last_successful_check_at=u.timestamp,
        )
        success(u, j, v["id"])


def pc_result(
    u: UnitOfWork,
    j: Row,
    c: Row,
    b: Row,
    app: Runtime,
    *,
    prepared: PreparedResult | None = None,
) -> None:
    doc, source = current(u, j, lock=True)
    require(c["source_id"] == source["id"] and c["target"]["document_id"] == doc["id"])
    outcome = b["outcome"]
    result = None
    if outcome == "succeeded":
        expected_latest = j["input_ref"].get("tracking_expected_latest_version_id")
        if (
            "tracking_expected_latest_version_id" not in j["input_ref"]
            or doc["latest_version_id"] != expected_latest
        ):
            for upload_id in b.get("upload_ids", []):
                upload = u.one(
                    "upload_reservations",
                    id=upload_id,
                    owner_id=j["owner_id"],
                    lock=True,
                    live=False,
                )
                if (
                    upload
                    and upload["purpose"] == "pc_result"
                    and upload["target_id"] == c["id"]
                    and upload["status"] in {"reserved", "staged"}
                ):
                    settle_reservation(u, upload, "released")
                    clear_staged_object(u, app.storage, upload)
            if prepared:
                queue_object_deletion(u, prepared[3].key)
            from app.modules.workflow.pc import finish_claim
            from app.modules.workflow.service import finish_tracking

            finish_claim(
                u,
                c["id"],
                {
                    "outcome": "failed",
                    "error_code": "PC_COMMAND_CONFLICT",
                    "files": [],
                },
            )
            conflict = AppError("PC_COMMAND_CONFLICT", 409, stage="input_collection")
            finish_tracking(u, j, "failed", None, "PC_COMMAND_CONFLICT")
            u.change("jobs", {"id": j["id"]}, error_info=conflict.info)
            return
        ids = b.get("upload_ids", [])
        files = b.get("files", [])
        require(len(ids) == len(files) == 1, "VALIDATION_ERROR", 422)
        upload = u.owner("upload_reservations", ids[0], j["owner_id"], lock=True)
        require(
            upload["purpose"] == "pc_result"
            and upload["target_id"] == c["id"]
            and upload["status"] == "staged"
            and files[0]["relative_locator"] == doc["external_id"]
            and files[0].get("sha256") == upload["sha256"],
            "INVALID_CONTENT",
            422,
        )
        require(
            prepared is not None
            and prepared[0] == upload
            and files[0]["size_bytes"] == upload["actual_bytes"],
            "INVALID_CONTENT",
            422,
        )
        _, data, text, obj = prepared
        modified_at = parse_source_modified_at(files[0].get("modified_at"))
        v = persist_document(
            u,
            app,
            {"source_id": source["id"], "external_id": doc["external_id"]},
            {"owner_id": j["owner_id"]},
            data,
            upload["filename"],
            upload["media_type"],
            upload,
            prepared_text=text,
            prepared_object=obj,
            source_modified_at=modified_at,
        )
        result = v["id"]
        u.change(
            "documents",
            {"id": doc["id"]},
            last_successful_check_at=u.timestamp,
        )
    from app.modules.workflow.pc import finish_claim
    from app.modules.workflow.service import finish_tracking

    finish_claim(u, c["id"], b)
    finish_tracking(u, j, outcome, result, b.get("error_code"))
