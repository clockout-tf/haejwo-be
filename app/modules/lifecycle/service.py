"""서명된 백업 준비, 검증 및 권한 없는 재등록 방지."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.core.contracts import digest, dto, page
from app.core.exceptions import require
from app.modules import workflow
from app.modules.auth import active_user_by_id, authorize_company, user_by_id
from app.modules.classification.domain import ResourceRef
from app.modules.lifecycle.signing import ManifestSigner
from app.modules.report import (
    backup_payload_for_company_pdf,
    backup_snapshot,
    commit_outputs,
    has_output,
    missing_outputs,
    output_snapshot,
    owned_revision,
    render_outputs,
    revision_access,
    revision_by_id,
)
from app.modules.workflow import register_job
from app.platform.database.store import UnitOfWork, run_db_transaction, uid
from app.platform.storage.files import (
    create_ref,
    file_dto_for_id,
    lock_object,
    prepare_object,
    queue_object_deletion,
    read_snapshot,
    sha,
)

if TYPE_CHECKING:
    from app.bootstrap import Runtime
    from app.platform.storage.files import PreparedObject

Row = dict[str, object]


def _lock_backup_policy_graph(
    u: UnitOfWork,
    report_id: str,
    expected_inputs: tuple[ResourceRef, ...],
) -> None:
    """Serialize the final snapshot with policy, grant and source mutations."""
    from app.modules.classification import lock_report_policy_graph

    lock_report_policy_graph(u, report_id, expected_inputs)


def _queue_unreferenced_prepared_objects(
    runtime: Runtime, prepared_objects: list[PreparedObject]
) -> None:
    """Serialize cleanup with object-ref creation before queuing deletion."""
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        for prepared in sorted(prepared_objects, key=lambda item: item.key):
            lock_object(u, prepared.key)
            if not u.one("file_blobs", object_key=prepared.key, live=False):
                queue_object_deletion(u, prepared.key)


def record_backup_check(
    u: UnitOfWork,
    package_id: str,
    owner_id: str | None,
    source_id: str,
    revision: Row,
    facts: Row,
    *,
    company_id: str | None = None,
) -> Row:
    return u.add(
        "backup_checks",
        package_id=package_id,
        owner_id=owner_id,
        owner_company_id=company_id,
        source_id=source_id,
        document_id=revision["report_id"],
        revision_id=revision["id"],
        checked_at=u.timestamp,
        **facts,
    )


def update_backup_check(u: UnitOfWork, check_id: str, facts: Row) -> None:
    u.change("backup_checks", {"id": check_id}, **facts, checked_at=u.timestamp)


def backup_package_for_revision(
    u: UnitOfWork,
    revision_id: str,
    owner_id: str | None,
    *,
    company_id: str | None = None,
) -> Row | None:
    """보고서 소유자 기준으로 현재 사용 가능한 백업 패키지를 찾는다."""
    return u.one(
        "backup_packages",
        revision_id=revision_id,
        owner_id=owner_id,
        owner_company_id=company_id,
    )


def owned_backup_package(
    u: UnitOfWork,
    package_id: str,
    owner_id: str | None,
    *,
    company_id: str | None = None,
) -> Row:
    """소유자의 백업 패키지에 접근한다."""
    if company_id:
        row = u.get("backup_packages", package_id)
        require(
            row["owner_id"] is None and row["owner_company_id"] == company_id,
            "RESOURCE_NOT_FOUND",
            404,
        )
        return row
    require(owner_id is not None, "RESOURCE_NOT_FOUND", 404)
    return u.owner("backup_packages", package_id, owner_id)


def owned_backup_check(
    u: UnitOfWork,
    check_id: str,
    owner_id: str | None,
    *,
    company_id: str | None = None,
    lock: bool = False,
) -> Row:
    """소유자의 백업 검사 결과를 조회하고 필요하면 잠근다."""
    if company_id:
        row = u.get("backup_checks", check_id, lock=lock)
        require(
            row["owner_id"] is None and row["owner_company_id"] == company_id,
            "RESOURCE_NOT_FOUND",
            404,
        )
        return row
    require(owner_id is not None, "RESOURCE_NOT_FOUND", 404)
    return u.owner("backup_checks", check_id, owner_id, lock=lock)


def pdf_only_preservation_choice(
    u: UnitOfWork, owner_id: str, revision_id: str
) -> Row | None:
    """보고서의 PDF 전용 보존 결정을 조회한다."""
    return u.one(
        "backup_preservation_choices", owner_id=owner_id, revision_id=revision_id
    )


def backup_retention_state(
    u: UnitOfWork, revision_id: str, owner_id: str
) -> tuple[list[Row], bool]:
    """보존 알림 판정에 필요한 최신 유효 검사와 PDF 전용 결정을 반환한다."""
    checks = u.rows("backup_checks", revision_id=revision_id, owner_id=owner_id)
    return checks, pdf_only_preservation_choice(u, owner_id, revision_id) is not None


def backup_dto(u: UnitOfWork, r: Row) -> Row:
    def f(key: str) -> Row | None:
        return file_dto_for_id(u, r[key]) if r[key] else None

    return dto(
        "BackupPackage",
        r,
        pdf=f("pdf_ref_id"),
        json_file=f("json_ref_id"),
        manifest=f("manifest_ref_id"),
    )


def prepare(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    v = _backup_revision(u, p["revision_id"], a)
    j = register_job(
        u,
        "prepare_backup",
        v["id"],
        a,
        workflow_id=v["workflow_id"],
        run_id=v["run_id"] if v["owner_company_id"] else None,
    )
    return {"job_id": j["id"], "status": j["status"]}


def _backup_revision(u: UnitOfWork, revision_id: str, actor: str) -> Row:
    revision = revision_by_id(u, revision_id)
    if company_id := revision["owner_company_id"]:
        _authorize_company_backup(u, company_id, actor)
        return revision
    return revision_access(u, revision_id, actor, True)


def _authorize_company_backup(u: UnitOfWork, company_id: str, actor: str) -> None:
    authorize_company(u, company_id, actor, admin=True)


def _live_backup_job(
    u: UnitOfWork, job: Row, company_id: str | None, actor: str
) -> Row:
    # Keep workflow's shared user→company order, also used by account withdrawal.
    workflow.live_job(u, job)
    if company_id and job["kind"] == "store_backup":
        from app.modules.delivery import authorize_approved_snapshot

        authorize_approved_snapshot(u, job)
    elif company_id and job["kind"] != "check_backup":
        _authorize_company_backup(u, company_id, actor)
    return job


def _stage_company_pdf(
    runtime: Runtime, job: Row, prepared_objects: list[PreparedObject]
) -> tuple[dict, dict[str, tuple[bytes, PreparedObject]]]:
    def snapshot_outputs(connection):
        u = UnitOfWork(connection)
        _live_backup_job(
            u,
            job,
            job.get("owner_company_id"),
            job.get("actor_user_id") or job["owner_id"],
        )
        snapshot = output_snapshot(u, job, runtime.config.max_report_recipients)
        return snapshot, missing_outputs(u, snapshot)

    snapshot, missing = run_db_transaction(runtime.engine, snapshot_outputs)
    with workflow.renewal(runtime, job):
        rendered = render_outputs(
            runtime, snapshot, missing, prepared_objects=prepared_objects
        )
    return snapshot, rendered


def _package_revision(u: UnitOfWork, job: Row, revision_id: str, *, lock=False) -> Row:
    if company_id := job.get("owner_company_id"):
        revision = revision_by_id(u, revision_id, lock=lock)
        require(revision["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
        return revision
    return owned_revision(u, revision_id, job["owner_id"], lock=lock)


def ensure_package(
    runtime: Runtime,
    job: Row,
    revision_id: str,
    *,
    finalize_job: bool = False,
) -> str:
    """Freeze facts, sign outside DB locks, then authorize and compare again."""
    owner_id = job["owner_id"]
    company_id = job.get("owner_company_id")
    actor = owner_id or job["actor_user_id"]
    owner = {"owner_id": owner_id, "owner_company_id": company_id}
    config = runtime.config

    def load_backup_state(connection):
        u = UnitOfWork(connection)
        _live_backup_job(u, job, company_id, actor)
        revision = _package_revision(u, job, revision_id)
        from app.modules.classification import (
            authorize_resource_access,
            input_resources,
        )

        authorize_resource_access(u, actor, "report", revision["report_id"], "export")
        policy_inputs = tuple(input_resources(u, "report", revision["report_id"]))
        previous = u.one("backup_packages", revision_id=revision_id, **owner)
        if company_id and job["kind"] == "check_backup":
            require(previous is not None, "BACKUP_INVALID", 422)
        if previous and finalize_job:
            workflow.success(u, job, previous["id"])
        return (
            revision["report_id"],
            policy_inputs,
            previous["id"] if previous else None,
        )

    report_id, policy_inputs, existing_package_id = run_db_transaction(
        runtime.engine, load_backup_state
    )
    if existing_package_id:
        return existing_package_id

    prepared_objects = []
    try:
        staged_company_output = None
        if company_id:
            if job["kind"] == "prepare_backup":
                staged_company_output = _stage_company_pdf(
                    runtime, job, prepared_objects
                )
            else:

                def require_company_output(connection):
                    require(
                        has_output(UnitOfWork(connection), revision_id, "full"),
                        "BACKUP_INVALID",
                        422,
                    )

                run_db_transaction(runtime.engine, require_company_output)

        def capture_snapshot(connection):
            u = UnitOfWork(connection)
            _live_backup_job(u, job, company_id, actor)
            revision = _package_revision(u, job, revision_id)
            from app.modules.classification import (
                authorize_resource_access,
                input_resources,
            )

            authorize_resource_access(
                u, actor, "report", revision["report_id"], "export"
            )
            require(
                tuple(input_resources(u, "report", revision["report_id"]))
                == policy_inputs,
                "BACKUP_INVALID",
                422,
                "백업 중 보고서 원본 범위가 변경되었습니다.",
            )
            previous = u.one("backup_packages", revision_id=revision_id, **owner)
            if previous:
                for prepared in prepared_objects:
                    queue_object_deletion(u, prepared.key)
                if finalize_job:
                    workflow.success(u, job, previous["id"])
                return previous["id"], None

            staged_pdf = None
            if staged_company_output:
                output_snapshot_value, rendered_outputs = staged_company_output
                staged_pdf = rendered_outputs.get("full")
            if staged_pdf:
                data, facts = backup_payload_for_company_pdf(
                    u,
                    revision_id,
                    company_id,
                    staged_pdf[1].digest,
                )
                snapshot = (None, data, facts)
            else:
                snapshot = backup_snapshot(
                    u,
                    revision_id,
                    owner_id,
                    company_id=company_id,
                )
            pdf_snapshot = snapshot[0]
            data, facts = snapshot[1], snapshot[2]
            return None, (revision, snapshot, pdf_snapshot, data, facts, staged_pdf)

        existing_package_id, captured = run_db_transaction(
            runtime.engine, capture_snapshot
        )
        if existing_package_id:
            return existing_package_id
        revision, snapshot, pdf_snapshot, data, facts, staged_pdf = captured

        with workflow.renewal(runtime, job):
            if pdf_snapshot is not None:
                read_snapshot(runtime.storage, pdf_snapshot)
            manifest, signature = ManifestSigner(config).sign(facts)
            raw = json.dumps(
                {"manifest": manifest, "signature": signature}, sort_keys=True
            ).encode()
            prepared_json = prepare_object(runtime.storage, data)
            prepared_objects.append(prepared_json)
            prepared_manifest = prepare_object(runtime.storage, raw)
            prepared_objects.append(prepared_manifest)
            if pdf_snapshot is not None:
                read_snapshot(runtime.storage, pdf_snapshot)

        def commit_backup(connection) -> str:
            u = UnitOfWork(connection)
            _live_backup_job(u, job, company_id, actor)
            if company_id:
                require(active_user_by_id(u, actor), "ACCESS_DENIED", 403)
            else:
                user_by_id(u, actor, lock=True)
            _lock_backup_policy_graph(u, report_id, policy_inputs)
            revision = _package_revision(u, job, revision_id, lock=True)
            u.timestamp = u.clock()
            from app.modules.classification import authorize_resource_access

            authorize_resource_access(
                u, actor, "report", revision["report_id"], "export"
            )
            previous = u.one("backup_packages", revision_id=revision_id, **owner)
            if previous:
                for prepared in prepared_objects:
                    queue_object_deletion(u, prepared.key)
                if finalize_job:
                    workflow.success(u, job, previous["id"])
                return previous["id"]
            if staged_company_output:
                output_snapshot_value, rendered_outputs = staged_company_output
                commit_outputs(u, job, runtime, output_snapshot_value, rendered_outputs)
            final_snapshot = backup_snapshot(
                u,
                revision_id,
                owner_id,
                company_id=company_id,
            )
            if staged_pdf:
                require(
                    final_snapshot[0] is not None
                    and final_snapshot[0][-2] == staged_pdf[1].digest
                    and final_snapshot[1:] == snapshot[1:],
                    "BACKUP_INVALID",
                    422,
                    "서명 중 백업 대상이 변경되었습니다.",
                )
                pdf_snapshot = final_snapshot[0]
            else:
                require(
                    final_snapshot == snapshot,
                    "BACKUP_INVALID",
                    422,
                    "서명 중 백업 대상이 변경되었습니다.",
                )
                pdf_snapshot = final_snapshot[0]
            require(
                all(manifest.get(key) == value for key, value in facts.items()),
                "BACKUP_INVALID",
                422,
            )
            pid = uid()
            expires_at = revision["expires_at"] if company_id else None
            jr = create_ref(
                u,
                runtime.storage,
                actor,
                "backup_json",
                pid,
                "report.json",
                "application/json",
                data,
                prepared=prepared_json,
                company_id=company_id,
                expires_at=expires_at,
            )
            mr = create_ref(
                u,
                runtime.storage,
                actor,
                "backup_manifest",
                pid,
                "manifest.json",
                "application/json",
                raw,
                prepared=prepared_manifest,
                company_id=company_id,
                expires_at=expires_at,
            )
            package_id = u.add(
                "backup_packages",
                id=pid,
                revision_id=revision_id,
                **owner,
                **(
                    {"owner_kind": "company", "expires_at": expires_at}
                    if company_id
                    else {}
                ),
                pdf_ref_id=pdf_snapshot[0] if pdf_snapshot is not None else None,
                json_ref_id=jr["id"],
                manifest_ref_id=mr["id"],
                schema_version=manifest["schema_version"],
                signature_ref=signature,
                package_digest=sha(raw),
            )["id"]
            if finalize_job:
                workflow.success(u, job, package_id)
            return package_id

        # The callback contains only DB work and prepared-object references.
        # Rechecking job, policy and snapshots on each attempt makes deadlock
        # retries safe; external writes remain outside the transaction.
        return run_db_transaction(runtime.engine, commit_backup)
    except Exception:
        try:
            _queue_unreferenced_prepared_objects(runtime, prepared_objects)
        except Exception:
            logging.getLogger("haejwo").exception(
                "backup temporary object cleanup could not be queued"
            )
        raise


def execute_prepare(runtime: Runtime, job: Row) -> None:
    ensure_package(runtime, job, job["target_id"], finalize_job=True)


def list_backups(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    v = _backup_revision(u, p["revision_id"], a)
    return page(
        [
            backup_dto(u, r)
            for r in u.rows(
                "backup_packages",
                revision_id=v["id"],
                owner_id=v["owner_id"],
                owner_company_id=v["owner_company_id"],
            )
        ],
        q,
    )


def get_backup(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    row = u.get("backup_packages", p["backup_id"])
    if company_id := row["owner_company_id"]:
        _authorize_company_backup(u, company_id, a)
    else:
        require(row["owner_id"] == a, "RESOURCE_NOT_FOUND", 404)
    return backup_dto(u, row)


def list_checks(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    v = revision_access(u, p["revision_id"], a)
    scope = (
        {"owner_id": None, "owner_company_id": v["owner_company_id"]}
        if v["owner_company_id"]
        else {"owner_id": a, "owner_company_id": None}
    )
    choice = u.one("backup_preservation_choices", revision_id=v["id"], **scope)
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
            for r in u.rows("backup_checks", revision_id=v["id"], **scope)
        ],
        q,
    )


def pdf_only(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    v = revision_access(u, p["revision_id"], a)
    company_id = v["owner_company_id"]
    if company_id:
        _authorize_company_backup(u, company_id, a)
    scope = (
        {"owner_id": None, "owner_company_id": company_id}
        if company_id
        else {"owner_id": a, "owner_company_id": None}
    )
    require(
        b["confirmed"]
        and any(
            r["pdf_presence"] == "present" and r["byte_match"] == "match"
            for r in u.rows("backup_checks", revision_id=v["id"], **scope)
        ),
        "BACKUP_INVALID",
        422,
    )
    r = u.one("backup_preservation_choices", revision_id=v["id"], **scope) or u.add(
        "backup_preservation_choices",
        revision_id=v["id"],
        **scope,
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
    v = revision_access(u, b["revision_id"], a)
    company_id = v["owner_company_id"]
    if company_id:
        require(v["run_id"] is not None, "INVALID_STATE")
    from app.modules.settings import owned_source

    for sid in b["source_ids"]:
        source = owned_source(u, a, sid)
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
        run_id=v["run_id"] if company_id else None,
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
    from app.platform.storage.files import upload_reservation

    keys = ("pdf_upload_id", "json_upload_id", "manifest_upload_id")
    uploads = tuple(upload_reservation(u, body[key], actor, lock=lock) for key in keys)
    require(
        len({row["id"] for row in uploads}) == 3
        and all(
            row["purpose"] == "backup"
            and row["owner_company_id"] is None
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
    from app.modules.report import validate_body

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

    from app.modules.report import new_revision
    from app.modules.settings import time_value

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
    from app.modules.report import backup_restore_context

    context = backup_restore_context(u, a, data)
    rep = context["report"]
    existing = context["revision"]
    if rep:
        require(
            rep["owner_id"] == a or rep["access_state"] == "purged",
            "BACKUP_INVALID",
            422,
        )
        if rep["access_state"] != "purged":
            from app.modules.classification import authorize_resource_access

            authorize_resource_access(u, a, "report", rep["id"], "read")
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
    collisions = context["collisions"]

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
    from app.modules.workflow import backup_restore_context

    w = backup_restore_context(u, workflow_id)
    if w:
        require(
            w["owner_id"] == a or w["access_state"] == "purged", "BACKUP_INVALID", 422
        )
    from app.modules.report import report_for_workflow

    other = report_for_workflow(u, workflow_id, live=False)
    require(not other or other["id"] == data["report_id"], "BACKUP_CONFLICT")
    from app.modules.settings import template_if_enabled

    template = template_if_enabled(u, template_id, a, enforce_catalog=False)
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
    from app.modules.report import (
        ensure_restored_report,
        register_restored_revision,
        retain_known_version,
    )
    from app.modules.workflow import (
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
        from app.modules.workflow import active_run_for_owner

        run = active_run_for_owner(u, a, workflow_id=workflow_id)
        if run:
            require(
                run["workflow_id"] == workflow_id
                and run["status"] in {"editing", "review_pending"},
                "INVALID_STATE",
            )
        else:
            run = register_restored_run(
                u, workflow_id, a, template_id, snapshot, start, end, editable=True
            )
        from app.modules.report import has_dirty_edit_session

        require(not has_dirty_edit_session(u, rep["id"]), "INVALID_STATE")
        from app.modules.reminder import close_request
        from app.modules.review import close_pending_reviews

        for review_id in close_pending_reviews(
            u, status="superseded", workflow_id=workflow_id
        ):
            close_request(u, "review", review_id)
        resume_editing(u, run["id"])
        retain_known_version(u, rep["id"], known)
        rev = new_revision(
            u,
            rep,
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
