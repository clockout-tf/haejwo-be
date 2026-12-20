from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from app.core.contracts import SCHEMAS, digest, dto, page, validate
from app.core.exceptions import AppError, require
from app.modules.auth import (
    active_user_by_id,
    authorize_company,
    integration,
    require_followup_assignees,
    require_reviewer,
    user_by_email,
    user_by_id,
    users_by_ids,
)
from app.modules.document import owned_version, version_by_id
from app.modules.report import (
    accessible_revision_source_refs,
    audience,
    checks_for_revision,
    has_active_edit_session,
    has_dirty_edit_session,
    output_by_id,
    output_dto,
    outputs_for_revision,
    report_access,
    report_by_id,
    require_confirmed_template_fields,
    require_independent_review,
    require_internal_company_review,
    require_internal_flow_review,
    review_output_config_digest,
    review_report_access,
    reviewable_section_ids,
    revision_by_id,
    revision_dto,
    revisions_for_owner,
    revisions_for_report,
    safety_findings_for_revision,
    validate_followup_keys,
    validate_recipients,
)
from app.modules.settings import owned_source, template_by_id
from app.modules.workflow import (
    active_slot_for_run,
    await_review,
    mark_approved,
    release,
    resume_editing,
    run_by_id,
    workflow_by_id,
)
from app.modules.workflow import register_job as register_job
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import (
    file_dto,
    file_dto_for_id,
    file_ref_by_id,
    grant,
    owned_file_ref,
    read_ref,
    ref_snapshot,
    revoke_review_grants,
)

if TYPE_CHECKING:
    from app.bootstrap import Runtime

FileSnapshot = tuple[str, str, str, str, str, int]
VerifiedFiles = dict[str, tuple[FileSnapshot, bytes]]


def approval_by_id(u: UnitOfWork, approval_id: str) -> dict:
    """승인 원본 행을 조회한다."""
    return u.get("approvals", approval_id)


def approval_for_revision(u: UnitOfWork, revision_id: str) -> dict | None:
    """해당 보고서 버전의 승인 여부를 반환한다."""
    return u.one("approvals", revision_id=revision_id)


def assignments_for_reviewer(u: UnitOfWork, reviewer_id: str) -> list[dict]:
    """검토자에게 지정된 업무를 반환한다."""
    return u.rows("review_assignments", reviewer_id=reviewer_id)


def participant_ids_for_workflow(u: UnitOfWork, workflow_id: str) -> set[str]:
    """현재 배정과 모든 검토 요청에서 변경 전 잠금 대상 사용자를 모은다."""
    assignment = u.one("review_assignments", workflow_id=workflow_id)
    participants = set()
    if assignment and assignment["reviewer_id"]:
        participants.add(assignment["reviewer_id"])
    participants.update(
        row["reviewer_id"]
        for row in u.rows("review_requests", workflow_id=workflow_id)
        if row["reviewer_id"]
    )
    return participants


def can_review_workflow(u: UnitOfWork, workflow_id: str, reviewer_id: str) -> bool:
    """검토자에게 업무가 현재 지정되어 있는지 확인한다."""
    return (
        u.one("review_assignments", workflow_id=workflow_id, reviewer_id=reviewer_id)
        is not None
    )


def has_revision_review(u: UnitOfWork, revision_id: str, reviewer_id: str) -> bool:
    return any(
        row["status"] in {"pending", "approved", "rejected"}
        for row in u.rows(
            "review_requests", revision_id=revision_id, reviewer_id=reviewer_id
        )
    )


def withdraw_company_reviewer(
    u: UnitOfWork, company_id: str, reviewer_id: str
) -> list[str]:
    cancelled = []
    for assignment in assignments_for_reviewer(u, reviewer_id):
        workflow_id = assignment["workflow_id"]
        try:
            work = workflow_by_id(u, workflow_id)
        except AppError as error:
            if error.status != 404:
                raise
            continue
        if work["owner_company_id"] != company_id:
            continue
        cancelled.extend(
            close_pending_reviews(u, status="cancelled", workflow_id=workflow_id)
        )
        u.remove("review_assignments", workflow_id=workflow_id, reviewer_id=reviewer_id)
    return cancelled


def remove_assignment(u: UnitOfWork, workflow_id: str) -> None:
    """Remove an invalid current reviewer assignment and its evidence grants."""
    assignment = u.one("review_assignments", workflow_id=workflow_id)
    if not assignment:
        return
    reviewer_id = assignment["reviewer_id"]
    revoke_review_grants(u, reviewer_id, workflow_id)
    u.remove("review_assignments", workflow_id=workflow_id)
    u.bump(reviewer_id)


