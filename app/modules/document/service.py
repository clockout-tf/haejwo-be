from __future__ import annotations

from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Callable, Literal

from fastapi.responses import Response

from app.core.contracts import SCHEMAS, dto, page, validate
from app.core.exceptions import AppError, require
from app.modules.auth import SCOPES
from app.modules.auth import active_google_integration as auth_active_google_integration
from app.modules.document.input_formats import input_format
from app.modules.settings import device_for_user, owned_source, source_for_user
from app.modules.workflow import (
    block_collection,
    close_input_selection,
    finalize_selection,
    pc_commands_for_owner,
    register_job,
    reopen_collection,
    reopen_selection,
    run_access,
    run_by_id,
    run_jobs,
    target_jobs,
)
from app.modules.workflow import run_dto as run_dto
from app.platform.database.store import uid
from app.platform.storage.files import (
    blob_for_ref,
    clear_staged_object,
    create_ref,
    file_access,
    file_dto,
    owned_file_ref,
    read_ref,
    ref_snapshot,
    reserve,
    settle_reservation,
    sha,
    stage,
    upload_dto,
    upload_reservation,
)

if TYPE_CHECKING:
    from app.bootstrap import Runtime
    from app.modules.document.extraction import ExtractedDocument
    from app.platform.database.store import UnitOfWork
    from app.platform.storage.files import PreparedObject


