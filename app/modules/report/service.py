from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Callable, Literal, Sequence

from app.core.contracts import (
    SCHEMAS,
    digest,
    dto,
    page,
    validate,
    validate_recipients,
)
from app.core.exceptions import AppError, require
from app.modules.auth import (
    active_user_by_id,
    authorize_company,
    company_authorization_revision,
    recipient_nicknames,
    require_followup_assignees,
    user_by_id,
)
from app.modules.document import input_item_by_id, version_by_id, version_if_exists
from app.modules.report import (
    flow_body,
    flow_generation,
    flow_history,
    sensitive_guard,
)
from app.modules.report.bound_document import bind as bind_flow_document
from app.modules.report.docx_output import fill_docx
from app.modules.report.flow_chart_projection import attach_chart_svgs
from app.modules.report.native_flow import RENDERER_KEY, document_facts
from app.modules.report.source_availability import recalculation_blocked_reason
from app.modules.report.template_body import (
    formal_template_body,
    keep_user_sections_blank,
    validate_generated_content,
)
from app.modules.settings import (
    public_template_schema,
    settings,
    template_asset_snapshot,
    template_by_id,
    tz,
    verify_template_assets,
)
from app.modules.transcription import (
    recording_by_id,
    recording_if_exists,
    transcript_by_id,
    transcript_if_exists,
)
from app.modules.workflow import (
    access,
    active_slot_for_owner,
    active_slot_for_run,
    actor_scope,
    end_waiting_run,
    next_report_run,
    register_job,
    report_generated,
    resume_editing,
    run_access,
    run_by_id,
    run_if_exists,
    run_period,
    target_jobs,
    workflow_by_id,
)
from app.modules.workflow import acquire as acquire
from app.platform.database.store import UnitOfWork, uid, utc
from app.platform.docx_output import DOCX_MAPPING, open_docx, parse_mapping
from app.platform.storage.company_grants import readable as company_resource_readable
from app.platform.storage.files import (
    create_ref,
    file_access,
    file_dto_for_id,
    file_ref_by_id,
    prepare_object,
    ref_snapshot,
    sha,
)

if TYPE_CHECKING:
    from app.bootstrap import Runtime
    from app.modules.report.calculations import CalculatedFacts
    from app.modules.report.server_print_layout import PrintLayoutProfile
    from app.platform.storage.files import PreparedObject


def revision_by_id(
    u: UnitOfWork, revision_id: str, *, owner_id: str | None = None, lock: bool = False
) -> dict:
    """보고서 버전을 식별자로 조회하고, 지정되면 소유자도 확인한다."""
    row = u.get("report_revisions", revision_id, lock=lock)
    require(owner_id is None or row["owner_id"] == owner_id, "RESOURCE_NOT_FOUND", 404)
    return row


def owned_revision(
    u: UnitOfWork, revision_id: str, owner_id: str, *, lock: bool = False
) -> dict:
    """보고서 버전 소유자를 확인하고 필요하면 같은 트랜잭션에서 잠근다."""
    return u.owner("report_revisions", revision_id, owner_id, lock=lock)


def expiring_revisions(u: UnitOfWork, expires_by: datetime) -> list[dict]:
    return u.revision_rows(
        "id", "owner_id", "workflow_id", "expires_at", expires_by=expires_by
    )


def revisions_for_owner(u: UnitOfWork, owner_id: str) -> list[dict]:
    return u.revision_rows("id", "report_id", "body", "source_refs", owner_id=owner_id)


def report_by_id(u: UnitOfWork, report_id: str, *, lock: bool = False) -> dict:
    return u.get("reports", report_id, lock=lock)


def owned_report(u: UnitOfWork, report_id: str, owner_id: str) -> dict:
    """사용자가 소유한 보고서를 기본 live 조건으로 반환한다."""
    return u.owner("reports", report_id, owner_id)


def output_by_id(u: UnitOfWork, output_id: str) -> dict:
    return u.get("report_outputs", output_id)


def outputs_for_revision(
    u: UnitOfWork, revision_id: str, *, config_digest: str | None = None
) -> list[dict]:
    filters = {"revision_id": revision_id}
    if config_digest is not None:
        filters["config_digest"] = config_digest
    return u.rows("report_outputs", **filters)


def has_output(u: UnitOfWork, revision_id: str, audience_key: str) -> bool:
    return (
        u.one("report_outputs", revision_id=revision_id, audience_key=audience_key)
        is not None
    )


def has_file_ref(u: UnitOfWork, file_ref_id: str, *, live: bool = False) -> bool:
    return u.one("report_outputs", file_ref_id=file_ref_id, live=live) is not None


def revisions_for_report(u: UnitOfWork, report_id: str) -> list[dict]:
    return u.revision_rows(
        "id", "report_id", "run_id", "parent_revision_id", report_id=report_id
    )


def checks_for_revision(u: UnitOfWork, revision_id: str) -> list[dict]:
    return u.rows("report_checks", revision_id=revision_id)


def activate_waiting_session(u: UnitOfWork, edit_id: str) -> None:
    u.change(
        "edit_sessions",
        {"id": edit_id},
        status="editing",
        last_heartbeat_at=u.timestamp,
    )


def cancel_run_edits(u: UnitOfWork, run_id: str) -> None:
    for edit in u.rows("edit_sessions", run_id=run_id):
        if edit["status"] in {"editing", "waiting_slot", "awaiting_choice"}:
            u.change(
                "edit_sessions",
                {"id": edit["id"]},
                status="cancelled",
                draft_body=None,
                dirty=False,
            )


def mark_approval_conflict(u: UnitOfWork, report_id: str, approval_id: str) -> None:
    for edit in u.rows("edit_sessions", report_id=report_id, status="editing"):
        u.change(
            "edit_sessions",
            {"id": edit["id"]},
            status="awaiting_choice",
            approval_conflict_id=approval_id,
        )


def expire_edit_sessions(u: UnitOfWork) -> None:
    from app.modules.workflow import end_waiting_run

    for edit in u.rows("edit_sessions", live=False):
        if edit["expires_at"] > u.timestamp:
            continue
        if edit["status"] in {"editing", "waiting_slot", "awaiting_choice"}:
            if edit["status"] == "waiting_slot" and edit["run_id"]:
                end_waiting_run(u, edit["run_id"])
            u.change(
                "edit_sessions",
                {"id": edit["id"]},
                status="expired",
                draft_body=None,
                dirty=False,
            )
            u.bump(edit["user_id"])
        elif edit["draft_body"] is not None:
            u.change("edit_sessions", {"id": edit["id"]}, draft_body=None, dirty=False)


def invalidate_revision(u: UnitOfWork, revision_id: str) -> None:
    u.change("reports", {"latest_revision_id": revision_id}, latest_revision_id=None)
    for edit in u.rows("edit_sessions", base_revision_id=revision_id, live=False):
        u.change(
            "edit_sessions",
            {"id": edit["id"]},
            status="cancelled",
            draft_body=None,
            dirty=False,
        )


def deletion_impact(
    u: UnitOfWork, actor: str, document_version_ids: set[str]
) -> list[str]:
    """원본 문서 버전을 참조하는 사용자의 보고서 revision ID를 반환한다."""
    if not document_version_ids:
        return []
    return sorted(
        revision["id"]
        for revision in u.revision_rows("id", "source_refs", owner_id=actor)
        if any(
            ref.get("kind") == "document"
            and ref.get("version_id") in document_version_ids
            for ref in revision["source_refs"] or []
        )
    )


def backup_restore_context(u: UnitOfWork, actor: str, data: dict) -> dict:
    """백업 복원에 필요한 보고서 소유 데이터와 충돌 상태를 잠근다."""
    report = u.one("reports", id=data["report_id"], lock=True, live=False)
    existing = u.one("report_revisions", id=data["revision_id"], lock=True, live=False)
    collisions = [
        row
        for row in u.rows(
            "report_revisions",
            report_id=data["report_id"],
            owner_id=actor,
            version_no=data["version_no"],
        )
        if row["id"] != data["revision_id"]
    ]
    return {
        "report": report,
        "revision": existing,
        "collisions": collisions,
    }


def report_for_workflow(
    u: UnitOfWork, workflow_id: str, *, live: bool = True
) -> dict | None:
    return u.one("reports", workflow_id=workflow_id, live=live)


def has_dirty_edit_session(u: UnitOfWork, report_id: str) -> bool:
    return any(
        edit["dirty"] and edit["status"] == "editing"
        for edit in u.rows("edit_sessions", report_id=report_id)
    )


def has_active_edit_session(u: UnitOfWork, report_id: str) -> bool:
    return any(
        edit["status"] == "editing"
        and (
            edit["dirty"]
            or (
                edit["last_heartbeat_at"]
                and (u.timestamp - utc(edit["last_heartbeat_at"])).total_seconds() < 30
            )
        )
        for edit in u.rows("edit_sessions", report_id=report_id)
    )


def waiting_edit_for_run(u: UnitOfWork, run_id: str) -> dict | None:
    """실행 대기열에 있는 편집 세션을 반환한다."""
    return u.one("edit_sessions", run_id=run_id, status="waiting_slot")


def expiring_edit_sessions(
    u: UnitOfWork, resource_kind: str, resource_id: str
) -> list[dict]:
    column = {
        "report_revisions": "base_revision_id",
        "reports": "report_id",
        "workflow_runs": "run_id",
    }.get(resource_kind)
    if column is None:
        return []
    return u.rows("edit_sessions", live=False, **{column: resource_id})