def workflow_assignment(
    u: UnitOfWork, workflow_id: str, report_id: str, revision_id: str | None
) -> dict | None:
    """보고서에 표시할 검토자와 대기 중 검토 요청을 반환한다."""
    assignment = u.one("review_assignments", workflow_id=workflow_id)
    if not assignment or not revision_id:
        return None
    pending = u.one("review_requests", revision_id=revision_id, status="pending")
    return {
        "report_id": report_id,
        "reviewer_id": assignment["reviewer_id"],
        "revision_id": revision_id,
        "pending_review_id": pending["id"] if pending else None,
    }


def approval_files_for_audience(
    u: UnitOfWork, approval_id: str, audience_key: str, *, include_expired: bool = False
) -> list[dict]:
    """승인본 수신자 범위의 첨부 행을 반환한다."""
    return u.rows(
        "approval_files",
        approval_id=approval_id,
        audience_key=audience_key,
        live=not include_expired,
    )


def close_pending_reviews(
    u: UnitOfWork,
    *,
    status: str,
    revision_id: str | None = None,
    workflow_id: str | None = None,
) -> list[str]:
    require(status in {"cancelled", "superseded"})
    require((revision_id is None) != (workflow_id is None))
    scope = (
        {"revision_id": revision_id}
        if revision_id is not None
        else {"workflow_id": workflow_id}
    )
    closed = []
    for review in u.rows("review_requests", status="pending", **scope):
        u.change("review_requests", {"id": review["id"]}, status=status)
        closed.append(review["id"])
    return closed


def cancel_expiring_revision_reviews(u: UnitOfWork, revision_id: str) -> list[str]:
    """만료된 버전의 진행 중 검토를 취소하고 종료할 알림의 검토 ID를 반환한다."""
    affected = []
    for review in u.rows(
        "review_requests", revision_id=revision_id, live=False, lock=True
    ):
        if review["status"] == "pending":
            u.change("review_requests", {"id": review["id"]}, status="cancelled")
            u.bump(review["reviewer_id"])
            affected.append(review["id"])
        elif review["status"] == "rejected":
            # 반려 이력은 보존하되 만료된 버전의 재작성 요청은 종료한다.
            affected.append(review["id"])
    return affected


def withdraw_reviewer(u: UnitOfWork, actor: str) -> None:
    for review in u.rows("review_requests", reviewer_id=actor, status="pending"):
        u.change("review_requests", {"id": review["id"]}, status="cancelled")