def reserve_upload(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return upload_dto(reserve(u, a, b, app.command_key))


def upload_content(
    u: UnitOfWork,
    a: str,
    b: bytes,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    prepared: PreparedObject | None = None,
) -> dict:
    return stage(u, a, p["upload_id"], b, app.storage, prepared=prepared)


def release_upload(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    row = upload_reservation(u, p["upload_id"], a, lock=True)
    require(row["status"] in {"reserved", "staged", "released"})
    settle_reservation(u, row, "released")
    clear_staged_object(u, app.storage, row)
    return {}


def add_recording_input(
    u: UnitOfWork, run_id: str, recording_id: str, *, company_id: str | None = None
) -> None:
    u.add(
        "input_items",
        run_id=run_id,
        input_key=f"recording:{recording_id}",
        source_kind="recording",
        recording_id=recording_id,
        status="acquiring",
        ownership_kind="company" if company_id else None,
        ownership_company_id=company_id,
    )
    reopen_selection(u, run_id)


def add_pc_input(
    u: UnitOfWork, run_id: str, source_id: str, locator: str, filename: str
) -> dict | None:
    key = f"{source_id}:{locator}"
    if u.one("input_items", run_id=run_id, input_key=key):
        return None
    run = u.get("workflow_runs", run_id)
    company_id = run.get("owner_company_id")
    return u.add(
        "input_items",
        run_id=run_id,
        input_key=key,
        source_kind="pc",
        source_id=source_id,
        external_id=locator,
        client_filename=filename,
        status="acquiring",
        ownership_kind="company" if company_id else None,
        ownership_company_id=company_id,
        ownership_user_id=None,
    )


def complete_document_input(u: UnitOfWork, input_id: str, version_id: str) -> None:
    u.change(
        "input_items",
        {"id": input_id},
        status="valid",
        document_version_id=version_id,
        error_code=None,
        error_info=None,
    )


def input_item_by_id(u: UnitOfWork, input_id: str, *, lock: bool = False) -> dict:
    """문서 모듈 소유 입력을 조회한다."""
    return u.get("input_items", input_id, lock=lock)


def version_by_id(u: UnitOfWork, version_id: str) -> dict:
    """문서 버전을 소유 모듈에서 조회한다."""
    return u.get("document_versions", version_id)


def version_if_exists(u: UnitOfWork, version_id: str) -> dict | None:
    """현재 유효한 문서 버전이 있으면 반환한다."""
    return u.one("document_versions", id=version_id)


def owned_version(u: UnitOfWork, version_id: str, owner_id: str) -> dict:
    """사용자 소유 문서 버전만 반환한다."""
    return u.owner("document_versions", version_id, owner_id)


def inputs_for_run(u: UnitOfWork, run_id: str, *, lock: bool = False) -> list[dict]:
    """실행에 등록된 입력을 반환한다."""
    return u.rows("input_items", run_id=run_id, lock=lock)


def complete_recording_input(
    u: UnitOfWork, recording_id: str, transcript_id: str
) -> None:
    item = u.one("input_items", recording_id=recording_id)
    require(item and item["status"] == "acquiring")
    u.change(
        "input_items", {"id": item["id"]}, status="valid", transcript_id=transcript_id
    )


def fail_input(u: UnitOfWork, input_id: str, code: str) -> None:
    error = AppError(code, 422, stage="input_collection").info
    u.change(
        "input_items",
        {"id": input_id},
        status="failed",
        error_code=code,
        error_info=error,
    )


def retry_failed_input(u: UnitOfWork, input_id: str) -> None:
    item = u.get("input_items", input_id)
    require(item["status"] == "failed", "JOB_NOT_RETRYABLE")
    u.change(
        "input_items",
        {"id": input_id},
        status="acquiring",
        error_info=None,
        error_code=None,
    )


def invalidate_source_version(u: UnitOfWork, kind: str, version_id: str) -> None:
    col = "document_version_id" if kind == "document_versions" else "transcript_id"
    for item in u.rows("input_items", live=False, **{col: version_id}):
        if item["status"] == "valid":
            u.change(
                "input_items",
                {"id": item["id"]},
                status="failed",
                error_code="SOURCE_ACCESS_FAILED",
            )
    if kind == "document_versions":
        u.change("documents", {"latest_version_id": version_id}, latest_version_id=None)


def _policy_summary(
    u: UnitOfWork, resource_type: str, resource_id: str
) -> dict[str, object]:
    from app.modules.classification import policy_summary

    return policy_summary(u, resource_type, resource_id)


def _pending_upload_classification(u: UnitOfWork, item: dict) -> str | None:
    upload_id = item.get("upload_id")
    if not upload_id or item.get("document_version_id"):
        return None
    for job in run_jobs(u, item["run_id"]):
        if (
            job["kind"] == "extract_document"
            and job["target_id"] == item["id"]
            and job["input_ref"].get("upload_id") == upload_id
        ):
            classification = job["input_ref"].get("initial_classification")
            return classification if classification in {"L1", "L2", "L3"} else None
    return None


def _input_policy_summary(u: UnitOfWork, item: dict) -> dict[str, object]:
    if item.get("document_version_id"):
        version = version_by_id(u, item["document_version_id"])
        resource_type, resource_id = "document", version["document_id"]
    elif item.get("transcript_id"):
        resource_type, resource_id = "transcript", item["transcript_id"]
    elif item.get("recording_id"):
        resource_type, resource_id = "recording", item["recording_id"]
    else:
        initial_classification = _pending_upload_classification(u, item)
        if initial_classification:
            return {
                "current_classification": initial_classification,
                "effective_classification": initial_classification,
                "confirmation_state": "confirmed",
                "owner_only_read": False,
                "sole_viewer_user_id": None,
                "policy_version": 1,
            }
        return {
            "current_classification": "L2",
            "effective_classification": "L2",
            "confirmation_state": "unconfirmed",
            "owner_only_read": False,
            "sole_viewer_user_id": None,
            "policy_version": 1,
        }
    return _policy_summary(u, resource_type, resource_id)


def input_dto(u: UnitOfWork, row: dict) -> dict:
    classification = _input_policy_summary(u, row)
    return dto(
        "InputItem",
        row,
        error=row["error_info"],
        classification=classification,
    )


def require_input_selection_editable(run: dict) -> None:
    require(
        not (
            run["status"] == "blocked"
            and run["blocked_stage"] == "assignee_unavailable"
        ),
        "INVALID_STATE",
    )


def input_access(u: UnitOfWork, id: str, a: str) -> tuple[dict, dict]:
    item = u.get("input_items", id)
    run = run_access(u, item["run_id"], a, True)
    r = u.get("input_items", id, lock=True)
    require(r["run_id"] == run["id"], "RESOURCE_NOT_FOUND", 404)
    require_input_selection_editable(run)
    require(
        run["generation_input_snapshot"] is None
        and run["status"] in {"collecting", "blocked"}
    )
    return r, run


def select_input(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    recording: dict | None = None,
) -> dict:
    r = run_access(u, p["run_id"], a, True)
    require_input_selection_editable(r)
    require(
        r["generation_input_snapshot"] is None
        and r["status"] in {"collecting", "blocked"}
    )
    require(
        len(
            [
                i
                for i in u.rows("input_items", run_id=r["id"])
                if i["status"] != "excluded"
            ]
        )
        < 20,
        "FILE_COUNT_LIMIT",
        413,
    )
    kind = b["source_kind"]
    if kind == "direct":
        require(bool(b.get("client_filename")), "VALIDATION_ERROR", 422)
    elif kind in {"drive", "pc"}:
        require(
            b.get("source_id") in r["settings_snapshot"]["source_ids"]
            and bool(b.get("external_id")),
            "VALIDATION_ERROR",
            422,
        )
        source = owned_source(u, a, b["source_id"])
        require(
            source["kind"] == kind
            and source["status"] == "active"
            and source["purpose"] == "input"
        )
    else:
        rec = recording
        require(rec is not None and rec["owner_id"] == a, "RESOURCE_NOT_FOUND", 404)
        require(rec["run_id"] == r["id"])
        existing = u.one("input_items", run_id=r["id"], recording_id=rec["id"])
        if existing:
            return input_dto(u, existing)
    ownership = {}
    if company_id := r["owner_company_id"]:
        require(kind == "direct", "INVALID_CONTENT", 422)
        ownership = {"ownership_kind": "company", "ownership_company_id": company_id}
    item = u.add(
        "input_items",
        run_id=r["id"],
        input_key=app.command_key,
        status="selected",
        **b,
        **ownership,
    )
    reopen_selection(u, r["id"])
    if kind == "drive":
        u.change("input_items", {"id": item["id"]}, status="acquiring")
        register_job(
            u,
            "collect_document",
            item["id"],
            a,
            workflow_id=r["workflow_id"],
            run_id=r["id"],
        )
    return input_dto(u, u.get("input_items", item["id"]))


def attach_input(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    item, run = input_access(u, p["input_id"], a)
    upload = upload_reservation(u, b["upload_id"], a, lock=True)
    require(
        upload["status"] == "staged"
        and upload["input_id"] == item["id"]
        and upload["run_id"] == run["id"]
        and upload["purpose"] == "input"
        and upload["owner_company_id"] == run["owner_company_id"]
    )
    require(
        b.get("initial_classification") in {"L1", "L2", "L3"},
        "VALIDATION_ERROR",
        422,
    )
    u.change(
        "input_items", {"id": item["id"]}, upload_id=upload["id"], status="acquiring"
    )
    register_job(
        u,
        "extract_document",
        item["id"],
        a,
        workflow_id=run["workflow_id"],
        run_id=run["id"],
        input_ref={
            "upload_id": upload["id"],
            "initial_classification": b["initial_classification"],
        },
        effect_key=f"extract_document:{item['id']}:{upload['id']}",
    )
    return input_dto(u, u.get("input_items", item["id"]))


def list_inputs(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    authorized_run: dict | None = None,
) -> dict:
    run = authorized_run or run_access(u, p["run_id"], a)
    require(run["id"] == p["run_id"], "RESOURCE_NOT_FOUND", 404)
    items = u.rows("input_items", run_id=p["run_id"])
    visible = []
    from app.modules.classification import authorize_resource_access

    for item in items:
        if item["document_version_id"]:
            version = u.one(
                "document_versions",
                id=item["document_version_id"],
                **(
                    {"owner_company_id": run["owner_company_id"]}
                    if run["owner_company_id"]
                    else {}
                ),
            )
            if not version or not version["file_ref_id"]:
                continue
            try:
                file_access(u, a, version["file_ref_id"])
                authorize_resource_access(
                    u, a, "document", version["document_id"], capability="read"
                )
            except AppError as error:
                if error.status in {403, 404}:
                    continue
                raise
        elif item["transcript_id"]:
            try:
                authorize_resource_access(
                    u, a, "transcript", item["transcript_id"], capability="read"
                )
            except AppError as error:
                if error.status in {403, 404}:
                    continue
                raise
        elif item["recording_id"]:
            try:
                authorize_resource_access(
                    u, a, "recording", item["recording_id"], capability="read"
                )
            except AppError as error:
                if error.status in {403, 404}:
                    continue
                raise
        visible.append(item)
    items = visible
    return page([input_dto(u, item) for item in items], q)


def collection_pending(
    u: UnitOfWork,
    run: dict,
    ignore_job: str | None = None,
    *,
    excluding: set[str] | None = None,
) -> bool:
    """실제 탐색과 PC 읽기 완료 판정. 명시 제외된 입력은 대기하지 않는다."""
    jobs = run_jobs(u, run["id"])
    if any(
        job["id"] != ignore_job
        and job["kind"] == "collect_document"
        and job["input_ref"].get("discover")
        and job["status"] != "succeeded"
        for job in jobs
    ):
        return True
    job_ids = {job["id"] for job in jobs}
    excluded = {
        item["id"]
        for item in u.rows("input_items", run_id=run["id"], status="excluded")
    }
    if excluding:
        excluded.update(excluding)
    actor = run.get("assignee_user_id") or run["owner_id"]
    for command in pc_commands_for_owner(u, actor):
        if command["job_id"] not in job_ids:
            continue
        if (
            command["action"] == "read"
            and command["target"].get("input_id") in excluded
        ):
            continue
        if command["status"] in {"pending", "claimed", "failed", "unknown", "expired"}:
            return True
    return False


def finalize_collection(
    u: UnitOfWork,
    run: dict,
    app: Runtime,
    ignore_job: str | None = None,
) -> bool:
    if run["input_selection_closed_at"] and not collection_pending(u, run, ignore_job):
        if not run["selection_finalized_at"]:
            finalize_selection(u, run["id"])
        current = run_by_id(u, run["id"])
        if "automatic" in current["settings_snapshot"]["input_modes"] and not any(
            i["source_kind"] in {"drive", "pc"} and i["status"] != "excluded"
            for i in u.rows("input_items", run_id=run["id"])
        ):
            block_collection(u, run)
        return True
    return False


def _exclude_input(u: UnitOfWork, input_id: str, actor: str) -> None:
    u.change(
        "input_items",
        {"id": input_id},
        status="excluded",
        excluded_at=u.timestamp,
        excluded_by=actor,
    )


def close_selection(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> str:
    r = run_access(u, p["run_id"], a, True)
    require_input_selection_editable(r)
    require(
        r["status"] in {"collecting", "blocked"}
        and r["generation_input_snapshot"] is None
    )
    inputs = [
        i for i in u.rows("input_items", run_id=r["id"]) if i["status"] != "excluded"
    ]
    recording_ids = set(b.get("excluded_recording_input_ids", []))
    excluded_ids = recording_ids | set(b.get("excluded_input_ids", []))
    eligible = {
        item["id"]: item["source_kind"]
        for item in inputs
        if item["status"] in {"valid", "failed"}
    }
    require(
        excluded_ids <= eligible.keys()
        and all(eligible[key] == "recording" for key in recording_ids),
        "INVALID_STATE",
        409,
        "자료 목록을 다시 확인해 주세요.",
    )
    inputs = [item for item in inputs if item["id"] not in excluded_ids]
    pending = collection_pending(u, r, excluding=excluded_ids)
    require(inputs or pending, "ALL_INPUTS_INVALID", 422)
    require(
        set(b["input_modes"]) <= set(r["settings_snapshot"]["input_modes"]),
        "VALIDATION_ERROR",
        422,
    )
    for input_id in excluded_ids:
        _exclude_input(u, input_id, a)
    close_input_selection(u, r, b["input_modes"], pending)
    return r["id"]


def _retry_recording(u: UnitOfWork, actor: str, item: dict, run: dict) -> dict:
    from app.modules.transcription import recording_access, recording_by_id

    recording = recording_by_id(u, item["recording_id"], lock=True)
    require(recording is not None, "RESOURCE_NOT_FOUND", 404)
    recording_access(u, recording["id"], actor, write=True, lock=True)
    require(
        recording["run_id"] == run["id"]
        and recording["status"] == "ready"
        and run["status"] in {"collecting", "blocked"}
        and run["generation_input_snapshot"] is None,
        "JOB_NOT_RETRYABLE",
    )
    return recording


def recording_retry_snapshot(
    u: UnitOfWork, actor: str, input_id: str
) -> list[dict] | None:
    from app.modules.transcription import audio_snapshot

    item, run = input_access(u, input_id, actor)
    if not item["recording_id"]:
        return None
    require(item["status"] == "failed")
    recording = _retry_recording(u, actor, item, run)
    jobs = target_jobs(u, recording["id"], kind="transcribe", live=False)
    if any(job["status"] == "unknown" for job in jobs) and u.one(
        "transcripts", recording_id=recording["id"], status="ready"
    ):
        # 저장된 결과만 복구하는 경로에는 원본 바이트가 필요하지 않다.
        return None
    return audio_snapshot(u, recording)


def resolve_input(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    verified_chunks: list[dict] | None = None,
) -> tuple[dict, str | None]:
    item, run = input_access(u, p["input_id"], a)
    ready_run = None
    if b["action"] == "exclude":
        _exclude_input(u, item["id"], a)
        if finalize_collection(u, run, app):
            ready_run = run["id"]
    else:
        require(item["status"] == "failed")
        if item["recording_id"]:
            from app.modules.transcription import audio_snapshot
            from app.modules.transcription.service import dictionary_for_run
            from app.modules.workflow import requeue_job

            recording = _retry_recording(u, a, item, run)
            require(
                not any(
                    job["status"] in {"pending", "retry_wait", "running"}
                    for job in target_jobs(
                        u, recording["id"], kind="transcribe", live=False
                    )
                ),
                "JOB_NOT_RETRYABLE",
            )
            existing = target_jobs(
                u, recording["id"], kind="transcribe", live=False, lock=True
            )
            unknown_jobs = [job for job in existing if job["status"] == "unknown"]
            require(len(unknown_jobs) <= 1, "JOB_NOT_RETRYABLE")
            unknown_job = unknown_jobs[0] if unknown_jobs else None
            if unknown_job:
                transcript = u.one(
                    "transcripts",
                    recording_id=recording["id"],
                    live=False,
                    lock=True,
                )
                if transcript:
                    require(
                        transcript["recording_id"] == recording["id"]
                        and transcript["status"] == "ready"
                        and recording["run_id"] == run["id"],
                        "JOB_NOT_RETRYABLE",
                    )
                    u.change(
                        "input_items",
                        {"id": item["id"]},
                        status="valid",
                        transcript_id=transcript["id"],
                        error_code=None,
                        error_info=None,
                    )
                    u.change(
                        "jobs",
                        {"id": unknown_job["id"]},
                        status="succeeded",
                        result_ref=transcript["id"],
                        error_code=None,
                        error_info=None,
                        next_reconcile_at=None,
                        next_dispatch_at=None,
                        next_attempt_at=None,
                        lease_owner=None,
                        lease_until=None,
                    )
                    unknown_attempt = u.one(
                        "job_attempts",
                        job_id=unknown_job["id"],
                        lease_epoch=unknown_job["lease_epoch"],
                        live=False,
                        lock=True,
                    )
                    if unknown_attempt:
                        attempt_error_info = unknown_attempt["error_info"] or {}
                        u.change(
                            "job_attempts",
                            {"id": unknown_attempt["id"]},
                            outcome="succeeded",
                            finished_at=unknown_attempt["finished_at"] or u.timestamp,
                            error_info={
                                **attempt_error_info,
                                "recovery_outcome": "existing_transcript_reconciled",
                            },
                        )
                    reopen_collection(u, run["id"])
                    finalize_collection(u, run, app)
                    return input_dto(u, u.get("input_items", item["id"])), run["id"]

                attempts = u.rows(
                    "job_attempts", job_id=unknown_job["id"], live=False, lock=True
                )
                safely_not_started = bool(attempts) and all(
                    attempt["effect_started_at"] is None
                    and not attempt["provider_result_ref"]
                    for attempt in attempts
                )
                require(
                    safely_not_started
                    and unknown_job["error_code"] == "RESULT_UNKNOWN",
                    "JOB_NOT_RETRYABLE",
                )
            require(
                verified_chunks is not None
                and audio_snapshot(u, recording) == verified_chunks,
                "JOB_NOT_RETRYABLE",
            )
            u.change(
                "input_items",
                {"id": item["id"]},
                status="acquiring",
                error_code=None,
                error_info=None,
            )
            failed_job = next(
                (job for job in existing if job["status"] == "failed"), None
            )
            if unknown_job:
                requeue_job(u, unknown_job)
            elif failed_job:
                require(failed_job["error_info"].get("retryable"), "JOB_NOT_RETRYABLE")
                requeue_job(u, failed_job)
            elif not existing:
                register_job(
                    u,
                    "transcribe",
                    recording["id"],
                    a,
                    workflow_id=run["workflow_id"],
                    run_id=run["id"],
                    input_ref={
                        "dictionary_version_id": dictionary_for_run(u, run),
                        "model_id": app.config.stt_model,
                        "model_revision": app.config.stt_model_revision,
                    },
                )
            else:
                require(False, "JOB_NOT_RETRYABLE")
            reopen_collection(u, run["id"])
            return input_dto(u, u.get("input_items", item["id"])), ready_run
        u.change(
            "input_items",
            {"id": item["id"]},
            status="selected",
            error_code=None,
            error_info=None,
        )
        if item["source_kind"] == "drive":
            source = owned_source(u, a, item["source_id"])
            require(source["status"] == "active", "SOURCE_ACCESS_FAILED", 422)
            u.change("input_items", {"id": item["id"]}, status="acquiring")
            register_job(
                u,
                "collect_document",
                item["id"],
                a,
                workflow_id=run["workflow_id"],
                run_id=run["id"],
                effect_key=f"collect_document:{item['id']}:{app.command_key}",
            )
        elif item["source_kind"] == "pc":
            from app.modules.workflow import (
                active_device,
                cancel_failed_reads,
                queue,
            )

            source = owned_source(u, a, item["source_id"])
            require(
                source["status"] == "active" and source["purpose"] == "input",
                "SOURCE_ACCESS_FAILED",
                422,
            )
            active_device(u, a, source["device_id"])
            cancel_failed_reads(u, a, source["id"], item["id"])
            u.change("input_items", {"id": item["id"]}, status="acquiring")
            reopen_collection(u, run["id"])
            queue(
                u,
                run,
                source,
                "read",
                {"relative_locator": item["external_id"], "input_id": item["id"]},
                recovery_key=app.command_key,
            )
    return input_dto(u, u.get("input_items", item["id"])), ready_run


def report_failure(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    item, run = input_access(u, p["input_id"], a)
    error = AppError(
        b["error_code"], 422, stage="input_collection", origin="client"
    ).info
    u.change(
        "input_items",
        {"id": item["id"]},
        status="failed",
        error_code=b["error_code"],
        error_info=error,
    )
    return input_dto(u, u.get("input_items", item["id"]))


def persist_document(
    u: UnitOfWork,
    app: Runtime,
    item: dict,
    run: dict,
    data: bytes,
    name: str,
    media: str,
    upload: dict | None = None,
    prepared_text: ExtractedDocument | None = None,
    prepared_object: PreparedObject | None = None,
    source_modified_at: datetime | None = None,
    initial_classification: str | None = None,
    expected_company_pc_designation_version: int | None = None,
    expected_company_pc_policy_version: int | None = None,
) -> dict:
    _validate_run_context(u, run)
    extracted = (
        prepared_text
        if prepared_text is not None
        else app.adapters.extract(data, name, media)
    )
    require(bool(extracted.text.strip()), "EXTRACTION_FAILED", 422)
    owner = run["owner_id"]
    company_id = run.get("owner_company_id")
    ownership = {"owner_id": owner}
    if company_id:
        actor = run.get("assignee_user_id")
        require(
            item["ownership_kind"] == "company"
            and item["ownership_company_id"] == company_id
            and item["ownership_user_id"] is None
            and item["source_kind"] in {"direct", "drive", "pc"}
            and actor,
            "RESOURCE_NOT_FOUND",
            404,
        )
        if item["source_kind"] == "direct":
            require(
                upload is not None
                and upload["owner_company_id"] == company_id
                and upload["actor_user_id"] == actor,
                "RESOURCE_NOT_FOUND",
                404,
            )
        elif item["source_kind"] in {"drive", "pc"}:
            source = owned_source(u, actor, item.get("source_id"))
            require(
                source["kind"] == item["source_kind"]
                and source["status"] == "active"
                and source["purpose"] == "input"
                and (item["source_kind"] != "pc" or source.get("device_id") is not None)
                and item.get("external_id"),
                "RESOURCE_NOT_FOUND",
                404,
            )
        ownership = {
            "owner_kind": "company",
            "owner_company_id": company_id,
            "created_by": actor,
            "expires_at": run["expires_at"],
        }
    doc = None
    if item["source_id"] and item["external_id"]:
        doc = u.one(
            "documents",
            owner_id=owner,
            source_id=item["source_id"],
            external_id=item["external_id"],
            lock=True,
        )
    if not doc:
        work_context = run.get("work_context")
        if isinstance(work_context, dict):
            work_context = dict(work_context)
        elif work_context is None and not company_id:
            work_context = {"kind": "personal"}
        doc = u.add(
            "documents",
            **ownership,
            work_context=work_context,
            source_id=item["source_id"],
            external_id=item["external_id"],
            title=name,
            tracked=False,
        )
        from app.modules.classification import create_from_source, initialize_policy

        context = run.get("work_context") or {}
        if company_id:
            policy_scope = ("company", company_id)
        elif context.get("kind") == "team":
            policy_scope = ("organization", context["org_id"])
        else:
            policy_scope = ("personal", owner)
        updated_by = run.get("assignee_user_id") or owner
        if initial_classification:
            initialize_policy(
                u, "document", doc["id"], initial_classification, updated_by
            )
        else:
            create_from_source(
                u,
                "document",
                doc["id"],
                item.get("source_id"),
                *policy_scope,
                updated_by,
                expected_designation_version=(expected_company_pc_designation_version),
                expected_policy_version=expected_company_pc_policy_version,
            )
    latest = (
        u.one("document_versions", id=doc["latest_version_id"])
        if doc["latest_version_id"]
        else None
    )
    if latest and latest["file_ref_id"]:
        old = file_dto(u, owned_file_ref(u, latest["file_ref_id"], owner))
        if old["sha256"] == sha(data):
            # 같은 원본 버전 재사용 시 새 논리 참조를 만들지 않는다.
            if upload:
                settle_reservation(u, upload, "committed", ref_id=latest["file_ref_id"])
            return latest
    vid = uid()
    ref = create_ref(
        u,
        app.storage,
        owner or run["assignee_user_id"],
        "source",
        vid,
        name,
        media,
        data,
        reservation=upload,
        prepared=prepared_object,
        company_id=company_id,
        expires_at=run["expires_at"] if company_id else None,
    )
    v = u.add(
        "document_versions",
        id=vid,
        **ownership,
        document_id=doc["id"],
        version_no=max(
            [
                x["version_no"]
                for x in u.rows("document_versions", document_id=doc["id"], live=False)
            ]
            or [0]
        )
        + 1,
        parent_version_id=doc["latest_version_id"],
        file_ref_id=ref["id"],
        extraction_version=extracted.extraction_version,
        extracted_text=extracted.text,
        extraction_metadata=extracted.metadata(media),
        source_modified_at=source_modified_at,
    )
    u.change("documents", {"id": doc["id"]}, latest_version_id=vid)
    return v


def _validate_run_context(u: UnitOfWork, run: dict) -> None:
    """문서 저장 전 실행과 업무의 소유권·맥락이 일치하는지 확인한다."""
    workflow_id = run.get("workflow_id")
    if not workflow_id:
        require(
            run.get("work_context") is None and run.get("owner_company_id") is None,
            "CLASSIFICATION_DENIED",
            403,
        )
        return

    from app.modules import workflow

    work = workflow.workflow_by_id(u, workflow_id)
    run_context = run.get("work_context")
    workflow_context = work.get("work_context")
    if run.get("owner_company_id") is None:
        if run_context is None:
            run_context = {"kind": "personal"}
        if workflow_context is None:
            workflow_context = {"kind": "personal"}
    valid_contexts = _valid_work_context(
        u, run_context, run.get("owner_company_id")
    ) and _valid_work_context(u, workflow_context, work.get("owner_company_id"))
    require(
        valid_contexts
        and run_context == workflow_context
        and run.get("owner_id") == work.get("owner_id")
        and run.get("owner_company_id") == work.get("owner_company_id"),
        "CLASSIFICATION_DENIED",
        403,
    )
    actor = run.get("assignee_user_id") or run.get("owner_id")
    require(actor is not None, "CLASSIFICATION_DENIED", 403)
    workflow.run_access(u, run["id"], actor, True)


def _valid_work_context(
    u: UnitOfWork, context: object, owner_company_id: str | None
) -> bool:
    if context is None:
        return owner_company_id is None
    try:
        validate(SCHEMAS["WorkContext"], context)
    except AppError:
        return False
    if not isinstance(context, dict):
        return False
    if context["kind"] == "company":
        if context["company_id"] != owner_company_id:
            return False
        return _active_context_team_matches(u, context.get("org_id"), owner_company_id)
    if context["kind"] == "team":
        return _active_context_team_matches(u, context["org_id"], owner_company_id)
    return context["kind"] == "personal" and owner_company_id is None


def _active_context_team_matches(
    u: UnitOfWork, org_id: str | None, owner_company_id: str | None
) -> bool:
    if org_id is None:
        return owner_company_id is not None
    from app.modules.auth import service_team_if_exists

    team = service_team_if_exists(u, org_id)
    return bool(
        team and team["retired_at"] is None and team["company_id"] == owner_company_id
    )


def parse_source_modified_at(value: str | None) -> datetime | None:
    if value is None:
        return None
    modified_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(modified_at.tzinfo is not None, "VALIDATION_ERROR", 422)
    return modified_at


def doc_version_dto(u: UnitOfWork, r: dict) -> dict:
    from app.modules.classification import policy_summary

    return dto(
        "DocumentVersion",
        r,
        file=file_dto(u, owned_file_ref(u, r["file_ref_id"], r["owner_id"]))
        if r["file_ref_id"]
        else None,
        classification=policy_summary(u, "document", r["document_id"]),
    )


def document_dto(u: UnitOfWork, row: dict, **extra: object) -> dict:
    """Return the document contract with its current classification summary."""
    from app.modules.classification import policy_summary

    return dto(
        "Document",
        row,
        classification=policy_summary(u, "document", row["id"]),
        **extra,
    )


def visible_document_versions(
    u: UnitOfWork,
    actor: str,
    *,
    reviewer_assignments: list[dict] = (),
    grants_by_role: dict[str, list[dict]] | None = None,
) -> dict[str, dict]:
    """Owned versions plus individual live review evidence, never folder access."""
    versions = {v["id"]: v for v in u.rows("document_versions", owner_id=actor)}
    grants_by_role = grants_by_role or {}
    for assignment in reviewer_assignments:
        workflow_id = assignment["workflow_id"]
        role = f"review:{workflow_id}"
        for grant in grants_by_role.get(role, []):
            try:
                ref = file_access(u, actor, grant["resource_id"], required_role=role)
            except AppError as error:
                if error.status == 404:
                    continue
                raise
            if ref["kind"] != "source":
                continue
            version = u.one(
                "document_versions", id=ref["resource_id"], file_ref_id=ref["id"]
            )
            if version:
                versions[version["id"]] = version
    from app.modules.classification import authorize_resource_access

    for version_id, version in list(versions.items()):
        try:
            authorize_resource_access(
                u, actor, "document", version["document_id"], capability="read"
            )
        except AppError as error:
            if error.status in {403, 404}:
                versions.pop(version_id)
                continue
            raise
    return versions


def deletion_version_ids(u: UnitOfWork, document_id: str) -> set[str]:
    """문서 삭제 영향 계산에 필요한 소유 버전 ID를 반환한다."""
    return {
        row["id"]
        for row in u.rows("document_versions", document_id=document_id, live=False)
    }


def documents_for_source(u: UnitOfWork, actor: str, source_id: str) -> list[dict]:
    """사용자가 보유한 자료 연결의 문서를 반환한다."""
    return u.rows("documents", source_id=source_id, owner_id=actor)


def owned_document(u: UnitOfWork, document_id: str, actor: str) -> dict:
    """사용자가 소유한 문서를 기본 live 조건으로 반환한다."""
    return u.owner("documents", document_id, actor)


def _previous_document_versions_used(
    item: dict, previous_version_ids: set[str]
) -> set[str]:
    return {
        reference["version_id"]
        for reference in item.get("source_refs", [])
        if reference["kind"] == "document"
        and reference["version_id"] in previous_version_ids
    }


def change_impacts(
    u: UnitOfWork,
    doc: dict,
    actor: str,
    versions: dict[str, dict],
    load_revisions: Callable[[], list[dict]],
) -> list[dict]:
    """Latest document version against actual frozen references, not title matching."""
    latest = doc["latest_version_id"]
    # A reviewer does not automatically gain access to later source versions.
    if not latest or latest not in versions or doc["owner_id"] != actor:
        return []
    previous = {
        v["id"]
        for v in versions.values()
        if v["document_id"] == doc["id"] and v["id"] != latest
    }
    if not previous:
        return []
    impacts = []
    for revision in load_revisions():
        section_ids = [
            item["id"]
            for item in revision["body"]["sections"]
            if _previous_document_versions_used(item, previous)
        ]
        followup_keys = [
            item["action_key"]
            for item in revision["body"]["followups"]
            if _previous_document_versions_used(item, previous)
        ]
        used = _previous_document_versions_used(revision, previous) | set().union(
            *(
                _previous_document_versions_used(item, previous)
                for item in revision["body"]["sections"] + revision["body"]["followups"]
            )
        )
        if used:
            impacts.append(
                {
                    "report_id": revision["report_id"],
                    "revision_id": revision["id"],
                    "section_ids": section_ids,
                    "followup_keys": followup_keys,
                    "used_version_ids": sorted(used),
                    "latest_version_id": latest,
                }
            )
    return sorted(impacts, key=lambda x: x["revision_id"])


def list_documents(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assignments: list[dict] = (),
    grants_by_role: dict[str, list[dict]] | None = None,
    load_revisions: Callable[[], list[dict]] = list,
    include_company_copy: bool = False,
) -> dict:
    from app.modules.classification import authorize_resource_access
    from app.modules.document.company_documents import copy_to_company_allowed

    versions = visible_document_versions(
        u, a, reviewer_assignments=reviewer_assignments, grants_by_role=grants_by_role
    )
    ids = {v["document_id"] for v in versions.values()}
    rows = []
    term = q.get("q", "")
    # An index hit is a candidate only. The live DB projection is re-authorized
    # and new records remain searchable while the asynchronous index catches up.
    hits = set()
    if term:
        try:
            hits = app.search.search(a, term)
        except Exception:
            import logging

            logging.getLogger("haejwo").warning(
                "document search projection unavailable; DB fallback"
            )
    indexed_documents = {versions[id]["document_id"] for id in hits if id in versions}
    for d in u.rows("documents"):
        if d["owner_id"] != a and d["id"] not in ids:
            continue
        try:
            authorize_resource_access(u, a, "document", d["id"], capability="read")
        except AppError as error:
            if error.status in {403, 404}:
                continue
            raise
        if term and d["id"] not in ids:
            continue
        if (
            term
            and d["id"] not in indexed_documents
            and term.casefold() not in d["title"].casefold()
        ):
            continue
        shared = d["owner_id"] != a
        if shared:
            d = {
                **d,
                "source_id": None,
                "tracked": False,
                "latest_version_id": d["latest_version_id"]
                if d["latest_version_id"] in versions
                else None,
            }
        rows.append(
            document_dto(
                u,
                d,
                **document_tracking_fields(u, d, shared=shared),
                change_impacts=change_impacts(u, d, a, versions, load_revisions),
                copy_to_company_allowed=copy_to_company_allowed(u, d, a)
                if include_company_copy
                else None,
            )
        )
    # Stable ID cursor; ranking must not change as indexing catches up.
    return page(sorted(rows, key=lambda d: d["id"]), q)


def track(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    r = u.owner("documents", p["document_id"], a)
    from app.modules.classification import authorize_resource_access

    authorize_resource_access(u, a, "document", r["id"], capability="read")
    u.change("documents", {"id": r["id"]}, tracked=b["tracked"])
    r = u.get("documents", r["id"])
    return document_dto(u, r, **document_tracking_fields(u, r))


def document_tracking_fields(
    u: UnitOfWork, doc: dict, *, shared: bool = False
) -> dict[str, object]:
    """Return the read-only tracking fields using the current source state."""
    if shared:
        return {"tracking_reason": None, "last_successful_check_at": None}

    last_success = doc.get("last_successful_check_at")
    if not doc["tracked"]:
        return {"tracking_reason": None, "last_successful_check_at": last_success}

    source = (
        source_for_user(u, doc["owner_id"], doc["source_id"])
        if doc["source_id"]
        else None
    )
    if not source or source["purpose"] != "input":
        return {
            "tracking_reason": "cannot_verify",
            "last_successful_check_at": last_success,
        }
    if source["status"] != "active":
        return {
            "tracking_reason": (
                "permission_required"
                if source["kind"] == "pc"
                else "integration_disconnected"
            ),
            "last_successful_check_at": last_success,
        }

    if source["kind"] == "pc":
        device = device_for_user(u, doc["owner_id"], source["device_id"])
        if device and device["revoked_at"]:
            return {
                "tracking_reason": "permission_required",
                "last_successful_check_at": last_success,
            }
        if not device or device["last_seen_at"] + timedelta(seconds=90) <= u.timestamp:
            return {
                "tracking_reason": "pc_offline",
                "last_successful_check_at": last_success,
            }
    elif source["kind"] == "drive":
        it = (
            auth_active_google_integration(u, doc["owner_id"], source["integration_id"])
            if source["integration_id"]
            else None
        )
        if not it:
            return {
                "tracking_reason": "integration_disconnected",
                "last_successful_check_at": last_success,
            }
        if (
            SCOPES["drive_read"] not in it["granted_scopes"]
            and "drive_read" not in it["granted_scopes"]
        ):
            return {
                "tracking_reason": "permission_required",
                "last_successful_check_at": last_success,
            }
    else:
        return {
            "tracking_reason": "cannot_verify",
            "last_successful_check_at": last_success,
        }

    jobs = target_jobs(u, doc["id"], kind="track_document")
    latest = max(jobs, key=lambda job: (job["created_at"], job["id"]), default=None)
    reason = None
    if latest and (
        latest["status"] in {"failed", "unknown", "retry_wait"}
        or (latest["status"] == "blocked" and latest["error_code"])
    ):
        reason = {
            "SOURCE_ACCESS_FAILED": "permission_required",
            "PC_PERMISSION_REVOKED": "permission_required",
            "OAUTH_SCOPE_REQUIRED": "permission_required",
        }.get(latest["error_code"], "cannot_verify")
    return {"tracking_reason": reason, "last_successful_check_at": last_success}


def list_versions(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assignments: list[dict] = (),
    grants_by_role: dict[str, list[dict]] | None = None,
) -> dict:
    document_id = p["document_id"]
    doc = u.one("documents", id=document_id)
    versions = [
        v
        for v in visible_document_versions(
            u,
            a,
            reviewer_assignments=reviewer_assignments,
            grants_by_role=grants_by_role,
        ).values()
        if v["document_id"] == document_id
    ]
    # The independent version is the permission authority after the parent
    # has become a minimum relation row. Never expose the cleared parent.
    require(bool(versions) or (doc and doc["owner_id"] == a), "RESOURCE_NOT_FOUND", 404)
    return page(
        [
            doc_version_dto(u, r)
            for r in sorted(versions, key=lambda r: (r["version_no"], r["id"]))
        ],
        q,
    )


def diff_text(left: str, right: str) -> list[dict[str, str]]:
    a, b = left.splitlines(), right.splitlines()
    changes = []
    for op, i, j, k, right_end in SequenceMatcher(a=a, b=b).get_opcodes():
        if op != "equal":
            changes.append(
                {
                    "kind": {
                        "replace": "modified",
                        "insert": "added",
                        "delete": "removed",
                    }[op],
                    "item_id": str(i),
                    "before": "\n".join(a[i:j]),
                    "after": "\n".join(b[k:right_end]),
                }
            )
    return changes


def diff_blocks(left: list[dict], right: list[dict]) -> list[dict[str, str]]:
    from collections import Counter

    before = {block["locator"]: block for block in left}
    after = {block["locator"]: block for block in right}
    changes = []
    old_paragraphs = [b for b in left if b["kind"] == "paragraph"]
    new_paragraphs = [b for b in right if b["kind"] == "paragraph"]
    old_counts = Counter(b["text"] for b in old_paragraphs)
    new_counts = Counter(b["text"] for b in new_paragraphs)
    # Match unique unchanged paragraphs by content before comparing positions.
    # Compare relative order so an inserted line alone does not make every
    # subsequent paragraph look moved. Repeated text remains positional.
    shared = {
        text for text, count in old_counts.items() if count == new_counts[text] == 1
    }
    old_order = [b["text"] for b in old_paragraphs if b["text"] in shared]
    new_order = [b["text"] for b in new_paragraphs if b["text"] in shared]
    old_rank = {text: index for index, text in enumerate(old_order)}
    new_rank = {text: index for index, text in enumerate(new_order)}
    positions = {b["text"]: b["locator"] for b in new_paragraphs if b["text"] in shared}
    for block in old_paragraphs:
        text = block["text"]
        if text not in shared:
            continue
        locator, target = block["locator"], positions[text]
        if old_rank[text] != new_rank[text]:
            changes.append(
                {
                    "kind": "moved",
                    "item_id": locator,
                    "before": locator,
                    "after": target,
                }
            )
        before.pop(locator)
        after.pop(target)
    for locator in dict.fromkeys([*before, *after]):
        old, new = before.get(locator), after.get(locator)
        if old == new:
            continue
        kind = "removed" if new is None else "added" if old is None else "modified"
        old_text = old["text"] if old else ""
        new_text = new["text"] if new else ""
        if old and new and old_text == new_text:
            # A merge can change without changing the visible cell text.
            def span(b):
                return f"{b.get('row_span', 1)}x{b.get('column_span', 1)}"

            if span(old) == span(new):
                continue
            old_text = f"{old_text} [{span(old)}]"
            new_text = f"{new_text} [{span(new)}]"
        changes.append(
            {"kind": kind, "item_id": locator, "before": old_text, "after": new_text}
        )
    return changes


def diff_document(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assignments: list[dict] = (),
    grants_by_role: dict[str, list[dict]] | None = None,
) -> dict:
    versions = visible_document_versions(
        u, a, reviewer_assignments=reviewer_assignments, grants_by_role=grants_by_role
    )
    left_version, r = versions.get(q["left_id"]), versions.get(q["right_id"])
    require(
        left_version
        and r
        and left_version["document_id"] == r["document_id"] == p["document_id"],
        "RESOURCE_NOT_FOUND",
        404,
    )
    base = {"left_id": left_version["id"], "right_id": r["id"]}
    if not left_version["extracted_text"] or not r["extracted_text"]:

        def facts(v):
            ref = file_access(u, a, v["file_ref_id"]) if v["file_ref_id"] else None
            blob = blob_for_ref(u, ref) if ref else None
            if not ref or not blob:
                return "파일 정보 없음"
            modified_at = (
                v["source_modified_at"].isoformat()
                if v["source_modified_at"]
                else "확인 불가"
            )
            return (
                f"파일명 {ref['filename']} / SHA-256 {blob['sha256']} / "
                f"{blob['size_bytes']} bytes / 원본 변경 시각 {modified_at}"
            )

        before, after = facts(left_version), facts(r)
        return {
            **base,
            "mode": "metadata",
            "changes": [
                {
                    "kind": "modified",
                    "item_id": "file",
                    "before": before,
                    "after": after,
                }
            ]
            if before != after
            else [],
            "limitation": "본문 추출 불가: 의미·표 구조 비교 없이 파일 정보만 비교합니다.",
        }
    left_meta, right_meta = (
        left_version["extraction_metadata"] or {},
        r["extraction_metadata"] or {},
    )
    if (
        left_version["extraction_version"] == r["extraction_version"] == "v2"
        and "blocks" in left_meta
        and "blocks" in right_meta
    ):
        limits = list(
            dict.fromkeys(
                [*left_meta.get("limitations", []), *right_meta.get("limitations", [])]
            )
        )
        return {
            **base,
            "mode": "paragraph",
            "changes": diff_blocks(left_meta["blocks"], right_meta["blocks"]),
            "limitation": "; ".join(limits)
            or "추출 위치 기준 비교; 원본 레이아웃 전체를 보증하지 않습니다.",
        }
    return {
        **base,
        "mode": "line",
        "changes": diff_text(left_version["extracted_text"], r["extracted_text"]),
        "limitation": "구형 추출 또는 구조 부재: 실제 표 셀·문단 위치는 확인할 수 없습니다.",
    }


def restore_context(
    u: UnitOfWork, a: str, b: dict, p: dict, *, lock: bool = False
) -> tuple[dict, dict, dict, dict]:
    d = u.owner("documents", p["document_id"], a, lock=lock)
    require(d["latest_version_id"] == b["expected_latest_id"], "REVISION_CONFLICT")
    v = u.owner("document_versions", b["source_version_id"], a)
    require(v["document_id"] == d["id"], "RESOURCE_NOT_FOUND", 404)
    ref = owned_file_ref(u, v["file_ref_id"], a)
    return d, v, ref, ref_snapshot(u, ref)


def restore_document(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    verified: tuple[tuple[str, str, str, str, str, int], bytes, PreparedObject]
    | None = None,
) -> dict:
    d, v, ref, snapshot = restore_context(u, a, b, p, lock=True)
    require(verified is not None and verified[0] == snapshot, "INVALID_STATE")
    data, prepared = verified[1:]
    vid = uid()
    newref = create_ref(
        u,
        app.storage,
        a,
        "source",
        vid,
        ref["filename"],
        ref["media_type"],
        data,
        prepared=prepared,
    )
    new = u.add(
        "document_versions",
        id=vid,
        owner_id=a,
        document_id=d["id"],
        version_no=max(
            x["version_no"]
            for x in u.rows("document_versions", document_id=d["id"], live=False)
        )
        + 1,
        parent_version_id=d["latest_version_id"],
        file_ref_id=newref["id"],
        extraction_version=v["extraction_version"],
        extracted_text=v["extracted_text"],
        extraction_metadata=v["extraction_metadata"],
    )
    u.change("documents", {"id": d["id"]}, latest_version_id=vid)
    return doc_version_dto(u, new)


def download(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    pc_write: bool = False,
    verified: dict[str, tuple[tuple[str, str, str, str, str, int], bytes]]
    | None = None,
) -> Response:
    ref = file_access(u, a, p["file_ref_id"], allow_pc_output=pc_write)
    from urllib.parse import quote

    require(verified is not None, "RESOURCE_NOT_FOUND", 404)
    content = read_ref(u, app.storage, ref, verified=verified)
    if (
        not pc_write
        and ref["kind"] in {"report_pdf", "recipient_pdf"}
        and ref["media_type"] == "application/pdf"
    ):
        from app.modules.document.pdf_watermark import watermark_pdf_copy

        user = u.get("users", a)
        content = watermark_pdf_copy(
            content,
            user["display_name"],
            datetime.now(timezone.utc),
            font_path=app.config.pdf_font_regular,
        )
    return Response(
        content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": (
                f"attachment; filename*=UTF-8''{quote(ref['filename'])}"
            ),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


OPERATIONS = {
    "reserveUpload": reserve_upload,
    "uploadContent": upload_content,
    "releaseUpload": release_upload,
    "attachInputUpload": attach_input,
    "reportInputFailure": report_failure,
    "setTracking": track,
    "restoreDocument": restore_document,
    "downloadFile": download,
}


def record_input_failure(u: UnitOfWork, input_id: str, info: dict) -> None:
    u.change(
        "input_items",
        {"id": input_id},
        status="failed",
        error_code=info["code"],
        error_info=info,
    )


def register_discovered_inputs(
    u: UnitOfWork,
    run: dict,
    source_id: str,
    files: list[dict],
    *,
    title_query: str = "",
) -> None:
    """Register new Drive inputs and their acquisition jobs in the same transaction."""
    actor = run.get("assignee_user_id") or run["owner_id"]
    require(actor, "RESOURCE_NOT_FOUND", 404)
    run_access(u, run["id"], actor, write=True)
    existing = u.rows("input_items", run_id=run["id"])
    query = title_query.strip().casefold()
    known_ids = {
        item["external_id"]
        for item in existing
        if item["source_id"] == source_id and item["external_id"]
    }
    new_by_id: dict[str, dict] = {}
    for file in files:
        file_id = file.get("id")
        filename = file.get("name")
        if (
            not isinstance(file_id, str)
            or not isinstance(filename, str)
            or query not in PurePosixPath(filename).name.casefold()
            or file_id in known_ids
        ):
            continue
        new_by_id.setdefault(file_id, file)
    new = list(new_by_id.values())
    require(
        len([item for item in existing if item["status"] != "excluded"]) + len(new)
        <= 20,
        "FILE_COUNT_LIMIT",
        413,
    )
    for file in new:
        ownership = (
            {
                "ownership_kind": "company",
                "ownership_company_id": run["owner_company_id"],
            }
            if run.get("owner_company_id")
            else {}
        )
        item = u.add(
            "input_items",
            run_id=run["id"],
            input_key=f"{source_id}:{file['id']}",
            source_kind="drive",
            source_id=source_id,
            external_id=file["id"],
            client_filename=file["name"],
            status="acquiring",
            **ownership,
        )
        register_job(
            u,
            "collect_document",
            item["id"],
            actor,
            workflow_id=run["workflow_id"],
            run_id=run["id"],
            input_ref={"automatic_input_collection": True},
        )


def freeze_input_version(u: UnitOfWork, item: dict) -> dict:
    from app.core.contracts import digest
    from app.modules.document.extraction import catalog

    version = u.get("document_versions", item["document_version_id"])
    snapshot = {
        "input_id": item["id"],
        "kind": "document",
        "version_id": version["id"],
        "extraction_version": version["extraction_version"],
        "locator": "본문",
        "catalog_digest": digest(catalog(version)),
    }
    if item["role_id"]:
        ref = owned_file_ref(u, version["file_ref_id"], version["owner_id"])
        snapshot.update(
            role_id=item["role_id"],
            source_format=input_format(ref["filename"], ref["media_type"]),
            source_snapshot=ref_snapshot(u, ref),
        )
    return snapshot


def resource_version_ids(u: UnitOfWork, document_id: str) -> tuple[str, ...]:
    """Return every stored version for a document, including retained history."""
    if not u.one("documents", id=document_id, live=False):
        return ()
    return tuple(
        version["id"]
        for version in u.rows("document_versions", document_id=document_id, live=False)
    )


def resource_run_ids(
    u: UnitOfWork,
    resource_kind: Literal["document", "recording", "transcript"],
    resource_id: str,
) -> tuple[str, ...] | None:
    """Return runs that referenced this resource through document-owned inputs."""
    if resource_kind == "document":
        version_ids = resource_version_ids(u, resource_id)
        if not version_ids:
            return ()
        items = [
            item
            for version_id in version_ids
            for item in u.rows(
                "input_items", document_version_id=version_id, live=False
            )
        ]
    elif resource_kind == "recording":
        items = u.rows("input_items", recording_id=resource_id, live=False)
    elif resource_kind == "transcript":
        items = u.rows("input_items", transcript_id=resource_id, live=False)
    else:
        raise ValueError("확인할 수 없는 입력 자료 종류입니다.")
    run_ids = set()
    for item in items:
        run_id = item.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            return None
        run_ids.add(run_id)
    return tuple(sorted(run_ids))
