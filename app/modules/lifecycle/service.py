"""서명된 백업 준비, 검증 및 권한 없는 재등록 방지."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.core.contracts import digest, dto, page
from app.core.exceptions import require
from app.modules.lifecycle.signing import ManifestSigner
from app.modules.report.service import revision_access
from app.modules.workflow.service import register_job
from app.platform.database.store import uid
from app.platform.storage.files import (
    create_ref,
    file_dto,
    prepare_object,
    read_snapshot,
    ref_snapshot,
    sha,
)

if TYPE_CHECKING:
    from app.bootstrap import Runtime
    from app.platform.database.store import UnitOfWork
    from app.platform.storage.files import PreparedObject

Row = dict[str, object]


def record_backup_check(
    u: UnitOfWork,
    package_id: str,
    owner_id: str,
    source_id: str,
    revision: Row,
    facts: Row,
) -> Row:
    return u.add(
        "backup_checks",
        package_id=package_id,
        owner_id=owner_id,
        source_id=source_id,
        document_id=revision["report_id"],
        revision_id=revision["id"],
        checked_at=u.timestamp,
        **facts,
    )


def update_backup_check(u: UnitOfWork, check_id: str, facts: Row) -> None:
    u.change("backup_checks", {"id": check_id}, **facts, checked_at=u.timestamp)


def backup_dto(u: UnitOfWork, r: Row) -> Row:
    def f(key: str) -> Row | None:
        return file_dto(u, u.one("file_refs", id=r[key])) if r[key] else None

    return dto(
        "BackupPackage",
        r,
        pdf=f("pdf_ref_id"),
        json_file=f("json_ref_id"),
        manifest=f("manifest_ref_id"),
    )


def prepare(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    v = revision_access(u, p["revision_id"], a, True)
    j = register_job(u, "prepare_backup", v["id"], a, workflow_id=v["workflow_id"])
    return {"job_id": j["id"], "status": j["status"]}


def backup_snapshot(
    u: UnitOfWork, revision_id: str, owner_id: str, app: Runtime
) -> tuple[tuple[str, str, str, str, str, int], bytes, Row]:
    v = u.owner("report_revisions", revision_id, owner_id)
    output = u.one("report_outputs", revision_id=v["id"], audience_key="full")
    require(output is not None, "INVALID_STATE")
    pdf = u.get("file_refs", output["file_ref_id"])
    pdf_snapshot = ref_snapshot(u, pdf)
    rep = u.get("reports", v["report_id"])
    run = u.one("workflow_runs", id=v["run_id"]) if v["run_id"] else None
    body = {
        "report_id": v["report_id"],
        "revision_id": v["id"],
        "version_no": v["version_no"],
        "parent_revision_id": v["parent_revision_id"],
        "title": v["title"],
        "body": v["body"],
        "source_refs": v["source_refs"],
        "workflow_id": v["workflow_id"],
        "template_id": v["template_id"],
        "known_max_version": rep["known_max_version"],
        "period_start": run["period_start"].isoformat() if run else None,
        "period_end": run["period_end"].isoformat() if run else None,
    }
    data = json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
    facts = {
        "owner_id": owner_id,
        "revision_id": revision_id,
        "pdf_sha256": pdf_snapshot[-2],
        "json_sha256": sha(data),
    }
    return pdf_snapshot, data, facts


def ensure_package(runtime: Runtime, job: Row, revision_id: str) -> str:
    """Freeze facts, sign outside DB locks, then authorize and compare again."""
    from app.modules.workflow.jobs import live_job, renewal
    from app.platform.database.store import UnitOfWork

    owner_id = job["owner_id"]
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, job)
        u.owner("report_revisions", revision_id, owner_id)
        previous = u.one("backup_packages", revision_id=revision_id, owner_id=owner_id)
        if previous:
            return previous["id"]
        snapshot = backup_snapshot(u, revision_id, owner_id, runtime)
    pdf_snapshot, data, facts = snapshot
    with renewal(runtime, job):
        read_snapshot(runtime.storage, pdf_snapshot)
        manifest, signature = ManifestSigner(runtime.config).sign(facts)
        raw = json.dumps(
            {"manifest": manifest, "signature": signature}, sort_keys=True
        ).encode()
        prepared_json = prepare_object(runtime.storage, data)
        prepared_manifest = prepare_object(runtime.storage, raw)
        read_snapshot(runtime.storage, pdf_snapshot)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        u.get("users", owner_id, lock=True)
        live_job(u, job)
        u.owner("report_revisions", revision_id, owner_id, lock=True)
        previous = u.one("backup_packages", revision_id=revision_id, owner_id=owner_id)
        if previous:
            return previous["id"]
        require(
            backup_snapshot(u, revision_id, owner_id, runtime) == snapshot,
            "BACKUP_INVALID",
            422,
            "서명 중 백업 대상이 변경되었습니다.",
        )
        require(
            all(manifest.get(key) == value for key, value in facts.items()),
            "BACKUP_INVALID",
            422,
        )
        pid = uid()
        jr = create_ref(
            u,
            runtime.storage,
            owner_id,
            "backup_json",
            pid,
            "report.json",
            "application/json",
            data,
            prepared=prepared_json,
        )
        mr = create_ref(
            u,
            runtime.storage,
            owner_id,
            "backup_manifest",
            pid,
            "manifest.json",
            "application/json",
            raw,
            prepared=prepared_manifest,
        )
        return u.add(
            "backup_packages",
            id=pid,
            revision_id=revision_id,
            owner_id=owner_id,
            pdf_ref_id=pdf_snapshot[0],
            json_ref_id=jr["id"],
            manifest_ref_id=mr["id"],
            schema_version=manifest["schema_version"],
            signature_ref=signature,
            package_digest=sha(raw),
        )["id"]


def execute_prepare(runtime: Runtime, job: Row) -> None:
    from app.modules.workflow.jobs import success
    from app.platform.database.store import UnitOfWork

    result = ensure_package(runtime, job, job["target_id"])
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        u.owner("backup_packages", result, job["owner_id"])
        success(u, job, result)


def list_backups(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    v = revision_access(u, p["revision_id"], a, True)
    return page(
        [
            backup_dto(u, r)
            for r in u.rows("backup_packages", revision_id=v["id"], owner_id=a)
        ],
        q,
    )


def get_backup(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    return backup_dto(u, u.owner("backup_packages", p["backup_id"], a))


def list_checks(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    v = revision_access(u, p["revision_id"], a, True)
    choice = u.one("backup_preservation_choices", owner_id=a, revision_id=v["id"])
    return page(
        [
            dto(
                "BackupCheck",
                r,
                pdf_preserved=r["pdf_presence"] == "present"
                and r["byte_match"] == "match",
                preservation_choice=dto("BackupPreservationChoice", choice)
                if choice
                else None,
            )
            for r in u.rows("backup_checks", revision_id=v["id"], owner_id=a)
        ],
        q,
    )


def pdf_only(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    v = revision_access(u, p["revision_id"], a, True)
    require(
        b["confirmed"]
        and any(
            r["pdf_presence"] == "present" and r["byte_match"] == "match"
            for r in u.rows("backup_checks", owner_id=a, revision_id=v["id"])
        ),
        "BACKUP_INVALID",
        422,
    )
    r = u.one("backup_preservation_choices", owner_id=a, revision_id=v["id"]) or u.add(
        "backup_preservation_choices",
        owner_id=a,
        revision_id=v["id"],
        choice="pdf_only",
        chosen_at=u.timestamp,
    )
    return dto("BackupPreservationChoice", r)


OPERATIONS = {
    "prepareBackup": prepare,
    "listBackups": list_backups,
    "getBackup": get_backup,
    "listBackupChecks": list_checks,
    "choosePdfOnlyPreservation": pdf_only,
}


def check_backup(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    v = revision_access(u, b["revision_id"], a, True)
    for sid in b["source_ids"]:
        source = u.owner("sources", sid, a, "user_id")
        require(
            source["purpose"] == "output" and source["status"] == "active",
            "INVALID_STATE",
        )
    require(bool(b["source_ids"]), "VALIDATION_ERROR", 422)
    j = register_job(
        u,
        "check_backup",
        v["id"],
        a,
        workflow_id=v["workflow_id"],
        input_ref={"source_ids": b["source_ids"]},
        effect_key=f"check_backup:{v['id']}:{app.command_key}",
    )
    return {"job_id": j["id"], "status": j["status"]}


@dataclass(frozen=True)
class VerifiedBackup:
    uploads: tuple[Row, ...]
    pdf: bytes
    raw: bytes
    manifest: bytes
    data: Row
    facts: Row
    signature: str
    objects: tuple[PreparedObject, ...]


def backup_uploads(
    u: UnitOfWork, actor: str, body: Row, *, lock: bool = False
) -> tuple[Row, ...]:
    keys = ("pdf_upload_id", "json_upload_id", "manifest_upload_id")
    uploads = tuple(
        u.owner("upload_reservations", body[key], actor, lock=lock) for key in keys
    )
    require(
        len({row["id"] for row in uploads}) == 3
        and all(
            row["purpose"] == "backup"
            and row["status"] == "staged"
            and row["staged_object_key"]
            and row["sha256"]
            for row in uploads
        ),
        "BACKUP_INVALID",
        422,
    )
    return uploads


def verify_backup_uploads(
    app: Runtime, actor: str, uploads: tuple[Row, ...]
) -> VerifiedBackup:
    """Read and verify frozen upload bytes without holding a database transaction."""
    from app.core.exceptions import AppError
    from app.modules.report.service import validate_body

    try:
        pdf, raw, manifest = [
            app.storage.read(row["staged_object_key"]) for row in uploads
        ]
        require(
            all(
                len(blob) == row["actual_bytes"] == row["declared_bytes"]
                and sha(blob) == row["sha256"]
                for blob, row in zip((pdf, raw, manifest), uploads)
            ),
            "BACKUP_INVALID",
            422,
        )
        envelope = json.loads(manifest)
        data = json.loads(raw)
        signature = envelope["signature"]
        facts = envelope["manifest"]
        require(
            isinstance(signature, str)
            and isinstance(facts, dict)
            and facts["owner_id"] == actor
            and facts["pdf_sha256"] == sha(pdf)
            and facts["json_sha256"] == sha(raw)
            and facts["revision_id"] == data["revision_id"]
            and pdf.startswith(b"%PDF-"),
            "BACKUP_INVALID",
            422,
        )
        require(
            ManifestSigner(app.config).verify(facts, signature), "BACKUP_INVALID", 422
        )
        validate_body(data["body"], data["source_refs"])
    except AppError:
        raise
    except KeyError, ValueError, TypeError, UnicodeError, OSError, AttributeError:
        raise AppError("BACKUP_INVALID", 422) from None
    objects = tuple(prepare_object(app.storage, blob) for blob in (pdf, raw, manifest))
    return VerifiedBackup(uploads, pdf, raw, manifest, data, facts, signature, objects)


def import_backup(
    u: UnitOfWork,
    a: str,
    b: Row,
    p: Row,
    q: Row,
    app: Runtime,
    *,
    verified: VerifiedBackup | None = None,
) -> Row:
    from app.core.exceptions import AppError
    from app.platform.storage.files import settle_reservation

    # The API has authenticated and verified the immutable bytes outside its
    # write transaction. Re-read reservations under the current owner lock.
    require(verified is not None, "INVALID_STATE")
    try:
        uploads = backup_uploads(u, a, b, lock=True)
    except AppError as exc:
        if exc.status == 404:
            raise AppError("BACKUP_INVALID", 422) from None
        raise
    require(
        uploads == verified.uploads,
        "BACKUP_INVALID",
        422,
        "검증 중 업로드 상태가 변경되었습니다.",
    )
    pdf, raw, manifest = verified.pdf, verified.raw, verified.manifest
    data, facts, sig = verified.data, verified.facts, verified.signature
    from datetime import timedelta
    from uuid import UUID

    from app.modules.report.service import new_revision
    from app.modules.settings.service import time_value

    try:
        require(
            type(data["version_no"]) is int
            and data["version_no"] > 0
            and isinstance(data["title"], str)
            and bool(data["title"].strip()),
            "BACKUP_INVALID",
            422,
        )
        for key in ("report_id", "revision_id"):
            require(str(UUID(data[key])) == data[key], "BACKUP_INVALID", 422)
        for key in ("workflow_id", "template_id", "parent_revision_id"):
            if data.get(key):
                require(str(UUID(data[key])) == data[key], "BACKUP_INVALID", 422)
    except ValueError, TypeError, KeyError:
        raise AppError("BACKUP_INVALID", 422) from None
    rep = u.one("reports", id=data["report_id"], lock=True, live=False)
    existing = u.one("report_revisions", id=data["revision_id"], lock=True, live=False)
    if rep:
        require(
            rep["owner_id"] == a or rep["access_state"] == "purged",
            "BACKUP_INVALID",
            422,
        )
    if existing and existing["access_state"] != "purged":
        require(
            existing["owner_id"] == a
            and existing["report_id"] == data["report_id"]
            and existing["version_no"] == data["version_no"]
            and digest(existing["body"]) == digest(data["body"])
            and existing["title"] == data["title"],
            "BACKUP_INVALID",
            422,
        )
    collisions = [
        r
        for r in u.rows("report_revisions", report_id=data["report_id"], owner_id=a)
        if r["version_no"] == data["version_no"] and r["id"] != data["revision_id"]
    ]

    def result(status: str, id: str | None = None) -> Row:
        return {
            "status": status,
            "report_id": data["report_id"],
            "revision_id": id,
            "conflicting_revision_ids": [r["id"] for r in collisions],
        }

    def release_uploads() -> None:
        for upload in uploads:
            settle_reservation(u, upload, "released")

    if collisions and not b.get("conflict_choice"):
        return result("conflict")
    if (
        existing
        and existing["access_state"] == "active"
        and existing["expires_at"] > u.timestamp
        and not collisions
    ):
        release_uploads()
        return result("registered", existing["id"])
    # 이전 스키마의 살아있는 버전은 위에서 검증한다. 삭제 후 재등록은 서명된 업무·양식 관계가 필요하다.
    require(
        data.get("workflow_id") and data.get("template_id"),
        "BACKUP_INVALID",
        422,
        "서명된 업무/양식 관계가 없는 구형 백업은 삭제 후 재등록할 수 없습니다.",
    )
    workflow_id = data["workflow_id"]
    template_id = data["template_id"]
    if rep and rep["access_state"] != "purged":
        require(rep["workflow_id"] == workflow_id, "BACKUP_INVALID", 422)
    w = u.one("workflows", id=workflow_id, lock=True, live=False)
    if w:
        require(
            w["owner_id"] == a or w["access_state"] == "purged", "BACKUP_INVALID", 422
        )
    other = u.one("reports", workflow_id=workflow_id, live=False)
    require(not other or other["id"] == data["report_id"], "BACKUP_CONFLICT")
    template = u.one("report_templates", id=template_id, enabled=True)
    # 과거 양식이 더 이상 존재하지 않으면 내용 재등록은 가능하지만 검토·재생성에는 사용할 수 없다.
    template_id = template["id"] if template else None
    try:
        start = (
            time_value(data["period_start"])
            if data.get("period_start")
            else u.timestamp - timedelta(days=1)
        )
        end = time_value(data["period_end"]) if data.get("period_end") else u.timestamp
        require(start < end, "BACKUP_INVALID", 422)
    except TypeError, ValueError:
        raise AppError("BACKUP_INVALID", 422) from None
    from app.modules.report.service import (
        ensure_restored_report,
        register_restored_revision,
        retain_known_version,
    )
    from app.modules.workflow.service import (
        register_restored_run,
        restore_workflow,
        resume_editing,
    )

    restore_workflow(u, workflow_id, a, w)
    rep, known = ensure_restored_report(
        u,
        data["report_id"],
        workflow_id,
        a,
        data["version_no"],
        data.get("known_max_version"),
        rep,
    )
    # 재등록 내용은 승인/배정/발송 구성을 승계하지 않는다. 원문 근거도 기존 권한 검사를 통과해야만 열람 가능하다.
    config = {
        "recipients": [],
        "attachment_ref_ids": [],
        "output_format": "pdf",
        "output_source_ids": [],
    }
    snapshot = {"input_modes": ["direct"], "source_ids": [], "template_id": template_id}
    if collisions:
        chosen = collisions[0] if b["conflict_choice"] == "keep_existing" else data
        if b["conflict_choice"] == "keep_existing":
            require(
                len(collisions) == 1,
                "BACKUP_CONFLICT",
                409,
                "기존 충돌 버전이 여러 개입니다. 직접 비교·복원하세요.",
            )
        slot = u.one("active_slots", owner_id=a)
        if slot:
            run = u.get("workflow_runs", slot["run_id"])
            require(
                run["workflow_id"] == workflow_id
                and run["status"] in {"editing", "review_pending"},
                "INVALID_STATE",
            )
        else:
            run = register_restored_run(
                u, workflow_id, a, template_id, snapshot, start, end, editable=True
            )
        require(
            not any(
                e["dirty"] and e["status"] == "editing"
                for e in u.rows("edit_sessions", report_id=rep["id"])
            ),
            "INVALID_STATE",
        )
        from app.modules.reminder.service import close_request
        from app.modules.review.service import close_pending_reviews

        for review_id in close_pending_reviews(
            u, status="superseded", workflow_id=workflow_id
        ):
            close_request(u, "review", review_id)
        resume_editing(u, run["id"])
        retain_known_version(u, rep["id"], known)
        rev = new_revision(
            u,
            u.get("reports", rep["id"]),
            run,
            chosen["body"],
            chosen["title"],
            config,
            chosen["source_refs"],
            restored=chosen.get("id")
            if b["conflict_choice"] == "keep_existing"
            else existing["id"]
            if existing and existing["access_state"] == "active"
            else None,
        )
        release_uploads()
        return result("registered", rev["id"])
    run = register_restored_run(
        u, workflow_id, a, template_id, snapshot, start, end, editable=False
    )
    register_restored_revision(
        u, a, data, rep, run, template_id, config, existing, known
    )
    # 기존 최신 정식본은 자동 승격/교체하지 않는다. 가져온 버전은 명시 복원에서 새 정식본으로 만든다.
    pid = uid()
    refs = []
    for upload, blob, kind, prepared in zip(
        uploads,
        (pdf, raw, manifest),
        ("backup_pdf", "backup_json", "backup_manifest"),
        verified.objects,
    ):
        refs.append(
            create_ref(
                u,
                app.storage,
                a,
                kind,
                pid,
                upload["filename"],
                upload["media_type"],
                blob,
                reservation=upload,
                prepared=prepared,
            )["id"]
        )
    u.add(
        "backup_packages",
        id=pid,
        revision_id=data["revision_id"],
        owner_id=a,
        pdf_ref_id=refs[0],
        json_ref_id=refs[1],
        manifest_ref_id=refs[2],
        schema_version=facts["schema_version"],
        signature_ref=sig,
        package_digest=sha(manifest),
    )
    return result("registered", data["revision_id"])


OPERATIONS.update({"checkBackup": check_backup, "importBackup": import_backup})