def backup_snapshot(
    u: UnitOfWork,
    revision_id: str,
    owner_id: str | None,
    *,
    company_id: str | None = None,
) -> tuple[tuple[str, str, str, str, str, int] | None, bytes, dict]:
    """보고서 버전과 현재 전체 PDF를 백업용 스냅샷으로 고정한다."""
    if company_id is None:
        revision = u.owner("report_revisions", revision_id, owner_id)
    else:
        revision = revision_by_id(u, revision_id)
        require(revision["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
    output = u.one("report_outputs", revision_id=revision["id"], audience_key="full")
    pdf_snapshot = None
    personal_finalization = None
    if output is None:
        personal_finalization = u.one(
            "personal_finalizations", revision_id=revision_id, owner_id=owner_id
        )
        require(
            company_id is None and personal_finalization is not None,
            "INVALID_STATE",
        )
    else:
        pdf = file_ref_by_id(u, output["file_ref_id"])
        require(
            pdf["owner_company_id"] == company_id and pdf["owner_id"] == owner_id,
            "BACKUP_INVALID",
            422,
        )
        pdf_snapshot = ref_snapshot(u, pdf)
    data, facts = _backup_payload(
        u,
        revision,
        owner_id,
        company_id,
        pdf_snapshot[-2] if pdf_snapshot is not None else None,
        personal_finalization=personal_finalization,
    )
    return pdf_snapshot, data, facts


def backup_payload_for_company_pdf(
    u: UnitOfWork,
    revision_id: str,
    company_id: str,
    pdf_sha256: str,
) -> tuple[bytes, dict]:
    """Build recovery facts for a privately staged company PDF without creating refs."""
    require(
        len(pdf_sha256) == 64
        and all(character in "0123456789abcdef" for character in pdf_sha256),
        "BACKUP_INVALID",
        422,
    )
    revision = revision_by_id(u, revision_id)
    require(revision["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
    return _backup_payload(
        u,
        revision,
        None,
        company_id,
        pdf_sha256,
        personal_finalization=None,
    )


def _backup_payload(
    u: UnitOfWork,
    revision: dict,
    owner_id: str | None,
    company_id: str | None,
    pdf_sha256: str | None,
    *,
    personal_finalization: dict | None,
) -> tuple[bytes, dict]:
    revision_id = revision["id"]
    report = u.get("reports", revision["report_id"])
    period = run_period(u, revision["run_id"]) if revision["run_id"] else None
    body = {
        "report_id": revision["report_id"],
        "revision_id": revision["id"],
        "version_no": revision["version_no"],
        "parent_revision_id": revision["parent_revision_id"],
        "title": revision["title"],
        "body": revision["body"],
        "source_refs": revision["source_refs"],
        "workflow_id": revision["workflow_id"],
        "template_id": revision["template_id"],
        "known_max_version": report["known_max_version"],
        "period_start": period[0].isoformat() if period else None,
        "period_end": period[1].isoformat() if period else None,
    }
    data = json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
    facts = {
        "owner_id": owner_id,
        "revision_id": revision_id,
        "pdf_sha256": pdf_sha256,
        "json_sha256": sha(data),
    }
    is_flow = flow_body.is_flow(revision["body"])
    if company_id is not None or (
        personal_finalization is not None and revision["template_id"]
    ):
        template = template_by_id(
            u,
            revision["template_id"],
            owner_id or revision["created_by"],
            company_id=company_id,
        )
        facts.update(
            body_format=flow_body.BODY_FORMAT if is_flow else "legacy_sections",
            template_id=revision["template_id"],
            expires_at=revision["expires_at"].isoformat(),
            template_definition_digest=digest(
                public_template_schema(template["schema"])
            ),
        )
    if company_id is not None:
        facts.update(owner_kind="company", owner_company_id=company_id)
    return data, facts


def ensure_restored_report(
    u: UnitOfWork,
    report_id: str,
    workflow_id: str,
    actor: str,
    version_no: int,
    known_max_version: int | None,
    report: dict | None,
) -> tuple[dict, int]:
    known = max(
        [
            version_no,
            known_max_version or 0,
            (report["known_max_version"] or 0) if report else 0,
        ]
        + [
            row["version_no"] or 0
            for row in u.revision_rows("version_no", report_id=report_id, live=False)
        ]
    )
    if not report:
        report = u.add(
            "reports",
            id=report_id,
            owner_id=actor,
            workflow_id=workflow_id,
            known_max_version=known,
            state_version=1,
        )
    elif report["access_state"] == "purged":
        u.change(
            "reports",
            {"id": report_id},
            owner_id=actor,
            workflow_id=workflow_id,
            known_max_version=known,
            state_version=1,
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )
        report = u.get("reports", report_id)
    return report, known


def retain_known_version(u: UnitOfWork, report_id: str, known: int) -> None:
    u.change("reports", {"id": report_id}, known_max_version=known)


def register_restored_revision(
    u: UnitOfWork,
    actor: str,
    data: dict,
    report: dict,
    run: dict,
    template_id: str | None,
    config: dict,
    existing: dict | None,
    known: int,
) -> None:
    parent = (
        u.one(
            "report_revisions",
            id=data["parent_revision_id"],
            report_id=report["id"],
            owner_id=actor,
        )
        if data.get("parent_revision_id")
        else None
    )
    fields = dict(
        owner_id=actor,
        workflow_id=report["workflow_id"],
        report_id=report["id"],
        run_id=run["id"],
        version_no=data["version_no"],
        parent_revision_id=parent["id"] if parent else None,
        title=data["title"],
        body=data["body"],
        template_id=template_id,
        source_refs=data["source_refs"],
        delivery_config=config,
        created_by=actor,
        model_meta={"restored_backup": True},
    )
    if existing:
        require(existing["access_state"] == "purged", "BACKUP_INVALID", 422)
        u.change(
            "report_revisions",
            {"id": existing["id"]},
            **fields,
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )
    else:
        u.add("report_revisions", id=data["revision_id"], **fields)
    retain_known_version(u, report["id"], known)


def report_access(
    u: UnitOfWork,
    id: str,
    a: str,
    write: bool = False,
    *,
    lock: bool | None = None,
    reviewer_assigned: bool = False,
) -> dict:
    lock_report = write if lock is None else lock
    r = u.get("reports", id)
    if company_id := r["owner_company_id"]:
        _, member = authorize_company(u, company_id, a)
        work = workflow_by_id(u, r["workflow_id"])
        require(work["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
        require(
            member["is_admin"]
            or work["assignee_user_id"] == a
            or reviewer_assigned
            or company_resource_readable(u, company_id, "report", id, a),
            "RESOURCE_NOT_FOUND",
            404,
        )
        require(not write, "INVALID_STATE")
        from app.modules.classification import (
            authorize_report_review_read,
            authorize_resource_access,
        )

        if reviewer_assigned:
            authorize_report_review_read(u, a, id)
        else:
            authorize_resource_access(u, a, "report", id, "read")
        return r
    if write and lock_report:
        user_by_id(u, r["owner_id"], lock=True)
        r = u.get("reports", id, lock=True)
    if write:
        access(u, r["workflow_id"], a, True)
    else:
        require(
            active_user_by_id(u, r["owner_id"]) is not None,
            "RESOURCE_NOT_FOUND",
            404,
        )
        if r["owner_id"] != a:
            require(
                reviewer_assigned,
                "RESOURCE_NOT_FOUND",
                404,
            )
    from app.modules.classification import authorize_resource_access

    authorize_resource_access(u, a, "report", id, "read")
    return r


def revision_access(
    u: UnitOfWork,
    id: str,
    a: str,
    write: bool = False,
    *,
    reviewer_assigned: bool = False,
    company_review: bool = False,
) -> dict:
    r = u.get("report_revisions", id)
    if r["owner_company_id"]:
        if company_review:
            owner = review_report_access(u, r["report_id"], a)
        else:
            owner = report_access(
                u, r["report_id"], a, reviewer_assigned=reviewer_assigned
            )
            require(not write, "INVALID_STATE")
        require(
            owner["owner_company_id"] == r["owner_company_id"],
            "RESOURCE_NOT_FOUND",
            404,
        )
        from app.modules.classification import authorize_resource_access

        authorize_resource_access(u, a, "report", r["report_id"], "read")
        return r
    if r["owner_id"] != a:
        require(
            not write and reviewer_assigned,
            "RESOURCE_NOT_FOUND",
            404,
        )
    require(
        active_user_by_id(u, r["owner_id"]) is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )
    from app.modules.classification import authorize_resource_access

    authorize_resource_access(u, a, "report", r["report_id"], "read")
    return r


def review_report_access(
    u: UnitOfWork, report_id: str, actor: str, *, lock: bool = True
) -> dict:
    report = report_by_id(u, report_id)
    if not report["owner_company_id"]:
        return report_access(u, report_id, actor, True, lock=lock)
    workflow = workflow_by_id(u, report["workflow_id"])
    require(
        workflow["owner_company_id"] == report["owner_company_id"],
        "RESOURCE_NOT_FOUND",
        404,
    )
    company, _ = authorize_company(u, report["owner_company_id"], actor, write=lock)
    require(
        company["status"] == "active" and workflow["assignee_user_id"] == actor,
        "RESOURCE_NOT_FOUND",
        404,
    )
    return report_by_id(u, report_id, lock=lock)


def version_label(num: int, mode: str) -> str:
    if mode == "numeric":
        return f"v{num}"
    return "최" * num if num <= 20 else f"최 x {num}"


def revision_completion_policy(
    u: UnitOfWork,
    revision: dict,
    run_lookup: Callable[[UnitOfWork, str], dict | None] = run_if_exists,
) -> str | None:
    if revision.get("completion_policy"):
        return revision["completion_policy"]
    run = run_lookup(u, revision["run_id"]) if revision["run_id"] else None
    return run["completion_policy"] if run else None


def require_independent_review(u: UnitOfWork, revision: dict) -> None:
    require(
        revision_completion_policy(u, revision) != "private_finalize", "INVALID_STATE"
    )


def flow_definition(u: UnitOfWork, revision: dict) -> dict:
    require(revision["template_id"], "INVALID_STATE")
    template = template_by_id(
        u,
        revision["template_id"],
        revision["owner_id"],
        company_id=revision["owner_company_id"],
    )
    definition = template["schema"]
    require(definition.get("definition_format") == "flow_v2", "INVALID_STATE")
    return definition


def _flow_revision_dto(
    u: UnitOfWork,
    revision: dict,
    actor: str,
    display: str,
    *,
    flow_review_authorized: bool,
    font_paths: tuple[str, str] | None = None,
) -> dict:
    company_id = revision["owner_company_id"]
    run = run_by_id(u, revision["run_id"])
    editor = revision["owner_id"] == actor
    if company_id:
        company, _ = authorize_company(u, company_id, actor)
        editor = (
            company["status"] == "active"
            and run["assignee_user_id"] == actor
            and bool(active_slot_for_run(u, actor, run["id"]))
        )
    require(editor or flow_review_authorized or company_id, "RESOURCE_NOT_FOUND", 404)
    document = bind_flow_document(
        flow_definition(u, revision),
        revision["body"],
        revision_id=revision["id"],
        template_id=revision["template_id"],
        editable=editor,
    )
    if font_paths:
        attach_chart_svgs(document, font_paths)
    return dto(
        "Revision",
        revision,
        display_label=display,
        completion_policy=run["completion_policy"] or "independent_review",
        actor_scope=actor_scope(u, run) if editor or company_id else None,
        body=revision["body"] if editor else None,
        access_mode="editor" if editor else "projected",
        document=document,
    )


def revision_dto(
    u: UnitOfWork,
    r: dict,
    a: str,
    *,
    reviewer_assigned: bool = False,
    flow_review_authorized: bool = False,
    include_source_status: bool = False,
    font_paths: tuple[str, str] | None = None,
    version_display: str | None = None,
    run_lookup: Callable[[UnitOfWork, str], dict | None] = run_if_exists,
) -> dict:
    reason = (
        recalculation_blocked_reason(u, r, a, run_lookup)
        if include_source_status
        else None
    )
    display = version_label(
        r["version_no"],
        version_display
        if version_display is not None
        else settings(u, a)["version_display"],
    )
    if flow_body.is_flow(r["body"]):
        result = _flow_revision_dto(
            u,
            r,
            a,
            display,
            flow_review_authorized=flow_review_authorized,
            font_paths=font_paths,
        )
        if reason:
            result["recalculation_blocked_reason"] = reason
        return result
    result = dto(
        "Revision",
        r,
        # The filtered body is assembled below before response encoding.
        body=None,
        display_label=display,
        recalculation_blocked_reason=reason,
        completion_policy=revision_completion_policy(u, r, run_lookup),
        actor_scope=actor_scope(u, workflow_by_id(u, r["workflow_id"]))
        if r["owner_company_id"]
        else None,
    )
    role = (
        f"review:{r['workflow_id']}"
        if not r["owner_company_id"] and r["owner_id"] != a
        else None
    )

    def visible_refs(refs: list[dict]) -> list[dict]:
        visible = []
        for ref in refs:
            if ref["kind"] == "document":
                version = version_if_exists(u, ref["version_id"])
                if not version or not version["file_ref_id"]:
                    continue
                try:
                    file_access(
                        u,
                        a,
                        version["file_ref_id"],
                        required_role=role,
                    )
                except AppError as error:
                    if error.info["code"] == "RESOURCE_NOT_FOUND":
                        continue
                    raise
            elif ref["kind"] == "transcript":
                transcript = transcript_if_exists(u, ref["version_id"])
                if not transcript:
                    continue
                recording = recording_if_exists(u, transcript["recording_id"])
                if not recording:
                    continue
                try:
                    run_access(
                        u,
                        recording["run_id"],
                        a,
                        reviewer_assigned=reviewer_assigned,
                    )
                except AppError as error:
                    if error.info["code"] == "RESOURCE_NOT_FOUND":
                        continue
                    raise
            else:
                continue
            visible.append(ref)
        return visible

    body = r["body"]
    result["body"] = {
        **body,
        "sections": [
            {**item, "source_refs": visible_refs(item.get("source_refs", []))}
            for item in body["sections"]
        ],
        "followups": [
            {**item, "source_refs": visible_refs(item.get("source_refs", []))}
            for item in body["followups"]
        ],
    }
    return result


def get_report(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assigned: bool = False,
    reviewer_assignment: dict | None = None,
) -> dict:
    r = report_access(u, p["report_id"], a, reviewer_assigned=reviewer_assigned)
    from app.modules.classification import policy_summary

    classification = policy_summary(u, "report", r["id"])
    v = (
        u.one("report_revisions", id=r["latest_revision_id"])
        if r["latest_revision_id"]
        else None
    )
    return dto(
        "Report",
        r,
        current_revision=(
            revision_dto(
                u,
                v,
                a,
                reviewer_assigned=reviewer_assigned,
                include_source_status=True,
                font_paths=(app.config.pdf_font_regular, app.config.pdf_font_bold),
            )
            if v
            else None
        ),
        latest_revision_id=v["id"] if v else None,
        reviewer_assignment=reviewer_assignment,
        classification=classification,
    )


def get_revision(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assigned: bool = False,
) -> dict:
    return revision_dto(
        u,
        revision_access(u, p["revision_id"], a, reviewer_assigned=reviewer_assigned),
        a,
        reviewer_assigned=reviewer_assigned,
        include_source_status=True,
        font_paths=(app.config.pdf_font_regular, app.config.pdf_font_bold),
    )


def list_revisions(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assigned: bool = False,
) -> dict:
    r = report_access(u, p["report_id"], a, reviewer_assigned=reviewer_assigned)
    ordered = sorted(
        u.revision_rows("id", "version_no", report_id=r["id"]),
        key=lambda row: row["version_no"],
    )
    result = page(ordered, q)
    ids = [row["id"] for row in result["items"]]
    versions = {row["id"]: row for row in u.revision_rows(ids=ids, report_id=r["id"])}
    require(len(versions) == len(ids), "RESOURCE_NOT_FOUND", 404)
    if not ids:
        return result
    from functools import cache

    run_lookup = cache(run_if_exists)
    version_display = settings(u, a)["version_display"]
    result["items"] = [
        revision_dto(
            u,
            versions[identity],
            a,
            reviewer_assigned=reviewer_assigned,
            version_display=version_display,
            run_lookup=run_lookup,
            include_source_status=True,
            font_paths=(app.config.pdf_font_regular, app.config.pdf_font_bold),
        )
        for identity in ids
    ]
    return result


def sources(u: UnitOfWork, r: dict) -> list[dict]:
    result = []
    snapshot = r["generation_input_snapshot"]
    require("inputs" in snapshot, "INVALID_STATE")
    for ref in snapshot["inputs"]:
        item = input_item_by_id(u, ref["input_id"])
        require(item["run_id"] == r["id"] and item["status"] == "valid")
        if ref["kind"] == "document":
            require(item["document_version_id"] == ref["version_id"])
            v = version_by_id(u, ref["version_id"])
            require(
                v["owner_id"] == r["owner_id"]
                and v["owner_company_id"] == r["owner_company_id"]
                and bool(v["extracted_text"])
                and v["extraction_version"] == ref["extraction_version"]
            )
            if r["owner_company_id"]:
                ref_row = file_access(u, r["assignee_user_id"], v["file_ref_id"])
                require(ref_row["owner_company_id"] == r["owner_company_id"])
            else:
                file_ref_by_id(u, v["file_ref_id"])
            from app.modules.document import catalog

            blocks = (
                catalog(v)
                if "catalog_digest" in ref
                else [{"locator": ref["locator"], "text": v["extracted_text"]}]
            )
            require(
                "catalog_digest" not in ref or digest(blocks) == ref["catalog_digest"],
                "INVALID_STATE",
            )
            result.extend(
                {
                    "kind": "document",
                    "version_id": v["id"],
                    **block,
                    "extraction_version": v["extraction_version"],
                }
                for block in blocks
            )
        else:
            require(item["transcript_id"] == ref["version_id"])
            v = transcript_by_id(u, ref["version_id"])
            recording = recording_by_id(u, v["recording_id"])
            require(
                recording["owner_id"] == r["owner_id"]
                and recording["owner_company_id"] == r["owner_company_id"]
                and (r["owner_company_id"] is None or recording["run_id"] == r["id"])
                and v["dictionary_version_id"] == ref["dictionary_version_id"]
                and bool(v["corrected_text"])
            )
            from app.modules.transcription import transcript_catalog

            blocks = (
                transcript_catalog(v["segments"], recording["duration_ms"])
                if "catalog_digest" in ref
                else [{"locator": ref["locator"], "text": v["corrected_text"]}]
            )
            require(
                "catalog_digest" not in ref or digest(blocks) == ref["catalog_digest"],
                "INVALID_STATE",
            )
            result.extend(
                {"kind": "transcript", "version_id": v["id"], **block}
                for block in blocks
            )
    return result


def _revision_source_ref_is_accessible(
    u: UnitOfWork,
    revision: dict,
    ref: dict,
    actor_id: str,
    reviewer_assigned: bool,
) -> bool:
    if not source_allowed(ref, allowed_sources(revision["source_refs"] or [])):
        return False

    if ref["kind"] == "document":
        version = version_if_exists(u, ref["version_id"])
        if (
            not version
            or version["owner_id"] != revision["owner_id"]
            or not version["file_ref_id"]
            or (
                ref.get("extraction_version")
                and ref["extraction_version"] != version["extraction_version"]
            )
        ):
            return False
        role = (
            f"review:{revision['workflow_id']}"
            if actor_id != revision["owner_id"]
            else None
        )
        try:
            file_access(u, actor_id, version["file_ref_id"], required_role=role)
        except AppError as error:
            if error.info["code"] == "RESOURCE_NOT_FOUND":
                return False
            raise
        return True

    if ref["kind"] != "transcript":
        return False
    transcript = transcript_if_exists(u, ref["version_id"])
    if not transcript:
        return False
    recording = recording_if_exists(u, transcript["recording_id"])
    if (
        not recording
        or recording["owner_id"] != revision["owner_id"]
        or recording["owner_company_id"] != revision["owner_company_id"]
    ):
        return False
    try:
        run_access(
            u,
            recording["run_id"],
            actor_id,
            reviewer_assigned=reviewer_assigned,
        )
    except AppError as error:
        if error.info["code"] == "RESOURCE_NOT_FOUND":
            return False
        raise
    return True


def accessible_revision_source_refs(
    u: UnitOfWork,
    revision: dict,
    refs: list[dict],
    actor_id: str,
    reviewer_assigned: bool,
) -> list[dict]:
    return [
        ref
        for ref in refs
        if all(ref.get(field) for field in ("kind", "version_id", "locator"))
        and _revision_source_ref_is_accessible(
            u, revision, ref, actor_id, reviewer_assigned
        )
    ]


def revision_document_source_text(
    u: UnitOfWork, revision: dict, ref: dict, actor_id: str
) -> str | None:
    if not _revision_source_ref_is_accessible(u, revision, ref, actor_id, False):
        return None
    version = version_if_exists(u, ref["version_id"])
    if not version or not version["extracted_text"]:
        return None

    if ref["locator"] == "본문":
        return version["extracted_text"]
    from app.modules.document import catalog

    return next(
        (
            block["text"]
            for block in catalog(version)
            if block["locator"] == ref["locator"]
        ),
        None,
    )


def revision_transcript_source_text(
    u: UnitOfWork,
    revision: dict,
    ref: dict,
    actor_id: str,
    reviewer_assigned: bool,
) -> str | None:
    if not _revision_source_ref_is_accessible(
        u, revision, ref, actor_id, reviewer_assigned
    ):
        return None
    transcript = transcript_if_exists(u, ref["version_id"])
    if not transcript or not transcript["corrected_text"]:
        return None
    recording = recording_if_exists(u, transcript["recording_id"])
    if not recording:
        return None

    if ref["locator"] == "전사 구간":
        return transcript["corrected_text"]
    from app.modules.transcription import transcript_catalog

    return next(
        (
            block["text"]
            for block in transcript_catalog(
                transcript["segments"], recording["duration_ms"]
            )
            if block["locator"] == ref["locator"]
        ),
        None,
    )


def safety_findings_for_revision(
    u: UnitOfWork,
    revision_id: str,
    allowed_domains: str,
    *,
    actor_id: str,
    reviewer_assigned: bool = False,
) -> list[dict]:
    """현재 정식 버전의 서버 안전 경고를 AI 검수와 분리해 계산한다."""
    from app.modules.report.content_warnings import (
        detect_content_warnings,
        parse_allowed_domains,
    )

    revision = u.get("report_revisions", revision_id)
    source_texts = []
    for ref in revision["source_refs"] or []:
        if not all(ref.get(field) for field in ("kind", "version_id", "locator")):
            continue
        if ref["kind"] == "document":
            text = revision_document_source_text(u, revision, ref, actor_id)
        elif ref["kind"] == "transcript":
            text = revision_transcript_source_text(
                u, revision, ref, actor_id, reviewer_assigned
            )
        else:
            continue

        if text:
            source_texts.append({**ref, "text": text})

    return detect_content_warnings(
        flow_generation.review_view(revision["body"]),
        source_texts,
        parse_allowed_domains(allowed_domains),
    )


def validate_followup_keys(body: dict) -> None:
    keys = [f["action_key"] for f in body["followups"]]
    require(
        all(key.strip() for key in keys) and len(keys) == len(set(keys)),
        "VALIDATION_ERROR",
        422,
    )


def source_allowed(ref: dict, allowed: dict) -> bool:
    key = (ref["kind"], ref["version_id"], ref["locator"])
    return key in allowed and (
        not ref.get("extraction_version") or ref["extraction_version"] == allowed[key]
    )


def allowed_sources(refs: list[dict]) -> dict[tuple[str, str, str], str | None]:
    return {
        (r["kind"], r["version_id"], r["locator"]): r.get("extraction_version")
        for r in refs
    }


def validate_body(body: dict, refs: list[dict]) -> None:
    validate(SCHEMAS["LegacyReportBody"], body)
    validate_followup_keys(body)
    from app.modules.report.renderer import validate_tables

    for section in body["sections"]:
        validate_tables(section.get("tables", []))
    allowed = allowed_sources(refs)
    require(
        len(body["sections"]) > 0
        and len({s["id"] for s in body["sections"]}) == len(body["sections"]),
        "INVALID_CONTENT",
        422,
    )
    for item in body["sections"] + body["followups"]:
        require(
            all(source_allowed(r, allowed) for r in item.get("source_refs", [])),
            "INVALID_CONTENT",
            422,
        )


def new_revision(
    u: UnitOfWork,
    rep: dict,
    run: dict,
    body: dict,
    title: str,
    config: dict,
    refs: list[dict],
    *,
    restored: str | None = None,
    model_meta: dict | None = None,
    expires_at: datetime | None = None,
) -> dict:
    definition = (
        template_by_id(
            u,
            run["template_id"],
            rep["owner_id"],
            company_id=rep.get("owner_company_id"),
        )["schema"]
        if run["template_id"]
        else {}
    )
    if definition.get("definition_format") == "flow_v2":
        flow_body.validate_body(body, definition)
    else:
        validate_body(body, refs)
        if definition:
            body = formal_template_body(body, definition)
    creator = run.get("assignee_user_id") or rep["owner_id"]
    owner = {"owner_id": rep["owner_id"]}
    if rep.get("owner_company_id"):
        contributor_ids = []
        source_revision_ids = dict.fromkeys(
            revision_id
            for revision_id in (rep.get("latest_revision_id"), restored)
            if revision_id
        )
        for revision_id in source_revision_ids:
            source = u.one(
                "report_revisions",
                id=revision_id,
                report_id=rep["id"],
                owner_company_id=rep["owner_company_id"],
                live=False,
            )
            require(source is not None, "INVALID_STATE")
            for contributor_id in source.get("contributor_ids") or []:
                if contributor_id not in contributor_ids:
                    contributor_ids.append(contributor_id)
            source_author = source.get("created_by")
            if source_author and source_author not in contributor_ids:
                contributor_ids.append(source_author)
        if creator and creator not in contributor_ids:
            contributor_ids.append(creator)
        owner = {
            "owner_kind": "company",
            "owner_company_id": rep["owner_company_id"],
            "work_context": run["work_context"],
            "contributor_ids": contributor_ids,
        }
    v = u.add(
        "report_revisions",
        **owner,
        **({"expires_at": expires_at} if expires_at is not None else {}),
        workflow_id=rep["workflow_id"],
        report_id=rep["id"],
        run_id=run["id"],
        version_no=rep["known_max_version"] + 1,
        parent_revision_id=rep["latest_revision_id"],
        restored_from_id=restored,
        title=title,
        body=body,
        template_id=run["template_id"],
        source_refs=refs,
        delivery_config=config,
        model_meta=model_meta,
        created_by=creator,
        completion_policy=run.get("completion_policy"),
    )
    u.change(
        "reports",
        {"id": rep["id"]},
        latest_revision_id=v["id"],
        known_max_version=v["version_no"],
        state_version=rep["state_version"] + 1,
    )
    return v


def _legacy_generation_body(
    body: dict, template: dict, definition: dict, refs: list[dict]
) -> dict:
    validate_body(body, refs)
    body = keep_user_sections_blank(body, definition)
    required = template.get("sections", [])
    required_ids = {
        section if isinstance(section, str) else section.get("id")
        for section in required
    }
    require(
        required_ids <= {section["id"] for section in body["sections"]},
        "INVALID_CONTENT",
        422,
    )
    validate_generated_content(body, definition)
    require(
        all(
            f["assignee_id"] is None
            and f["judge_id"] is None
            and f["deadline_at"] is None
            and f["conditions"] is None
            for f in body["followups"]
        ),
        "INVALID_CONTENT",
        422,
    )
    return body


def _calculation_policy_inputs(
    inputs: list[dict], writer_refs: list[dict]
) -> list[dict]:
    """AI 검수에는 보내지 않는 계산 원본도 등급 상속에 포함한다."""
    cited = {(ref["kind"], ref["version_id"]) for ref in writer_refs}
    keys = ("kind", "version_id", "locator", "extraction_version")
    return [
        {key: source[key] for key in keys if key in source}
        for source in inputs
        if (source["kind"], source["version_id"]) not in cited
    ]


def generate_job(
    u: UnitOfWork,
    job: dict,
    app: Runtime,
    body: dict,
    prepared: dict,
    *,
    calculated: "CalculatedFacts | None" = None,
) -> str:
    r = run_by_id(u, job["run_id"], lock=True)
    require(r["status"] == "generating")
    refs = prepared["sources"]
    policy_inputs = []
    template = prepared["template"]
    if template.get("definition_format") == "flow_v2":
        require(
            template["calculation_plan"]["mode"]
            in ({"declarative", "domain"} if calculated else {"none"}),
            "INVALID_CONTENT",
            422,
        )
        refs = flow_generation.writer_sources(refs, calculated)
        if len(refs) != len(prepared["sources"]):
            policy_inputs = _calculation_policy_inputs(
                r["generation_input_snapshot"]["inputs"], refs
            )
        facts = calculated.facts if calculated else {}
        provenance = calculated.provenance if calculated else {}
        if template["render_spec"]["renderer_key"] == RENDERER_KEY:
            actor = r["assignee_user_id"] or r["owner_id"]
            timezone_name = r["settings_snapshot"].get("timezone")
            if timezone_name is None:
                # Legacy runs predate timezone snapshots; preserve their prior behavior.
                timezone_name = settings(u, actor)["timezone"]
            metadata = document_facts(
                template,
                actor_name=user_by_id(u, actor)["display_name"],
                created_at=job["created_at"],
                report_start=r["period_start"],
                report_end=r["period_end"],
                zone=tz(timezone_name),
            )
            facts = {**facts, **metadata.facts}
            provenance = {**provenance, **metadata.provenance}
        body = flow_generation.generated_body(
            prepared["template_definition"],
            refs,
            body,
            facts=facts,
            provenance=provenance,
        )
    else:
        body = _legacy_generation_body(
            body, template, prepared["template_definition"], refs
        )
    body, title = sensitive_guard.guard_body(
        body,
        template.get("title", "보고서"),
        point="generate",
        attack=sensitive_guard.has_directive(prepared["sources"]),
    )
    owner = {"owner_id": r["owner_id"]}
    if r["owner_company_id"]:
        owner = {
            "owner_kind": "company",
            "owner_company_id": r["owner_company_id"],
            "work_context": r["work_context"],
        }
    rep = u.add(
        "reports",
        workflow_id=r["workflow_id"],
        **owner,
        known_max_version=0,
        state_version=1,
    )
    snapshot = r["settings_snapshot"]
    config = {
        "recipients": snapshot.get("recipients", []),
        "attachment_ref_ids": [],
        "output_format": "pdf",
        "output_source_ids": snapshot.get("output_source_ids", []),
    }
    v = new_revision(
        u,
        rep,
        r,
        body,
        title,
        config,
        [
            {
                k: s[k]
                for k in ("kind", "version_id", "locator", "extraction_version")
                if k in s
            }
            for s in refs
        ],
        model_meta={
            **({"policy_inputs": policy_inputs} if policy_inputs else {}),
            "model": prepared["snapshot"]["generation_model"],
            "review_model": prepared["snapshot"]["review_model"],
            "prompt_version": prepared["snapshot"]["prompt_version"],
            "test_adapter": not job["ai_adapter_selected"],
        },
    )
    from app.modules.classification import inherit_policy, input_resources

    source_policies = input_resources(u, "report", rep["id"])
    if source_policies:
        inherit_policy(u, "report", rep["id"], source_policies, r["owner_id"])
    report_generated(u, r["id"])
    register_job(
        u,
        "check_report",
        v["id"],
        r["assignee_user_id"] or r["owner_id"],
        workflow_id=r["workflow_id"],
        run_id=r["id"],
    )
    return v["id"]


def _is_initial_check(target: dict | None) -> bool:
    """작업 등록 시 고정된 입력으로 최초 검수를 식별한다."""
    return target == {}


def check_job(
    u: UnitOfWork,
    job: dict,
    app: Runtime,
    findings: list[dict],
    *,
    safety_findings: list[dict] | None = None,
) -> str:
    v = u.get("report_revisions", job["target_id"])
    r = run_by_id(u, job["run_id"])
    require(r["status"] not in {"ended", "approved"})
    findings = sensitive_guard.guard_findings(
        findings,
        attack=any(w["kind"] == "instruction_warning" for w in safety_findings or []),
    )
    target = job["input_ref"]
    inspected = flow_generation.review_view(v["body"])
    valid_sections = set(
        target.get("section_ids", [s["id"] for s in inspected["sections"]])
    )
    valid_followups = {item["action_key"] for item in v["body"]["followups"]}
    valid_facts = set(inspected.get("facts") or {})
    valid_refs = allowed_sources(v["source_refs"])
    warning_kinds = {"link_warning", "instruction_warning", "sensitive_warning"}
    valid_findings = []
    excluded_finding_count = 0
    for f in findings:
        validate(SCHEMAS["Finding"], f)
        if (
            f["kind"] in warning_kinds
            or f["section_id"] not in valid_sections
            or not all(source_allowed(ref, valid_refs) for ref in f["source_refs"])
        ):
            excluded_finding_count += 1
            continue
        valid_findings.append(f)
    for warning in safety_findings or []:
        validate(SCHEMAS["Finding"], warning)
        is_valid_target = (
            warning["section_id"] in valid_sections
            or warning["section_id"] in valid_followups
            or (
                warning["kind"] == "sensitive_warning"
                and warning["section_id"] in valid_facts
            )
        )
        if (
            warning["kind"] in warning_kinds
            and is_valid_target
            and all(source_allowed(ref, valid_refs) for ref in warning["source_refs"])
        ):
            valid_findings.append(warning)
    initial_check = _is_initial_check(target)
    row = u.add(
        "report_checks",
        revision_id=v["id"],
        edit_session_id=target.get("edit_session_id"),
        draft_version=target.get("draft_version"),
        kind="initial" if initial_check else "recheck",
        status="succeeded",
        findings=valid_findings,
        model_meta={
            "model": app.config.review_model,
            "test_adapter": not job["ai_adapter_selected"],
            "excluded_finding_count": excluded_finding_count,
        },
        job_id=job["id"],
    )
    if initial_check:
        resume_editing(u, r["id"])
        w = workflow_by_id(u, r["workflow_id"])
        if (
            w["occurrence_id"]
            and r["settings_snapshot"].get("reviewer_id")
            and v["delivery_config"]["recipients"]
        ):
            try:
                validate_recipients(
                    v["delivery_config"]["recipients"],
                    app.config.max_report_recipients,
                )
            except AppError as error:
                if error.info.get("code") != "VALIDATION_ERROR":
                    raise
                return row["id"]
            register_job(
                u,
                "prepare_pdf",
                v["id"],
                r["owner_id"],
                workflow_id=w["id"],
                run_id=r["id"],
                input_ref={"auto_review": True},
            )
    return row["id"]


def fail_check_for_limit(u: UnitOfWork, job: dict, error_code: str) -> None:
    """Persist a failed check when its AI input or cost exceeds the limit."""
    require(error_code in {"AI_COST_LIMIT", "AI_INPUT_LIMIT"})
    if u.one("report_checks", job_id=job["id"]):
        return
    revision = u.get("report_revisions", job["target_id"])
    run_by_id(u, job["run_id"])
    target = job["input_ref"]
    initial_check = _is_initial_check(target)
    u.add(
        "report_checks",
        revision_id=revision["id"],
        edit_session_id=target.get("edit_session_id"),
        draft_version=target.get("draft_version"),
        kind="initial" if initial_check else "recheck",
        status="failed",
        findings=[],
        model_meta={
            "model": (revision["model_meta"] or {}).get("review_model"),
            "error_code": error_code,
        },
        job_id=job["id"],
    )


def list_checks(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assigned: bool = False,
) -> dict:
    revision = revision_access(
        u, p["revision_id"], a, reviewer_assigned=reviewer_assigned
    )
    edit_id, draft_version = q.get("edit_session_id"), q.get("draft_version")
    require((edit_id is None) == (draft_version is None), "VALIDATION_ERROR", 422)
    rows = u.rows("report_checks", revision_id=revision["id"])
    if edit_id is None:
        return page(
            [dto("ReportCheck", r) for r in rows if r["edit_session_id"] is None], q
        )
    require(revision["owner_id"] == a, "RESOURCE_NOT_FOUND", 404)
    edit = edit_access(u, edit_id, a)
    require(
        edit["base_revision_id"] == revision["id"]
        and edit["report_id"] == revision["report_id"],
        "RESOURCE_NOT_FOUND",
        404,
    )
    check_edit(
        edit,
        {
            "expected_revision_id": revision["id"],
            "expected_draft_version": draft_version,
        },
    )
    return page(
        [
            dto("ReportCheck", r)
            for r in rows
            if r["edit_session_id"] == edit_id and r["draft_version"] == draft_version
        ],
        q,
    )


def request_recheck(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    unverified_report = u.get("reports", p["report_id"])
    if unverified_report["owner_company_id"]:
        # Company reports require the current assignee and active company/team scope.
        access(u, unverified_report["workflow_id"], a, True)
        rep = review_report_access(u, p["report_id"], a)
        from app.modules.classification import authorize_resource_access

        authorize_resource_access(u, a, "report", rep["id"], "read")
    else:
        # Keep the existing personal-owner write and lock checks unchanged.
        rep = report_access(u, p["report_id"], a, True)
    require(rep["latest_revision_id"] == b["revision_id"], "REVISION_CONFLICT")
    v = u.get("report_revisions", b["revision_id"])
    body = v["body"]
    run_id = v["run_id"]
    target = {"section_ids": b["section_ids"]}
    if b.get("edit_session_id"):
        edit = edit_access(u, b["edit_session_id"], a)
        require(
            edit["report_id"] == rep["id"] and edit["base_revision_id"] == v["id"],
            "REVISION_CONFLICT",
        )
        check_edit(
            edit,
            {
                "expected_revision_id": v["id"],
                "expected_draft_version": b.get("expected_draft_version"),
            },
        )
        body = edit["draft_body"]["body"]
        run_id = edit["run_id"]
        target.update(edit_session_id=edit["id"], draft_version=edit["draft_version"])
    else:
        require(b.get("expected_draft_version") is None, "VALIDATION_ERROR", 422)
    review_body = body
    if b.get("edit_session_id") and flow_body.is_flow(v["body"]):
        review_body = flow_body.merge_edit(v["body"], body, flow_definition(u, v))
    require(
        bool(b["section_ids"])
        and set(b["section_ids"]) <= reviewable_section_ids(review_body),
        "VALIDATION_ERROR",
        422,
    )
    target["body_digest"] = digest(body)
    target["review_model"] = (v["model_meta"] or {}).get(
        "review_model", app.config.review_model
    )
    section_ids = sorted(set(target["section_ids"]))
    require(
        not any(
            job["target_id"] == v["id"]
            and job["status"] in {"pending", "retry_wait", "running", "unknown"}
            and sorted(set(job["input_ref"].get("section_ids") or [])) == section_ids
            and job["input_ref"].get("edit_session_id") == target.get("edit_session_id")
            and job["input_ref"].get("draft_version") == target.get("draft_version")
            for job in target_jobs(u, v["id"], kind="check_report")
        ),
        "INVALID_STATE",
        409,
    )
    j = register_job(
        u,
        "check_report",
        v["id"],
        a,
        workflow_id=v["workflow_id"],
        run_id=run_id,
        input_ref=target,
        effect_key=f"check_report:{v['id']}:{app.command_key}",
    )
    return {"job_id": j["id"], "status": j["status"]}


def _draft_from_revision(revision: dict) -> dict:
    body = revision["body"]
    return {
        "title": revision["title"],
        "body": flow_body.editable_body(body) if flow_body.is_flow(body) else body,
        "delivery_config": revision["delivery_config"],
    }


def edit_dto(
    row: dict,
    *,
    u: UnitOfWork | None = None,
    font_paths: tuple[str, str] | None = None,
) -> dict:
    heartbeat = (
        utc(row["last_heartbeat_at"]) + timedelta(seconds=30)
        if row["last_heartbeat_at"]
        else None
    )
    draft = row["draft_body"]
    document = None
    if u is not None and draft and flow_body.is_flow(draft["body"]):
        revision = revision_by_id(u, row["base_revision_id"])
        definition = flow_definition(u, revision)
        body = flow_body.merge_edit(revision["body"], draft["body"], definition)
        document = bind_flow_document(
            definition,
            body,
            revision_id=revision["id"],
            template_id=revision["template_id"],
            editable=True,
        )
        if font_paths:
            attach_chart_svgs(document, font_paths)
    return dto(
        "EditSession",
        row,
        draft=draft,
        heartbeat_expires_at=heartbeat,
        document=document,
    )


def workflow_id_for_edit_owner(u: UnitOfWork, edit_id: str, owner_id: str) -> str:
    edit = u.owner("edit_sessions", edit_id, owner_id, "user_id")
    return review_report_access(u, edit["report_id"], owner_id, lock=False)[
        "workflow_id"
    ]


def owned_edit_session(
    u: UnitOfWork, edit_id: str, owner_id: str, *, lock: bool = False
) -> dict:
    """소유자와 선택적 행 잠금을 적용해 편집 세션을 조회한다."""
    return u.owner("edit_sessions", edit_id, owner_id, "user_id", lock=lock)


def edit_access(
    u: UnitOfWork, id: str, a: str, *, require_current_scope: bool = True
) -> dict:
    row = u.owner("edit_sessions", id, a, "user_id")
    user_by_id(u, row["user_id"], lock=True)
    report = review_report_access(u, row["report_id"], a)
    row = u.owner("edit_sessions", id, a, "user_id", lock=True)
    if (
        require_current_scope
        and report["owner_company_id"]
        and row["status"] in {"editing", "awaiting_choice", "waiting_slot"}
    ):
        run = run_by_id(u, row["run_id"])
        require(
            row["assignment_epoch"] == run["assignment_epoch"]
            and row["authz_revision"]
            == company_authorization_revision(u, report["owner_company_id"]),
            "REVISION_CONFLICT",
        )
    return row


def _flow_fonts(app: Runtime, body: dict) -> tuple[str, str] | None:
    if not flow_body.is_flow(body):
        return None
    return app.config.pdf_font_regular, app.config.pdf_font_bold


def start_edit(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    approval_for_revision: Callable[[UnitOfWork, str], dict | None],
) -> dict:
    rep = review_report_access(u, p["report_id"], a)
    require(rep["latest_revision_id"] == b["expected_revision_id"], "REVISION_CONFLICT")
    v = u.get("report_revisions", rep["latest_revision_id"])
    require(
        not u.one("personal_finalizations", revision_id=v["id"]),
        "INVALID_STATE",
    )
    approval = approval_for_revision(u, v["id"])
    if rep["owner_company_id"]:
        require(not approval and active_slot_for_run(u, a, v["run_id"]))
    approved = approval is not None
    status = "editing"
    run = v["run_id"]
    scope = {}
    if company_id := rep["owner_company_id"]:
        scope = {
            "assignment_epoch": run_by_id(u, run)["assignment_epoch"],
            "authz_revision": company_authorization_revision(u, company_id),
        }
    if approved:
        status = "awaiting_choice"
    existing = [
        e
        for e in u.rows("edit_sessions", report_id=rep["id"])
        if e["status"] in {"editing", "awaiting_choice", "waiting_slot"}
    ]
    if existing:
        require(existing[0]["user_id"] == a, "RESOURCE_NOT_FOUND", 404)
        return edit_dto(
            existing[0],
            u=u,
            font_paths=_flow_fonts(app, v["body"]),
        )
    return edit_dto(
        u.add(
            "edit_sessions",
            report_id=rep["id"],
            run_id=run,
            base_revision_id=v["id"],
            observed_review_id=b["observed_review_id"],
            user_id=a,
            status=status,
            draft_body=_draft_from_revision(v),
            draft_version=0,
            dirty=False,
            last_heartbeat_at=u.timestamp,
            first_saved_at=u.timestamp,
            last_saved_at=u.timestamp,
            expires_at=u.timestamp + timedelta(hours=24),
            approval_conflict_id=approval["id"] if approval else None,
            **scope,
        ),
        u=u,
        font_paths=_flow_fonts(app, v["body"]),
    )


def get_edit(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    session = edit_access(u, p["edit_id"], a, require_current_scope=False)
    draft = session["draft_body"]
    return edit_dto(
        session,
        u=u,
        font_paths=_flow_fonts(app, draft["body"]) if draft else None,
    )


def check_edit(row: dict, b: dict) -> None:
    require(
        row["status"] == "editing",
        "EDIT_CHOICE_REQUIRED"
        if row["status"] == "awaiting_choice"
        else "INVALID_STATE",
    )
    require(row["base_revision_id"] == b["expected_revision_id"], "REVISION_CONFLICT")
    require(
        row["draft_version"] == b["expected_draft_version"], "DRAFT_VERSION_CONFLICT"
    )


def save_draft(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    row = edit_access(u, p["edit_id"], a)
    check_edit(row, b)
    v = u.get("report_revisions", row["base_revision_id"])
    require(
        u.get("reports", row["report_id"], lock=True)["latest_revision_id"] == v["id"],
        "REVISION_CONFLICT",
    )
    if flow_body.is_flow(v["body"]):
        merged = flow_body.merge_edit(
            v["body"], b["draft"]["body"], flow_definition(u, v)
        )
    else:
        validate_body(b["draft"]["body"], v["source_refs"])
        merged = b["draft"]["body"]
    require_followup_assignees(
        u,
        a,
        v["owner_company_id"],
        {
            item["assignee_id"]
            for item in merged["followups"]
            if item.get("assignee_id")
        },
    )
    if revision_completion_policy(u, v) == "private_finalize":
        config = b["draft"]["delivery_config"]
        require(
            not config["recipients"] and not config["output_source_ids"],
            "INVALID_STATE",
        )
    validate_recipients(
        b["draft"]["delivery_config"]["recipients"],
        app.config.max_report_recipients,
    )
    body, title = sensitive_guard.guard_draft(
        merged, b["draft"]["body"], b["draft"]["title"]
    )
    draft = {**b["draft"], "body": body, "title": title}
    dirty = digest(draft) != digest(_draft_from_revision(v))
    u.change(
        "edit_sessions",
        {"id": row["id"]},
        draft_body=draft,
        dirty=dirty,
        draft_version=row["draft_version"] + 1,
        last_saved_at=u.timestamp,
        expires_at=min(
            utc(row["first_saved_at"]) + timedelta(days=90),
            u.timestamp + timedelta(hours=24),
        ),
    )
    return get_edit(u, a, b, p, q, app)


def heartbeat(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    row = edit_access(u, p["edit_id"], a)
    check_edit(row, b)
    u.change("edit_sessions", {"id": row["id"]}, last_heartbeat_at=u.timestamp)
    return get_edit(u, a, b, p, q, app)


def commit_edit(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> tuple[dict, str]:
    row = edit_access(u, p["edit_id"], a)
    check_edit(row, b)
    require(row["dirty"], "NO_CHANGES")
    rep = review_report_access(u, row["report_id"], a)
    require(rep["latest_revision_id"] == row["base_revision_id"], "REVISION_CONFLICT")
    v = u.get("report_revisions", row["base_revision_id"])
    run = run_by_id(u, row["run_id"])
    require(active_slot_for_run(u, a, run["id"]))
    draft = row["draft_body"]
    validate_recipients(
        draft["delivery_config"]["recipients"], app.config.max_report_recipients
    )
    body = (
        flow_body.merge_edit(v["body"], draft["body"], flow_definition(u, v))
        if flow_body.is_flow(v["body"])
        else draft["body"]
    )
    require_followup_assignees(
        u,
        a,
        v["owner_company_id"],
        {item["assignee_id"] for item in body["followups"] if item.get("assignee_id")},
    )
    body, title = sensitive_guard.guard_body(body, draft["title"], point="edit")
    new = new_revision(
        u,
        rep,
        run,
        body,
        title,
        draft["delivery_config"],
        v["source_refs"],
    )
    u.change("edit_sessions", {"id": row["id"]}, status="committed", dirty=False)
    resume_editing(u, run["id"])
    return revision_dto(
        u,
        new,
        a,
        font_paths=_flow_fonts(app, body),
    ), v["id"]


def cancel_edit(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    row = edit_access(u, p["edit_id"], a, require_current_scope=False)
    require(
        row["draft_version"] == b["expected_draft_version"], "DRAFT_VERSION_CONFLICT"
    )
    require(row["base_revision_id"] == b["expected_revision_id"], "REVISION_CONFLICT")
    require(
        row["status"] in {"editing", "waiting_slot", "awaiting_choice"}, "INVALID_STATE"
    )
    if row["status"] == "waiting_slot":
        end_waiting_run(u, row["run_id"])
    u.change(
        "edit_sessions",
        {"id": row["id"]},
        status="cancelled",
        dirty=False,
        draft_body=None,
    )
    return get_edit(u, a, b, p, q, app)


def choose(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    row = edit_access(u, p["edit_id"], a)
    require(
        row["status"] == "awaiting_choice"
        and row["draft_version"] == b["expected_draft_version"]
    )
    if b["choice"] == "stop":
        u.change(
            "edit_sessions",
            {"id": row["id"]},
            status="cancelled",
            dirty=False,
            draft_body=None,
        )
    else:
        rep = report_access(u, row["report_id"], a, True)
        v = u.get("report_revisions", row["base_revision_id"])
        run = next_report_run(u, rep, v, "revision", allow_wait=True)
        u.change(
            "edit_sessions", {"id": row["id"]}, status=run["status"], run_id=run["id"]
        )
    return get_edit(u, a, b, p, q, app)


def restore(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> tuple[dict, str]:
    rep = report_access(u, p["report_id"], a, True)
    require(rep["latest_revision_id"] == b["expected_latest_id"], "REVISION_CONFLICT")
    require(not u.one("personal_finalizations", revision_id=rep["latest_revision_id"]))
    v = revision_access(u, b["source_version_id"], a, True)
    require(v["report_id"] == rep["id"], "RESOURCE_NOT_FOUND", 404)
    slot = active_slot_for_owner(u, a, workflow_id=rep["workflow_id"])
    run = (
        run_by_id(u, slot["run_id"]) if slot else next_report_run(u, rep, v, "restore")
    )
    require(run["workflow_id"] == rep["workflow_id"], "ACTIVE_SLOT_BUSY")
    require(run["status"] in {"editing", "review_pending"}, "INVALID_STATE")
    if flow_body.is_flow(v["body"]):
        require(run["template_id"] == v["template_id"], "VALIDATION_ERROR", 422)
    require(
        not any(
            e["status"] == "editing" and e["dirty"]
            for e in u.rows("edit_sessions", report_id=rep["id"])
        ),
        "UNCOMMITTED_CHANGES",
    )
    for e in u.rows("edit_sessions", report_id=rep["id"]):
        if e["status"] in {"editing", "awaiting_choice", "waiting_slot"}:
            u.change(
                "edit_sessions",
                {"id": e["id"]},
                status="cancelled",
                dirty=False,
                draft_body=None,
            )
    body, title = sensitive_guard.guard_body(v["body"], v["title"], point="restore")
    resume_editing(u, run["id"])
    return revision_dto(
        u,
        new_revision(
            u,
            rep,
            run,
            body,
            title,
            v["delivery_config"],
            v["source_refs"],
            restored=v["id"],
        ),
        a,
        font_paths=_flow_fonts(app, v["body"]),
    ), rep["latest_revision_id"]


def sentence_parts(text: str) -> list[str]:
    # Keep punctuation, significant whitespace and numeric decimal points intact.
    import re

    return re.split(r"(?<=[.!?。！？])(?=\s)|(?<=\n)", text)


def diff(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assigned: bool = False,
) -> dict:
    import json
    from difflib import SequenceMatcher

    rep = report_access(u, p["report_id"], a, reviewer_assigned=reviewer_assigned)
    left_revision = revision_access(
        u, q["left_id"], a, reviewer_assigned=reviewer_assigned
    )
    r = revision_access(u, q["right_id"], a, reviewer_assigned=reviewer_assigned)
    require(
        left_revision["report_id"] == r["report_id"] == rep["id"],
        "RESOURCE_NOT_FOUND",
        404,
    )
    left_flow, right_flow = (
        flow_body.is_flow(left_revision["body"]),
        flow_body.is_flow(r["body"]),
    )
    if left_flow or right_flow:
        require(
            left_revision["owner_id"] == r["owner_id"] == a, "RESOURCE_NOT_FOUND", 404
        )
        require(left_flow and right_flow, "VALIDATION_ERROR", 422)
        return flow_history.diff(
            left_revision, r, flow_definition(u, left_revision), flow_definition(u, r)
        )
    lm = {item["id"]: item for item in left_revision["body"]["sections"]}
    rm = {item["id"]: item for item in r["body"]["sections"]}
    changes = []

    def change(kind, key, before=None, after=None):
        changes.append(
            {
                "kind": kind,
                "item_id": key,
                **({"before": before} if before is not None else {}),
                **({"after": after} if after is not None else {}),
            }
        )

    def serialized(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    for key in sorted(lm.keys() | rm.keys()):
        before, after = lm.get(key), rm.get(key)
        if before is None:
            change("added", key, after=after["title"] + "\n" + after["text"])
            continue
        if after is None:
            change("removed", key, before=before["title"] + "\n" + before["text"])
            continue
        if before["order"] != after["order"]:
            change("moved", key, str(before["order"]), str(after["order"]))
        if before["title"] != after["title"]:
            change("modified", key + ":title", before["title"], after["title"])

        def cells(section):
            result = {}
            for table_no, table in enumerate(section.get("tables", []), 1):
                for col, value in enumerate(table["headers"], 1):
                    result[f"{key}:table:{table_no}/header/column:{col}"] = value
                for row, values in enumerate(table["rows"], 1):
                    for col, value in enumerate(values, 1):
                        result[f"{key}:table:{table_no}/row:{row}/column:{col}"] = value
            return result

        old_cells, new_cells = cells(before), cells(after)
        for locator in dict.fromkeys([*old_cells, *new_cells]):
            old_cell, new_cell = old_cells.get(locator), new_cells.get(locator)
            if old_cell != new_cell:
                change(
                    "added"
                    if old_cell is None
                    else "removed"
                    if new_cell is None
                    else "modified",
                    locator,
                    old_cell,
                    new_cell,
                )
        if before["source_refs"] != after["source_refs"]:
            change(
                "modified",
                key + ":sources",
                serialized(before["source_refs"]),
                serialized(after["source_refs"]),
            )
        left, right = sentence_parts(before["text"]), sentence_parts(after["text"])
        for tag, i, j, k, m in SequenceMatcher(
            a=left, b=right, autojunk=False
        ).get_opcodes():
            if tag != "equal":
                change(
                    {"insert": "added", "delete": "removed", "replace": "modified"}[
                        tag
                    ],
                    f"{key}:sentence:{i}",
                    "".join(left[i:j]),
                    "".join(right[k:m]),
                )
    # Follow-up task identities are validated separately from section identities.
    lf = {item["action_key"]: item for item in left_revision["body"]["followups"]}
    rf = {item["action_key"]: item for item in r["body"]["followups"]}
    for key in sorted(lf.keys() | rf.keys()):
        before, after = lf.get(key), rf.get(key)
        if before != after:
            change(
                "added"
                if before is None
                else "removed"
                if after is None
                else "modified",
                f"followup:{key}",
                serialized(before) if before is not None else None,
                serialized(after) if after is not None else None,
            )
    if left_revision["title"] != r["title"]:
        change("modified", "report:title", left_revision["title"], r["title"])
    if left_revision["delivery_config"] != r["delivery_config"]:
        change(
            "modified",
            "report:delivery",
            serialized(left_revision["delivery_config"]),
            serialized(r["delivery_config"]),
        )
    return {
        "left_id": left_revision["id"],
        "right_id": r["id"],
        "mode": "sentence",
        "changes": changes,
        "limitation": "문장 경계는 문장부호·줄바꿈 기준이며 의미 변화 판정을 보장하지 않습니다.",
    }


def output_dto(u: UnitOfWork, r: dict) -> dict:
    return dto(
        "Output",
        r,
        file=file_dto_for_id(u, r["file_ref_id"]) if r["file_ref_id"] else None,
    )


def list_outputs(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assigned: bool = False,
) -> dict:
    revision = revision_access(
        u, p["revision_id"], a, reviewer_assigned=reviewer_assigned
    )
    outputs = u.rows("report_outputs", revision_id=p["revision_id"])
    if flow_body.is_flow(revision["body"]):
        definition = flow_definition(u, revision)
        current_digests = {
            flow_output_config_digest(revision, definition, purpose=purpose)
            for purpose in ("review", "personal_export")
        }
        outputs = [row for row in outputs if row["config_digest"] in current_digests]
    else:
        current_digest = review_output_config_digest(u, revision)
        outputs = [
            row
            for row in outputs
            if row.get("purpose") == "personal_export"
            or row["config_digest"] == current_digest
        ]
    return page([output_dto(u, row) for row in outputs], q)


def prepare_outputs(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    purpose = b.get("purpose", "review")
    definition = None
    v = revision_access(
        u, p["revision_id"], a, True, company_review=purpose == "review"
    )
    validate_recipients(
        v["delivery_config"]["recipients"], app.config.max_report_recipients
    )
    if v.get("owner_company_id"):
        require_internal_company_review(v)
    if purpose == "personal_export":
        require(
            revision_completion_policy(u, v) == "private_finalize"
            and u.one("personal_finalizations", revision_id=v["id"], owner_id=a)
        )
    else:
        require(purpose == "review")
        require_independent_review(u, v)
        if flow_body.is_flow(v["body"]):
            definition = require_internal_flow_review(u, v)
    require(
        v["id"] == b["expected_revision_id"]
        and u.get("reports", v["report_id"])["latest_revision_id"] == v["id"],
        "REVISION_CONFLICT",
    )
    effect_key = None
    if flow_body.is_flow(v["body"]):
        definition = definition or flow_definition(u, v)
        output_digest = flow_output_config_digest(v, definition, purpose=purpose)
        run = run_by_id(u, v["run_id"]) if v["run_id"] else None
        assignment_scope = (
            f":assignee-{run['assignment_epoch']}"
            if run and run["owner_company_id"]
            else ""
        )
        effect_key = (
            f"prepare_pdf:{v['id']}:{purpose}:{output_digest}{assignment_scope}"
        )
    elif purpose == "personal_export":
        effect_key = f"prepare_pdf:{v['id']}:personal_export"
    elif v["delivery_config"]["recipients"]:
        effect_key = f"prepare_pdf:{v['id']}:review:{review_output_config_digest(u, v)}"
    j = register_job(
        u,
        "prepare_pdf",
        v["id"],
        a,
        workflow_id=v["workflow_id"],
        run_id=v["run_id"],
        input_ref={"purpose": purpose} if purpose == "personal_export" else None,
        effect_key=effect_key,
    )
    return {"job_id": j["id"], "status": j["status"]}


def audience(recipient: dict) -> str:
    return digest(recipient)


def source_ref_key(ref: dict) -> str:
    return digest(ref)


def project_output(
    u: UnitOfWork | None,
    body: dict,
    recipient: dict | None = None,
    *,
    template_id: str | None = None,
) -> dict:
    full = recipient is None
    sections = []
    followups = []
    visible_sources = set((recipient or {}).get("visible_source_ref_keys", []))
    visible_section_ids = set((recipient or {}).get("visible_section_ids", []))
    if not full and template_id == "D11-01":
        from app.modules.report.public_calculations.audit_display import (
            d11_01_visible_section_ids,
        )

        visible_section_ids = d11_01_visible_section_ids(visible_section_ids)

    def locations(refs):
        return [
            r["locator"] for r in refs if full or source_ref_key(r) in visible_sources
        ]

    for section in body["sections"]:
        if full or section["id"] in visible_section_ids:
            sections.append(
                {
                    "id": section["id"],
                    "order": section["order"],
                    "title": section["title"],
                    "text": section["text"],
                    "locations": locations(section.get("source_refs", [])),
                    "tables": section.get("tables", []),
                }
            )
    for action in body["followups"]:
        key = action["action_key"]
        if not full and key not in recipient.get("visible_followup_keys", []):
            continue
        projected = {
            "description": action["description"],
            "locations": locations(action.get("source_refs", [])),
        }
        if full or key in recipient.get("visible_assignee_keys", []):
            user = (
                active_user_by_id(u, action["assignee_id"])
                if action["assignee_id"]
                else None
            )
            projected["assignee_name"] = user["display_name"] if user else "확인 필요"
        if full or key in recipient.get("visible_deadline_keys", []):
            projected["deadline_at"] = action["deadline_at"] or "확인 필요"
        followups.append(projected)
    return {"sections": sections, "followups": followups}


def _recipient_labels(u: UnitOfWork, revision: dict, actor: str) -> dict[str, str]:
    recipients = revision["delivery_config"]["recipients"]
    if not recipients:
        return {}
    participants = {actor}
    if assignment := u.one("review_assignments", workflow_id=revision["workflow_id"]):
        participants.add(assignment["reviewer_id"])
    names = recipient_nicknames(
        u,
        {person["email"].lower() for person in recipients},
        company_id=revision["owner_company_id"],
        participant_ids=participants,
        fallback_display_name=True,
    )
    by_email = {
        row["email"].lower(): row["nickname"].strip()
        for row in names
        if "@" not in row["nickname"]
    }
    # 외부 주소로 사용자 정보를 추측하거나 PDF에 메일 주소를 노출하지 않는다.
    return {
        audience(person): by_email.get(person["email"].lower()) or f"외부 {index}"
        for index, person in enumerate(recipients, 1)
    }


def output_snapshot(u: UnitOfWork, job: dict, max_recipients: int) -> dict:
    revision = u.get("report_revisions", job["target_id"])
    from app.modules.classification import authorize_internal_output

    actor = job.get("actor_user_id") or revision["owner_id"] or revision["created_by"]
    authorize_internal_output(u, actor, "report", revision["report_id"])
    config = revision["delivery_config"]
    validate_recipients(config["recipients"], max_recipients)
    company_id = revision["owner_company_id"]
    if company_id:
        require_internal_company_review(revision)
        require(job["owner_company_id"] == company_id)
    author = user_by_id(u, actor)["display_name"]
    if (job.get("input_ref") or {}).get("purpose") == "personal_export":
        return _personal_export_snapshot(u, job, revision, author)
    if flow_body.is_flow(revision["body"]):
        definition = require_internal_flow_review(u, revision)
        snapshot = _flow_output_snapshot(revision, author, definition, "review")
        snapshot["recipient_labels"] = _recipient_labels(u, revision, actor)
        return snapshot
    projections = [("full", project_output(u, revision["body"]))]
    projections += [
        (
            audience(rec),
            project_output(
                u, revision["body"], rec, template_id=revision["template_id"]
            ),
        )
        for rec in config["recipients"]
    ]
    preferences = settings(u, actor)
    label = version_label(revision["version_no"], preferences["version_display"])
    template_id = revision["template_id"]
    template = template_by_id(u, template_id, actor) if template_id else None
    schema = template["schema"] if template else {}
    local_zone = tz(preferences["timezone"])
    values = {
        "author": author,
        "title": revision["title"],
        "created_date": revision["created_at"]
        .astimezone(local_zone)
        .date()
        .isoformat(),
    }
    period = run_period(u, revision["run_id"])
    if period and all(period):
        start, end = (date.astimezone(local_zone).date().isoformat() for date in period)
        values.update(period_start=start, period_end=end, period=f"{start} ~ {end}")
    return {
        "revision_id": revision["id"],
        "owner_id": revision["owner_id"],
        "owner_company_id": company_id,
        "expires_at": revision["expires_at"] if company_id else None,
        "author": author,
        "title": revision["title"],
        "config_digest": _legacy_review_output_digest(config),
        "filename": f"report_{label}.pdf",
        "projections": projections,
        "template_assets": template_asset_snapshot(u, template_id, actor),
        "docx_mapping": schema.get(DOCX_MAPPING),
        "template_section_ids": {
            section if isinstance(section, str) else section["id"]
            for section in public_template_schema(schema).get("sections", [])
        },
        "template_values": values,
        "recipient_labels": _recipient_labels(u, revision, actor),
    }


def require_internal_company_review(revision: dict) -> None:
    config = revision["delivery_config"]
    require(
        revision["completion_policy"] == "independent_review"
        and not config["attachment_ref_ids"]
        and (
            not config["output_source_ids"]
            or (revision["owner_company_id"] and flow_body.is_flow(revision["body"]))
        )
        and not revision["body"]["followups"],
        "INVALID_STATE",
    )


def _personal_export_snapshot(
    u: UnitOfWork, job: dict, revision: dict, author: str
) -> dict:
    require(job["owner_id"] == revision["owner_id"], "RESOURCE_NOT_FOUND", 404)
    require(
        u.one(
            "personal_finalizations",
            revision_id=revision["id"],
            owner_id=job["owner_id"],
        )
        and run_by_id(u, revision["run_id"])["status"] == "finalized"
    )
    if flow_body.is_flow(revision["body"]):
        return _flow_output_snapshot(
            revision, author, flow_definition(u, revision), "personal_export"
        )
    body = project_output(u, revision["body"])
    document_digest = digest(body)
    return {
        "revision_id": revision["id"],
        "owner_id": revision["owner_id"],
        "title": revision["title"],
        "author": author,
        "config_digest": digest(
            {"purpose": "personal_export", "document_digest": document_digest}
        ),
        "filename": f"report_{revision['version_no']}_personal.pdf",
        "projections": [("full", body)],
        "purpose": "personal_export",
        "render_spec_digest": digest({"renderer": "reportlab_legacy_text"}),
        "document_digest": document_digest,
    }


def require_internal_flow_review(u: UnitOfWork, revision: dict) -> dict:
    config = revision["delivery_config"]
    require(
        revision_completion_policy(u, revision) == "independent_review"
        and not config["attachment_ref_ids"]
        and (not config["output_source_ids"] or revision["owner_company_id"])
        and not revision["body"]["followups"],
        "INVALID_STATE",
        409,
    )
    definition = flow_definition(u, revision)
    flow_body.validate_body(revision["body"], definition, completing=True)
    groups = {group["id"] for group in definition["document_spec"]["groups"]}
    recipients = config["recipients"]
    require(
        len({recipient["email"].casefold() for recipient in recipients})
        == len(recipients),
        "VALIDATION_ERROR",
        422,
    )
    for recipient in recipients:
        require(
            set(recipient["visible_section_ids"]) <= groups
            and not any(
                recipient.get(key)
                for key in (
                    "attachment_ref_ids",
                    "visible_followup_keys",
                    "visible_assignee_keys",
                    "visible_deadline_keys",
                    "visible_source_ref_keys",
                )
            ),
            "APPROVAL_OUTPUT_MISMATCH",
        )
    return definition


def reviewable_section_ids(body: dict) -> set[str]:
    return {section["id"] for section in flow_generation.review_view(body)["sections"]}


def _flow_output_snapshot(
    revision: dict, author: str, definition: dict, purpose: str
) -> dict:
    from app.modules.report.server_print_layout import load_profile

    def project(visible_groups: set[str] | None = None) -> dict:
        return bind_flow_document(
            definition,
            revision["body"],
            revision_id=revision["id"],
            template_id=revision["template_id"],
            editable=False,
            visible_groups=visible_groups,
        )

    document = project()
    print_profile = load_profile(definition)
    projections = [("full", document)]
    render_digest = _flow_render_spec_digest(definition, document, print_profile)
    config_digest = _flow_output_config_digest(
        revision, document, render_digest, purpose
    )
    if purpose == "review":
        suffix = "review"
        allowed_groups = {
            group["id"] for group in definition["document_spec"]["groups"]
        }
        for recipient in revision["delivery_config"]["recipients"]:
            visible_groups = set(recipient["visible_section_ids"])
            if revision["template_id"] == "D11-01":
                visible_groups &= allowed_groups
            projections.append((audience(recipient), project(visible_groups)))
    else:
        suffix = "personal"
    return {
        "revision_id": revision["id"],
        "owner_id": revision["owner_id"],
        "owner_company_id": revision["owner_company_id"],
        "expires_at": revision["expires_at"] if revision["owner_company_id"] else None,
        "author": author,
        "title": revision["title"],
        "config_digest": config_digest,
        "filename": f"report_{revision['version_no']}_{suffix}.pdf",
        "projections": projections,
        "purpose": purpose,
        "render_spec_digest": render_digest,
        "document_digest": document["document_digest"],
        "print_profile": print_profile,
    }


def _flow_render_spec_digest(
    definition: dict,
    document: dict,
    print_profile: PrintLayoutProfile | None,
) -> str:
    render_contract = {
        "definition": definition["render_spec"],
        "renderer": "reportlab_flow_v3",
    }
    print_layout = document.get("print_layout")
    if print_layout or print_profile:
        render_contract["renderer"] = "reportlab_reference_v4"
    if print_layout:
        render_contract["print_layout"] = print_layout
    if print_profile:
        render_contract["server_print_profile"] = print_profile.contract()
    return digest(render_contract)


def _flow_output_config_digest(
    revision: dict, document: dict, render_digest: str, purpose: str
) -> str:
    if purpose == "review":
        return digest(
            {
                "delivery_config": revision["delivery_config"],
                "render_spec_digest": render_digest,
                **_recipient_watermark_contract(revision["delivery_config"]),
            }
        )
    return digest(
        {
            "purpose": purpose,
            "document_digest": document["document_digest"],
            "render_spec_digest": render_digest,
        }
    )


def flow_output_config_digest(
    revision: dict, definition: dict, *, purpose: str = "review"
) -> str:
    from app.modules.report.server_print_layout import load_profile

    document = bind_flow_document(
        definition,
        revision["body"],
        revision_id=revision["id"],
        template_id=revision["template_id"],
        editable=False,
    )
    print_profile = load_profile(definition)
    render_digest = _flow_render_spec_digest(definition, document, print_profile)
    return _flow_output_config_digest(revision, document, render_digest, purpose)


def missing_outputs(u: UnitOfWork, snapshot: dict) -> list[tuple[str, dict]]:
    return [
        (key, body)
        for key, body in snapshot["projections"]
        if not u.one(
            "report_outputs",
            revision_id=snapshot["revision_id"],
            audience_key=key,
            config_digest=snapshot["config_digest"],
        )
    ]


def _prepare_output_pdf(
    app: Runtime,
    snapshot: dict,
    key: str,
    data: bytes,
    prepared_objects: list[PreparedObject] | None,
) -> tuple[bytes, PreparedObject]:
    # 승인 해시를 고정하기 전에 수신자 전용 사본에만 표시한다.
    if label := snapshot.get("recipient_labels", {}).get(key):
        from datetime import timezone

        from app.modules.document.pdf_watermark import watermark_pdf_copy

        data = watermark_pdf_copy(
            data,
            label,
            datetime.now(timezone.utc),
            font_path=app.config.pdf_font_regular,
            recipient_copy=True,
        )
    prepared = prepare_object(app.storage, data)
    if prepared_objects is not None:
        prepared_objects.append(prepared)
    return data, prepared


def render_outputs(
    app: Runtime,
    snapshot: dict,
    missing: list[tuple[str, dict]],
    *,
    prepared_objects: list[PreparedObject] | None = None,
) -> dict[str, tuple[bytes, PreparedObject]]:
    if not missing:
        return {}
    if snapshot.get("render_spec_digest"):
        from app.modules.report.flow_pdf import render

        rendered = {}
        for key, body in missing:
            data = (
                render(
                    app.renderer,
                    snapshot["title"],
                    body,
                    print_profile=snapshot.get("print_profile"),
                )
                if "document_digest" in body
                else app.renderer.render(snapshot["title"], body, snapshot["author"])
            )
            rendered[key] = _prepare_output_pdf(
                app, snapshot, key, data, prepared_objects
            )
        return rendered
    originals = verify_template_assets(app.storage, snapshot["template_assets"])
    require(
        snapshot["docx_mapping"] is not None,
        "INVALID_STATE",
        409,
        "검증된 DOCX 출력 매핑이 필요합니다.",
    )
    template_document = open_docx(originals["docx"])
    mapping = parse_mapping(
        template_document,
        snapshot["docx_mapping"],
        snapshot["template_section_ids"],
    )
    header_rows = {repeat.table: repeat.first_row - 2 for repeat in mapping.repeats}
    result = {}
    for index, (key, body) in enumerate(missing):
        document = template_document if index == 0 else open_docx(originals["docx"])
        remaining = fill_docx(document, mapping, body, snapshot["template_values"])
        data = app.renderer.render(
            snapshot["title"],
            remaining,
            snapshot["author"],
            template_document=document,
            table_header_rows=header_rows,
        )
        result[key] = _prepare_output_pdf(app, snapshot, key, data, prepared_objects)
    return result


def commit_outputs(
    u: UnitOfWork,
    job: dict,
    app: Runtime,
    snapshot: dict,
    rendered: dict[str, tuple[bytes, PreparedObject]],
) -> str:
    require(
        output_snapshot(
            u,
            job,
            app.config.max_report_recipients,
        )
        == snapshot,
        "INVALID_STATE",
        409,
        "출력 조건이 변경되었습니다.",
    )
    for key, projection in missing_outputs(u, snapshot):
        require(key in rendered)
        data, prepared = rendered[key]
        output_id = uid()
        ref = create_ref(
            u,
            app.storage,
            snapshot["owner_id"] or job["actor_user_id"],
            "report_pdf" if key == "full" else "recipient_pdf",
            output_id,
            snapshot["filename"],
            "application/pdf",
            data,
            prepared=prepared,
            company_id=snapshot.get("owner_company_id"),
            expires_at=snapshot.get("expires_at"),
        )
        u.add(
            "report_outputs",
            id=output_id,
            revision_id=snapshot["revision_id"],
            audience_key=key,
            file_ref_id=ref["id"],
            config_digest=snapshot["config_digest"],
            output_format="pdf",
            author_name=snapshot["author"],
            purpose=snapshot.get("purpose"),
            render_spec_digest=snapshot.get("render_spec_digest"),
            document_digest=projection.get(
                "document_digest", snapshot.get("document_digest")
            ),
        )
    return snapshot["revision_id"]


def prepare_job(u: UnitOfWork, job: dict, app: Runtime) -> str:
    snapshot = output_snapshot(
        u,
        job,
        app.config.max_report_recipients,
    )
    rendered = render_outputs(app, snapshot, missing_outputs(u, snapshot))
    return commit_outputs(u, job, app, snapshot, rendered)


OPERATIONS = {
    "requestRecheck": request_recheck,
    "getEdit": get_edit,
    "saveDraft": save_draft,
    "heartbeatEdit": heartbeat,
    "cancelEdit": cancel_edit,
    "chooseAfterApproval": choose,
    "prepareOutputs": prepare_outputs,
}


def _recipient_watermark_contract(config: dict) -> dict:
    # 구버전 수신자 PDF를 새 워터마크 출력으로 재사용하지 않는다.
    return {"recipient_watermark_version": 1} if config["recipients"] else {}


def _legacy_review_output_digest(config: dict) -> str:
    watermark = _recipient_watermark_contract(config)
    return (
        digest({"delivery_config": config, **watermark})
        if watermark
        else digest(config)
    )


def review_output_config_digest(u: UnitOfWork, revision: dict) -> str:
    if flow_body.is_flow(revision["body"]):
        return flow_output_config_digest(revision, flow_definition(u, revision))
    return _legacy_review_output_digest(revision["delivery_config"])


def auto_review_context(u: UnitOfWork, revision_id: str) -> tuple[dict, str, list[str]]:
    revision = u.get("report_revisions", revision_id)
    run = run_by_id(u, revision["run_id"])
    outputs = u.rows(
        "report_outputs",
        revision_id=revision_id,
        config_digest=review_output_config_digest(u, revision),
    )
    return (
        revision,
        run["settings_snapshot"]["reviewer_id"],
        [row["id"] for row in outputs],
    )


def template_has_revision(u: UnitOfWork, template_id: str) -> bool:
    return u.one("report_revisions", template_id=template_id, live=False) is not None


def run_revision_ids(u: UnitOfWork, run_id: str) -> list[str]:
    return [row["id"] for row in u.revision_rows("id", run_id=run_id)]


def resource_run_ids(
    u: UnitOfWork,
    input_kind: Literal["document", "transcript"],
    version_ids: Sequence[str],
) -> tuple[str, ...]:
    """Return every workflow run connected to reports citing these source versions.

    Incomplete source or workflow history raises ValueError so callers can fail
    closed instead of treating an untraceable resource as personal-only.
    """
    if input_kind not in {"document", "transcript"}:
        raise ValueError("지원하지 않는 입력 자료 종류입니다.")
    if isinstance(version_ids, (str, bytes)) or any(
        not isinstance(version_id, str) or not version_id for version_id in version_ids
    ):
        raise ValueError("원본 버전 식별자가 올바르지 않습니다.")
    wanted_versions = set(version_ids)
    if not wanted_versions:
        return ()

    revisions = u.revision_rows("report_id", "run_id", "source_refs", live=False)
    revision_rows_by_report: dict[str, list[dict]] = {}
    matching_report_ids = set()
    for revision in revisions:
        report_id = revision.get("report_id")
        if not isinstance(report_id, str) or not report_id:
            raise ValueError("보고서 버전의 보고서 식별자가 없습니다.")
        revision_rows_by_report.setdefault(report_id, []).append(revision)
        source_refs = revision.get("source_refs")
        if source_refs is None:
            source_refs = []
        if not isinstance(source_refs, list):
            raise ValueError("보고서 원본 참조 형식이 올바르지 않습니다.")
        for source_ref in source_refs:
            if not isinstance(source_ref, dict):
                raise ValueError("보고서 원본 참조 항목이 올바르지 않습니다.")
            kind = source_ref.get("kind")
            version_id = source_ref.get("version_id")
            locator = source_ref.get("locator")
            extraction_version = source_ref.get("extraction_version")
            if (
                kind not in {"document", "transcript"}
                or not isinstance(version_id, str)
                or not version_id
                or not isinstance(locator, str)
                or not locator
                or set(source_ref)
                - {"kind", "version_id", "locator", "extraction_version"}
                or (
                    extraction_version is not None
                    and not isinstance(extraction_version, str)
                )
            ):
                raise ValueError("보고서 원본 참조 식별자가 올바르지 않습니다.")
            if kind == input_kind and version_id in wanted_versions:
                matching_report_ids.add(report_id)

    from app.modules.workflow import runs_for_workflow

    run_ids = set()
    for report_id in matching_report_ids:
        try:
            report = report_by_id(u, report_id)
        except AppError as error:
            if error.info["code"] == "RESOURCE_NOT_FOUND":
                raise ValueError("원본을 참조하는 보고서를 찾을 수 없습니다.") from None
            raise
        workflow_id = report.get("workflow_id")
        if not isinstance(workflow_id, str) or not workflow_id:
            raise ValueError("보고서 워크플로 식별자가 없습니다.")
        runs = runs_for_workflow(u, workflow_id)
        workflow_run_ids = set()
        for run in runs:
            run_id = run.get("id")
            if not isinstance(run_id, str) or not run_id:
                raise ValueError("워크플로 실행 식별자가 올바르지 않습니다.")
            workflow_run_ids.add(run_id)
        for revision in revision_rows_by_report[report_id]:
            revision_run_id = revision.get("run_id")
            if revision_run_id is not None:
                if revision_run_id not in workflow_run_ids:
                    raise ValueError("보고서 버전의 워크플로 실행을 찾을 수 없습니다.")
                run_ids.add(revision_run_id)
        run_ids.update(workflow_run_ids)
    return tuple(sorted(run_ids))