def set_reviewer(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> tuple[dict, list[str]]:
    rep = review_report_access(u, p["report_id"], a)
    require(rep["latest_revision_id"] == b["expected_revision_id"], "REVISION_CONFLICT")
    revision = revision_by_id(u, rep["latest_revision_id"])
    require_independent_review(u, revision)
    reviewer = b["reviewer_id"]
    require(a != reviewer, "SELF_APPROVAL", 403)
    require_reviewer(u, a, reviewer, rep["owner_company_id"])
    if rep["owner_company_id"]:
        authorize_company(u, rep["owner_company_id"], reviewer)
        require(reviewer not in revision["contributor_ids"], "SELF_APPROVAL", 403)
        require_internal_company_review(revision)
    row = u.one("review_assignments", workflow_id=rep["workflow_id"], live=False)
    cancelled = []
    if row:
        cancelled = close_pending_reviews(
            u, status="cancelled", workflow_id=rep["workflow_id"]
        )
        revoke_review_grants(u, row["reviewer_id"], rep["workflow_id"])
        u.change(
            "review_assignments",
            {"workflow_id": rep["workflow_id"]},
            reviewer_id=reviewer,
            assigned_by=a,
            assigned_at=u.timestamp,
        )
        u.bump(row["reviewer_id"])
    else:
        u.add(
            "review_assignments",
            workflow_id=rep["workflow_id"],
            reviewer_id=reviewer,
            assigned_by=a,
            assigned_at=u.timestamp,
        )
    u.bump(reviewer)
    return workflow_assignment(
        u, rep["workflow_id"], rep["id"], rep["latest_revision_id"]
    ), cancelled


def review_author(u: UnitOfWork, revision: dict) -> str:
    if company_id := revision.get("owner_company_id"):
        run = run_by_id(u, revision["run_id"])
        require(
            run["owner_company_id"] == company_id,
            "RESOURCE_NOT_FOUND",
            404,
        )
        return run["assignee_user_id"]
    return revision["owner_id"]


def review_access(
    u: UnitOfWork, id: str, a: str, decide: bool = False, *, lock: bool | None = None
) -> tuple[dict, dict, dict]:
    lock = decide if lock is None else lock
    r = u.get("review_requests", id)
    v = revision_by_id(u, r["revision_id"])
    rep = report_by_id(u, v["report_id"])
    author = review_author(u, v)
    if v["owner_company_id"] and not (decide or lock):
        require(
            rep["owner_company_id"] == v["owner_company_id"],
            "RESOURCE_NOT_FOUND",
            404,
        )
        assigned = r["reviewer_id"] == a and bool(
            u.one("review_assignments", workflow_id=v["workflow_id"], reviewer_id=a)
        )
        rep = report_access(u, rep["id"], a, reviewer_assigned=assigned)
        return r, v, rep
    if lock:
        user_by_id(u, author, lock=True)
    if v["owner_company_id"]:
        company, _ = authorize_company(u, v["owner_company_id"], a, write=lock)
        require(company["status"] == "active", "RESOURCE_NOT_FOUND", 404)
    if lock:
        rep = report_by_id(u, v["report_id"], lock=True)
        r = u.get("review_requests", id, lock=True)
        require(r["revision_id"] == v["id"], "REVISION_CONFLICT")
    require(
        active_user_by_id(u, author) is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )
    if decide:
        require(
            a != author and a not in (v.get("contributor_ids") or []),
            "SELF_APPROVAL",
            403,
        )
        require(
            r["reviewer_id"] == a
            and u.one(
                "review_assignments", workflow_id=v["workflow_id"], reviewer_id=a
            ),
            "RESOURCE_NOT_FOUND",
            404,
        )
    else:
        require(
            a == author
            or (
                r["reviewer_id"] == a
                and u.one(
                    "review_assignments", workflow_id=v["workflow_id"], reviewer_id=a
                )
            ),
            "RESOURCE_NOT_FOUND",
            404,
        )
    return r, v, rep


def output_rows(u: UnitOfWork, r: dict) -> list[dict]:
    return [
        output_by_id(u, link["output_id"])
        for link in u.rows("review_request_outputs", review_request_id=r["id"])
    ]


def dirty(u: UnitOfWork, rep: dict) -> bool:
    return has_dirty_edit_session(u, rep["id"])


def _warning_ack_record(
    u: UnitOfWork,
    request: dict,
    revision: dict,
    snapshot: dict,
) -> dict | None:
    reviewer_id = request.get("reviewer_id")
    if (
        not reviewer_id
        or request["status"] not in {"pending", "approved"}
        or request["revision_id"] != revision["id"]
        or not snapshot["warning_set_digest"]
    ):
        return None
    if (
        not u.one(
            "review_assignments",
            workflow_id=request["workflow_id"],
            reviewer_id=reviewer_id,
        )
        or active_user_by_id(u, reviewer_id) is None
    ):
        return None
    try:
        review_access(u, request["id"], reviewer_id)
        from app.modules.classification import authorize_report_review_read

        authorize_report_review_read(u, reviewer_id, revision["report_id"])
    except AppError as error:
        if error.status in {403, 404, 409}:
            return None
        raise
    record = u.one(
        "report_warning_acknowledgements",
        review_request_id=request["id"],
        revision_id=revision["id"],
        reviewer_id=reviewer_id,
        warning_set_digest=snapshot["warning_set_digest"],
    )
    if (
        not record
        or record["rule_version"] != snapshot["rule_version"]
        or record["warning_summary"] != snapshot["warning_summary"]
    ):
        return None
    from app.modules.delivery import first_external_effect_started_at

    first_effect = first_external_effect_started_at(u, request["id"])
    if first_effect and record["acknowledged_at"] >= first_effect:
        return None
    return record


def _warning_acknowledgement_dto(
    u: UnitOfWork, request: dict, revision: dict, report: dict, actor: str
) -> dict:
    from app.modules.delivery import first_external_effect_started_at
    from app.modules.report import warning_snapshot

    snapshot = warning_snapshot(revision)
    record = _warning_ack_record(u, request, revision, snapshot)
    first_effect = first_external_effect_started_at(u, request["id"])
    can_acknowledge = bool(
        snapshot["warning_summary"]
        and not snapshot["has_block"]
        and actor == request.get("reviewer_id")
        and record is None
        and request["status"] in {"pending", "approved"}
        and not first_effect
    )
    return dto(
        "SensitiveWarningAcknowledgement",
        {},
        status=(
            "not_required"
            if not snapshot["warning_summary"]
            else "acknowledged"
            if record
            else "required"
        ),
        can_acknowledge=can_acknowledge,
        revision_id=revision["id"],
        warning_set_digest=snapshot["warning_set_digest"],
        warning_summary=snapshot["warning_summary"],
        rule_version=snapshot["rule_version"],
        acknowledged_by=record["reviewer_id"] if record else None,
        acknowledged_at=record["acknowledged_at"] if record else None,
    )


def require_warning_acknowledgement(
    u: UnitOfWork, request_id: str, revision: dict, *, point: str
) -> None:
    from app.modules.report import guard_delivery, warning_snapshot

    guard_delivery(revision, point=point, allow_warning=True)
    snapshot = warning_snapshot(revision)
    if not snapshot["warning_summary"]:
        return
    request = u.one("review_requests", id=request_id)
    if request:
        record = _warning_ack_record(u, request, revision, snapshot)
        if record:
            return
    raise AppError(
        "SENSITIVE_WARNING_ACK_REQUIRED",
        409,
        "현재 보고서 Revision의 민감 WARN 확인이 필요합니다.",
        stage=point,
        owner="user",
        external_result="not_started",
        retryable=False,
        auto_retry=False,
    )


def warning_acknowledgement_ready_to_resume(
    u: UnitOfWork, request_id: str, revision_id: str
) -> bool:
    request = u.one("review_requests", id=request_id)
    if not request or request["revision_id"] != revision_id:
        return False
    revision = revision_by_id(u, revision_id)
    from app.modules.report import warning_snapshot

    snapshot = warning_snapshot(revision)
    if snapshot["has_block"]:
        return False
    if not snapshot["warning_summary"]:
        return True
    return _warning_ack_record(u, request, revision, snapshot) is not None


def acknowledge_sensitive_warnings(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    request, revision, parent = review_access(u, p["review_id"], a, True, lock=True)
    require(
        request["status"] in {"pending", "approved"},
        "INVALID_STATE",
        409,
    )
    require(
        request["revision_id"] == revision["id"] == b["expected_revision_id"],
        "REVISION_CONFLICT",
        409,
    )
    from app.modules.classification import authorize_report_review_read
    from app.modules.delivery import first_external_effect_started_at
    from app.modules.report import guard_approval, warning_snapshot

    authorize_report_review_read(u, a, parent["id"])
    guard_approval(revision)
    snapshot = warning_snapshot(revision)
    require(bool(snapshot["warning_summary"]), "INVALID_STATE", 409)
    require(
        b["expected_warning_set_digest"] == snapshot["warning_set_digest"],
        "REVISION_CONFLICT",
        409,
    )
    require(
        first_external_effect_started_at(u, request["id"]) is None,
        "INVALID_STATE",
        409,
    )
    existing = u.one(
        "report_warning_acknowledgements",
        review_request_id=request["id"],
        revision_id=revision["id"],
        reviewer_id=a,
        warning_set_digest=snapshot["warning_set_digest"],
    )
    if not existing:
        u.add(
            "report_warning_acknowledgements",
            review_request_id=request["id"],
            revision_id=revision["id"],
            reviewer_id=a,
            warning_set_digest=snapshot["warning_set_digest"],
            warning_summary=snapshot["warning_summary"],
            rule_version=snapshot["rule_version"],
            acknowledged_at=u.timestamp,
        )
    return _warning_acknowledgement_dto(u, request, revision, parent, a)


def replay_warning_acknowledgement(u: UnitOfWork, a: str, b: dict, p: dict) -> dict:
    request, revision, parent = review_access(u, p["review_id"], a)
    from app.modules.classification import authorize_report_review_read
    from app.modules.report import warning_snapshot

    authorize_report_review_read(u, a, parent["id"])
    snapshot = warning_snapshot(revision)
    require(
        b["expected_revision_id"] == revision["id"]
        and b["expected_warning_set_digest"] == snapshot["warning_set_digest"],
        "REVISION_CONFLICT",
        409,
    )
    return _warning_acknowledgement_dto(u, request, revision, parent, a)


def summary(u: UnitOfWork, r: dict) -> dict:
    v = revision_by_id(u, r["revision_id"])
    editing = has_active_edit_session(u, v["report_id"])
    reason = r["decision_reason"] or {}
    return dto(
        "ReviewSummary",
        r,
        report_id=v["report_id"],
        title=v["title"],
        editing=editing,
        output_ids=[o["id"] for o in output_rows(u, r)],
        decision_reason=reason.get("reason"),
        rejected_section_ids=reason.get("section_ids", []),
        decided_by=r["reviewer_id"] if r["decided_at"] else None,
    )


def check_config(
    u: UnitOfWork,
    v: dict,
    app: Runtime,
    *,
    verified: VerifiedFiles | None = None,
    metadata_only: bool = False,
) -> None:
    config = v["delivery_config"]
    if v.get("owner_company_id"):
        require_internal_company_review(v)
        if (
            v["body"].get("body_format") != "template_data_v2"
            and not config["recipients"]
        ):
            validate(SCHEMAS["ConfirmedReportBody"], v["body"])
            return
    if v.get("body", {}).get("body_format") == "template_data_v2":
        validate_recipients(config["recipients"], app.config.max_report_recipients)
        require_internal_flow_review(u, v)
        return
    recipients = config["recipients"]
    require(bool(recipients), "REQUIRED_FIELDS_UNCONFIRMED", 422)
    validate_recipients(recipients, app.config.max_report_recipients)
    require(
        len({r["email"].lower() for r in recipients}) == len(recipients),
        "VALIDATION_ERROR",
        422,
    )
    ids = {s["id"] for s in v["body"]["sections"]}
    attachments = set(config["attachment_ref_ids"])
    require(
        all(
            set(r["visible_section_ids"]) <= ids
            and set(r["attachment_ref_ids"]) <= attachments
            for r in recipients
        ),
        "APPROVAL_OUTPUT_MISMATCH",
    )
    total = 0
    for ref_id in attachments:
        ref = owned_file_ref(u, ref_id, v["owner_id"])
        require(ref["kind"] == "source", "ATTACHMENT_UNAVAILABLE")
        # 다른 업무 자료를 첨부할 수 없도록 실제 근거 원본에 한정한다.
        require(
            any(
                s["kind"] == "document"
                and version_by_id(u, s["version_id"])["file_ref_id"] == ref_id
                for s in v["source_refs"]
            ),
            "ATTACHMENT_UNAVAILABLE",
        )
        total += (
            ref_snapshot(u, ref)[-1]
            if metadata_only
            else len(read_ref(u, app.storage, ref, verified=verified))
        )
    require(total <= 20_000_000, "ATTACHMENT_UNAVAILABLE")
    for ref in v["source_refs"]:
        u.get(
            "document_versions" if ref["kind"] == "document" else "transcripts",
            ref["version_id"],
        )
    validate(SCHEMAS["ConfirmedReportBody"], v["body"])
    validate_followup_keys(v["body"])
    for f in v["body"]["followups"]:
        require(
            active_user_by_id(u, f["assignee_id"]) is not None,
            "REQUIRED_FIELDS_UNCONFIRMED",
            422,
        )
        if f["judge_id"]:
            require(f["judge_id"] != f["assignee_id"], "SELF_EVIDENCE_JUDGMENT", 403)
            require(
                active_user_by_id(u, f["judge_id"]) is not None,
                "REQUIRED_FIELDS_UNCONFIRMED",
                422,
            )
        if f["conditions"]["rule_key"] == "manual":
            require(bool(f["judge_id"]), "REQUIRED_FIELDS_UNCONFIRMED", 422)
    require(
        any(
            r.get("required_recipient") and r["recipient_role"] == "recipient"
            for r in recipients
        )
        or bool(v["body"]["followups"])
        or any(user_by_email(u, r["email"]) for r in recipients),
        "REQUIRED_FIELDS_UNCONFIRMED",
        422,
    )


def request_context(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    app: Runtime,
    *,
    lock: bool,
    verified: VerifiedFiles | None = None,
    metadata_only: bool = False,
) -> tuple[dict, dict, str, list[dict]]:
    rep = review_report_access(u, p["report_id"], a, lock=lock)
    require(rep["latest_revision_id"] == b["expected_revision_id"], "REVISION_CONFLICT")
    require(not dirty(u, rep), "UNCOMMITTED_CHANGES")
    v = revision_by_id(u, rep["latest_revision_id"])
    require_independent_review(u, v)
    require_followup_assignees(
        u,
        a,
        v["owner_company_id"],
        {
            item["assignee_id"]
            for item in v["body"]["followups"]
            if item.get("assignee_id")
        },
    )
    check_config(u, v, app, verified=verified, metadata_only=metadata_only)
    ass = u.one("review_assignments", workflow_id=v["workflow_id"])
    require(ass is not None and ass["reviewer_id"] != a, "SELF_APPROVAL", 403)
    require_reviewer(u, a, ass["reviewer_id"], v["owner_company_id"])
    if v["owner_company_id"]:
        authorize_company(u, v["owner_company_id"], ass["reviewer_id"])
        require(ass["reviewer_id"] not in v["contributor_ids"], "SELF_APPROVAL", 403)
    require(
        not u.one("approvals", revision_id=v["id"])
        and not u.one("review_requests", revision_id=v["id"], status="pending")
    )
    dg = digest(v["delivery_config"])
    outputs = outputs_for_revision(
        u, v["id"], config_digest=review_output_config_digest(u, v)
    )
    require(
        {o["id"] for o in outputs} == set(b["output_ids"])
        and {o["audience_key"] for o in outputs}
        == {"full", *[audience(r) for r in v["delivery_config"]["recipients"]]},
        "APPROVAL_OUTPUT_MISMATCH",
    )
    require(bool(active_slot_for_run(u, a, v["run_id"])))
    return v, ass, dg, outputs


def linked_files(u: UnitOfWork, v: dict) -> set[str]:
    linked = set(v["delivery_config"]["attachment_ref_ids"])
    if v["body"].get("body_format") == "template_data_v2":
        return linked
    if v["owner_company_id"]:
        return linked
    for item in v["body"]["sections"] + v["body"]["followups"]:
        for source in item.get("source_refs", []):
            if source["kind"] == "document":
                version = owned_version(u, source["version_id"], v["owner_id"])
                if version["file_ref_id"]:
                    linked.add(version["file_ref_id"])
    return linked


def _review_file_ref(u: UnitOfWork, v: dict, ref_id: str) -> dict:
    company_id = v["owner_company_id"]
    if company_id:
        ref = file_ref_by_id(u, ref_id)
        require(
            ref["owner_company_id"] == company_id
            and ref["kind"] in {"report_pdf", "recipient_pdf"},
            "APPROVAL_OUTPUT_MISMATCH",
        )
        return ref
    return owned_file_ref(u, ref_id, v["owner_id"])


def request_review(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    verified: VerifiedFiles | None = None,
) -> tuple[dict, str, str, list[str]]:
    v, ass, dg, outputs = request_context(u, a, b, p, app, lock=True, verified=verified)
    sender = {}
    config = v["delivery_config"]
    if v["owner_company_id"]:
        for source_id in config["output_source_ids"]:
            source = owned_source(u, a, source_id)
            require(
                source["kind"] == "pc"
                and source["purpose"] == "output"
                and source["status"] == "active"
                and source["device_id"],
                "INVALID_STATE",
            )
        if config["recipients"] or config["output_source_ids"]:
            sender["sender_user_id"] = a
        if config["recipients"]:
            sender["sender_integration_id"] = integration(u, a, "gmail_send")["id"]
    r = u.add(
        "review_requests",
        revision_id=v["id"],
        workflow_id=v["workflow_id"],
        reviewer_id=ass["reviewer_id"],
        status="pending",
        assigned_at=ass["assigned_at"],
        requested_at=u.timestamp,
        config_digest=dg,
        **sender,
    )
    for o in outputs:
        ref = _review_file_ref(u, v, o["file_ref_id"])
        read_ref(u, app.storage, ref, verified=verified)
        if not v["owner_company_id"]:
            grant(u, ref, ass["reviewer_id"], f"review:{v['workflow_id']}")
        u.add("review_request_outputs", review_request_id=r["id"], output_id=o["id"])
    # A review grants only its actual evidence versions, never a folder.
    for ref_id in linked_files(u, v):
        ref = owned_file_ref(u, ref_id, v["owner_id"])
        read_ref(u, app.storage, ref, verified=verified)
        grant(u, ref, ass["reviewer_id"], f"review:{v['workflow_id']}")
    await_review(u, v["run_id"])
    superseded = [
        old["id"]
        for old in u.rows(
            "review_requests", workflow_id=v["workflow_id"], status="rejected"
        )
        if old["revision_id"] != v["id"]
    ]
    return summary(u, r), ass["reviewer_id"], v["workflow_id"], superseded


def pending_reviews_for_user(u: UnitOfWork, user_id: str) -> list[dict]:
    result = []
    for r in u.rows("review_requests", reviewer_id=user_id, status="pending"):
        if not u.one(
            "review_assignments", workflow_id=r["workflow_id"], reviewer_id=user_id
        ):
            continue
        try:
            revision = revision_by_id(u, r["revision_id"])
            if revision["owner_company_id"]:
                review_access(u, r["id"], user_id)
            result.append(summary(u, r))
        except AppError as exc:
            if exc.status != 404:
                raise
    return result


def list_reviews(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    status = q.get("status", "pending")
    if q.get("scope", "assigned") == "owned":
        candidates = [
            row
            for revision in revisions_for_owner(u, a)
            for row in u.rows(
                "review_requests", revision_id=revision["id"], status=status
            )
        ]
    else:
        candidates = u.rows("review_requests", reviewer_id=a, status=status)

    result = []
    for row in candidates:
        try:
            checked, _, report = review_access(u, row["id"], a)
            from app.modules.classification import authorize_report_review_read

            authorize_report_review_read(u, a, report["id"])
            if checked["status"] == status:
                result.append(summary(u, checked))
        except AppError as exc:
            if exc.status not in {403, 404}:
                raise
    return page(result, q)


def get_review(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    r, v, rep = review_access(u, p["review_id"], a)
    from app.modules.classification import (
        authorize_internal_output,
        authorize_report_review_read,
    )

    authorize_report_review_read(u, a, rep["id"])
    blockers = []
    if dirty(u, rep):
        blockers.append("UNCOMMITTED_CHANGES")
    if rep["latest_revision_id"] != v["id"]:
        blockers.append("REVISION_CONFLICT")
    decision_eligible = (
        r["status"] == "pending" and a == r["reviewer_id"] and not blockers
    )
    if decision_eligible and v["owner_company_id"]:
        try:
            review_access(u, r["id"], a, True, lock=False)
        except AppError as error:
            if error.status not in {403, 404, 409}:
                raise
            decision_eligible = False
    can_approve = decision_eligible
    if can_approve:
        try:
            authorize_internal_output(u, a, "report", rep["id"])
        except AppError as error:
            if error.info.get("code") not in {
                "CLASSIFICATION_DENIED",
                "RESOURCE_NOT_FOUND",
            }:
                raise
            blockers.append("CLASSIFICATION_DENIED")
            can_approve = False
    findings = [
        f
        for c in checks_for_revision(u, v["id"])
        if c["edit_session_id"] is None
        for f in (c["findings"] or [])
    ]
    reviewer_assigned = a != v["owner_id"]
    safety_findings = safety_findings_for_revision(
        u,
        v["id"],
        app.config.report_link_allowed_domains,
        actor_id=a,
        reviewer_assigned=reviewer_assigned,
    )
    for finding in findings + safety_findings:
        if finding["kind"] in {"link_warning", "instruction_warning"}:
            finding["source_refs"] = accessible_revision_source_refs(
                u,
                v,
                finding.get("source_refs") or [],
                a,
                reviewer_assigned,
            )
    seen_findings = {digest(finding) for finding in findings}
    for finding in safety_findings:
        key = digest(finding)
        if key not in seen_findings:
            findings.append(finding)
            seen_findings.add(key)
    warning_ack = _warning_acknowledgement_dto(u, r, v, rep, a)
    return {
        "review": summary(u, r),
        "revision": revision_dto(
            u,
            v,
            a,
            reviewer_assigned=reviewer_assigned,
            flow_review_authorized=reviewer_assigned
            and r["status"] in {"pending", "approved", "rejected"},
            font_paths=(app.config.pdf_font_regular, app.config.pdf_font_bold),
        ),
        "findings": findings,
        "permitted_attachments": [
            file_dto_for_id(u, id) for id in v["delivery_config"]["attachment_ref_ids"]
        ],
        "outputs": [output_dto(u, o) for o in output_rows(u, r)],
        "can_approve": can_approve,
        "can_reject": decision_eligible,
        "blocking_codes": blockers,
        "sensitive_warning_acknowledgement": warning_ack,
    }


def approval_dto(r: dict, delivery_ids: list[str], storage_ids: list[str]) -> dict:
    return dto(
        "Approval",
        r,
        output_ids=r["snapshot"]["output_ids"],
        delivery_message_ids=delivery_ids,
        storage_task_ids=storage_ids,
    )


def approval_context(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    app: Runtime,
    *,
    lock: bool,
    verified: VerifiedFiles | None = None,
    metadata_only: bool = False,
) -> tuple[dict, dict, dict, list[dict]]:
    r, v, rep = review_access(u, p["review_id"], a, True, lock=lock)
    require(r["status"] == "pending", "APPROVAL_ALREADY_DECIDED")
    require(
        rep["latest_revision_id"] == v["id"] == b["expected_revision_id"],
        "REVISION_CONFLICT",
    )
    require(not dirty(u, rep), "UNCOMMITTED_CHANGES")
    require(
        r["config_digest"]
        == b["expected_config_digest"]
        == digest(v["delivery_config"]),
        "APPROVAL_OUTPUT_MISMATCH",
    )
    require(
        active_slot_for_run(u, review_author(u, v), v["run_id"]),
        "INVALID_STATE",
    )
    require(
        run_by_id(u, v["run_id"])["status"] == "review_pending",
        "INVALID_STATE",
    )
    check_config(u, v, app, verified=verified, metadata_only=metadata_only)
    if v["template_id"]:
        version = template_by_id(
            u,
            v["template_id"],
            review_author(u, v),
            company_id=v.get("owner_company_id"),
        )
        require_confirmed_template_fields(v["body"], version["schema"])
    outputs = output_rows(u, r)
    expected_output_digest = review_output_config_digest(u, v)
    require(
        all(o["config_digest"] == expected_output_digest for o in outputs),
        "APPROVAL_OUTPUT_MISMATCH",
    )
    return r, v, rep, outputs


def file_verification_context(
    u: UnitOfWork, a: str, b: dict, p: dict, app: Runtime, operation: str
) -> list[FileSnapshot]:
    if operation == "approveReport":
        _, v, _, outputs = approval_context(
            u, a, b, p, app, lock=False, metadata_only=True
        )
        ref_ids = set(v["delivery_config"]["attachment_ref_ids"])
    else:
        v, _, _, outputs = request_context(
            u, a, b, p, app, lock=False, metadata_only=True
        )
        ref_ids = linked_files(u, v)
    ref_ids.update(output["file_ref_id"] for output in outputs)
    return [
        ref_snapshot(u, _review_file_ref(u, v, ref_id)) for ref_id in sorted(ref_ids)
    ]


def freeze_approval(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    verified: VerifiedFiles | None = None,
) -> tuple[dict, dict, dict, dict]:
    r, v, rep, outputs = approval_context(u, a, b, p, app, lock=True, verified=verified)
    from app.modules.classification import authorize_internal_output

    authorize_internal_output(u, a, "report", rep["id"])
    from app.modules.report import guard_approval

    guard_approval(v)
    output_map = {o["audience_key"]: o for o in outputs}
    snap = {
        "output_ids": [o["id"] for o in outputs],
        "delivery_config": v["delivery_config"],
        "author_name": output_map["full"]["author_name"],
        "title": v["title"],
        "body": v["body"],
        "revision_id": v["id"],
    }
    core_ids = {a, *(f["assignee_id"] for f in v["body"]["followups"])}
    core_emails = {user["email"].casefold() for user in users_by_ids(u, core_ids)}
    snap["core_recipient_emails"] = sorted(
        rec["email"].casefold()
        for rec in v["delivery_config"]["recipients"]
        if rec["email"].casefold() in core_emails
        and rec["recipient_role"] == "recipient"
    )
    if v["owner_company_id"] and v["delivery_config"]["recipients"]:
        require(
            r["sender_user_id"] == review_author(u, v)
            and r["sender_integration_id"] is not None,
            "APPROVAL_OUTPUT_MISMATCH",
        )
        snap["sender"] = {
            "user_id": r["sender_user_id"],
            "integration_id": r["sender_integration_id"],
        }
    if v["owner_company_id"] and v["delivery_config"]["output_source_ids"]:
        require(r["sender_user_id"] == review_author(u, v), "APPROVAL_OUTPUT_MISMATCH")
        snap["pc_sender"] = {
            "user_id": r["sender_user_id"],
            "source_ids": v["delivery_config"]["output_source_ids"],
        }
    approval = u.add(
        "approvals",
        review_request_id=r["id"],
        revision_id=v["id"],
        reviewer_id=a,
        approved_at=u.timestamp,
        snapshot=snap,
        snapshot_sha256=digest(snap),
    )
    for o in outputs:
        ref = _review_file_ref(u, v, o["file_ref_id"])
        f = file_dto(u, ref)
        read_ref(u, app.storage, ref, verified=verified)
        u.add(
            "approval_files",
            approval_id=approval["id"],
            file_ref_id=ref["id"],
            output_id=o["id"],
            audience_key=o["audience_key"],
            role="pdf",
            frozen_sha256=f["sha256"],
            frozen_size=f["size_bytes"],
        )
    for rec in v["delivery_config"]["recipients"]:
        key = audience(rec)
        o = output_map[key]
        for ref_id in rec["attachment_ref_ids"]:
            ref = file_ref_by_id(u, ref_id)
            f = file_dto(u, ref)
            u.add(
                "approval_files",
                approval_id=approval["id"],
                file_ref_id=ref_id,
                audience_key=key,
                role="attachment",
                frozen_sha256=f["sha256"],
                frozen_size=f["size_bytes"],
                source_version_id=ref["resource_id"],
            )
    return approval, v, rep, r


def finish_approval(u: UnitOfWork, approval: dict, v: dict, rep: dict, r: dict) -> None:
    u.change(
        "review_requests", {"id": r["id"]}, status="approved", decided_at=u.timestamp
    )
    mark_approved(u, v["run_id"])
    from app.modules.report import mark_approval_conflict

    mark_approval_conflict(u, rep["id"], approval["id"])
    author = review_author(u, v)
    release(u, author, v["run_id"])
    u.bump(author)


def reject(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> tuple[dict, str, str]:
    r, v, rep = review_access(u, p["review_id"], a, True)
    require(r["status"] == "pending", "APPROVAL_ALREADY_DECIDED")
    require(
        rep["latest_revision_id"] == v["id"] == b["expected_revision_id"],
        "REVISION_CONFLICT",
    )
    require(
        bool(b["reason"].strip())
        and bool(b["section_ids"])
        and set(b["section_ids"]) <= reviewable_section_ids(v["body"]),
        "VALIDATION_ERROR",
        422,
    )
    u.change(
        "review_requests",
        {"id": r["id"]},
        status="rejected",
        decided_at=u.timestamp,
        decision_reason={"reason": b["reason"], "section_ids": b["section_ids"]},
    )
    resume_editing(u, v["run_id"])
    return (
        summary(u, u.get("review_requests", r["id"])),
        review_author(u, v),
        v["workflow_id"],
    )


def approval_records(u: UnitOfWork, a: str, report_id: str) -> list[dict]:
    rep = report_access(u, report_id, a)
    return [
        ap
        for v in revisions_for_report(u, rep["id"])
        for ap in u.rows("approvals", revision_id=v["id"])
    ]


OPERATIONS = {
    "listReviewRequests": list_reviews,
    "getReview": get_review,
    "acknowledgeSensitiveWarnings": acknowledge_sensitive_warnings,
}


def current_reviewer_ids(u: UnitOfWork, workflow_ids: Sequence[str]) -> set[str]:
    """Return only reviewers assigned to workflows at the current moment."""
    return {
        assignment["reviewer_id"]
        for workflow_id in set(workflow_ids)
        if (assignment := u.one("review_assignments", workflow_id=workflow_id))
        and assignment["reviewer_id"]
    }
