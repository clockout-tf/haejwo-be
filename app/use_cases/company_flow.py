"""회사 운영 API. 운영 계정은 업무 콘텐츠를 조회할 수 없다."""

from datetime import datetime
from typing import TYPE_CHECKING

from app.core.contracts import dto, page
from app.core.exceptions import AppError, require
from app.modules import report, review
from app.modules.auth import (
    active_user_by_id,
    companies,
    company_grants,
    company_teams,
    require_service_admin,
)
from app.modules.document import company_documents
from app.modules.lifecycle import company_purge, schedule_team_purge
from app.modules.report import cancel_run_edits, company_report_assets
from app.modules.service_ops.service import audit
from app.modules.workflow import company_work_counts
from app.modules.workflow import service as workflow_service
from app.platform.database.store import UnitOfWork
from app.use_cases import (
    company_asset_deletion,
    company_retirement,
    template_registrations,
)

if TYPE_CHECKING:
    from app.bootstrap import ApiRuntime, Runtime


def lock_participants(
    u: UnitOfWork, operation: str, actor: str, body: dict, path: dict
) -> list[str]:
    if operation in company_teams.MUTATIONS:
        return sorted(company_teams.affected_users(u, operation, actor, body, path))
    if operation == "retireOpsCompany":
        require_service_admin(u, actor)
        return sorted({actor} | company_retirement.participants(u, path["company_id"]))
    if operation == "reassignCompanyWorkflow":
        companies.authorize(u, path["company_id"], actor, admin=True)
        work = _company_workflow(u, path["company_id"], path["workflow_id"])
        return sorted(
            {actor, work["assignee_user_id"], body["assignee_user_id"]} - {None}
        )
    if operation == "resumeCompanyRun":
        run = workflow_service.run_by_id(u, path["run_id"])
        require(
            run["owner_company_id"] is not None and run["assignee_user_id"] == actor,
            "RESOURCE_NOT_FOUND",
            404,
        )
        return sorted(
            {actor} | review.participant_ids_for_workflow(u, run["workflow_id"])
        )
    if operation == "reassignCompanySchedule":
        companies.authorize(u, path["company_id"], actor, admin=True)
        schedule = workflow_service.company_schedule(
            u, path["company_id"], path["schedule_id"]
        )
        return sorted(
            {actor, schedule["assignee_user_id"], body["assignee_user_id"]} - {None}
        )
    affected = {
        "createOpsCompany": body.get("initial_admin_id"),
        "setCompanyMembership": path.get("user_id"),
        "setOpsCompanyMembership": path.get("user_id"),
        "recoverCompanyAdmin": body.get("replacement_admin_id"),
        "setCompanyGrant": body.get("user_id"),
    }.get(operation)
    return sorted({actor, affected} - {None})


def list_mine(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    return companies.my_companies(u, actor, query)


def list_ops(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    require_service_admin(u, actor)
    audit(u, actor, "listOpsCompanies", query)
    rows = sorted(u.rows("companies"), key=lambda row: row["id"])
    return page([companies.company_dto(row) for row in rows], query)


def create_company(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    require_service_admin(u, actor, lock=True)
    row = companies.create(
        u, body["name"], body["initial_admin_id"], body["quota_bytes"]
    )
    audit(
        u, actor, "createOpsCompany", query, target_kind="company", target_id=row["id"]
    )
    return companies.company_dto(row)


def list_ops_members(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    require_service_admin(u, actor)
    company = u.get("companies", path["company_id"])
    audit(
        u,
        actor,
        "listOpsCompanyMembers",
        query,
        target_kind="company",
        target_id=company["id"],
    )
    return companies.members(u, company["id"], query)


def list_members(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company, _ = companies.authorize(u, path["company_id"], actor, admin=True)
    return companies.members(u, company["id"], query, max_limit=1000)


def lookup_member(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company, _ = companies.authorize(u, path["company_id"], actor, admin=True)
    return companies.lookup_member(u, company["id"], body["email"])


def change_membership(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company, _ = companies.authorize(
        u, path["company_id"], actor, admin=True, write=True
    )
    return companies.set_membership(
        u,
        company,
        path["user_id"],
        body,
        on_departure=_handle_company_member_departure,
    )


def change_ops_membership(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    require_service_admin(u, actor, lock=True)
    company = u.get("companies", path["company_id"], lock=True)
    result = companies.set_membership(
        u,
        company,
        path["user_id"],
        body,
        on_departure=_handle_company_member_departure,
    )
    audit(
        u,
        actor,
        "setOpsCompanyMembership",
        query,
        target_kind="company",
        target_id=company["id"],
    )
    return result


def _handle_company_member_departure(
    u: UnitOfWork, company_id: str, user_id: str
) -> None:
    company_retirement.pause_company_assignee(u, company_id, user_id)
    from app.modules.settings import (
        revoke_company_pc_input_source_designations_for_member,
    )

    revoke_company_pc_input_source_designations_for_member(u, company_id, user_id)


def recover_admin(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    require_service_admin(u, actor, lock=True)
    company = u.get("companies", path["company_id"], lock=True)
    result = companies.recover_admin(
        u,
        company,
        body["replacement_admin_id"],
        body["expected_company_revision"],
    )
    audit(
        u,
        actor,
        "recoverCompanyAdmin",
        query,
        target_kind="company",
        target_id=company["id"],
    )
    return result


def rename_company(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company, _ = companies.authorize(
        u, path["company_id"], actor, admin=True, write=True
    )
    companies.check_revision(company, body["expected_company_revision"])
    name = body["name"].strip()
    require(name, "VALIDATION_ERROR", 422)
    if name != company["name"]:
        companies.bump_revision(u, company, name=name)
    return companies.company_dto(u.get("companies", company["id"]))


def replay(
    u: UnitOfWork,
    actor: str,
    operation: str,
    result_id: str | None,
    body: dict,
    path: dict,
) -> dict:
    if operation == "resumeCompanyRun":
        run = workflow_service.run_by_id(u, result_id or path["run_id"])
        return _resume_run_dto(u, run, actor)
    if operation in {
        "createOpsCompany",
        "setOpsCompanyMembership",
        "recoverCompanyAdmin",
    }:
        require_service_admin(u, actor, lock=True)
        company = u.get("companies", result_id or path["company_id"])
    else:
        company, _ = companies.authorize(u, path["company_id"], actor, admin=True)
    if operation in company_teams.MUTATIONS:
        return company_teams.result(u, company["id"], result_id)
    if operation in {"setCompanyMembership", "setOpsCompanyMembership"}:
        member = companies.membership(u, company["id"], path["user_id"])
        require(member is not None, "RESOURCE_NOT_FOUND", 404)
        return companies.member_dto(u, member)
    if operation == "lookupCompanyMember":
        return companies.lookup_member(u, company["id"], body["email"])
    if operation in company_documents.COMMANDS:
        return company_documents.result(u, company["id"], result_id)
    if operation == "reassignCompanyWorkflow":
        return _work_item(u, _company_workflow(u, company["id"], path["workflow_id"]))
    if operation == "reassignCompanySchedule":
        return workflow_service.company_schedule_summary(
            workflow_service.company_schedule(u, company["id"], path["schedule_id"])
        )
    if operation == "setCompanyTemplateEnabled":
        return template_registrations.company_template(
            u, company["id"], path["template_id"]
        )
    if operation == company_asset_deletion.DELETE:
        return company_purge.asset_purge_status(u, company["id"], result_id)
    if operation == "setCompanyGrant":
        return company_grants.get(u, company["id"], result_id)
    return companies.company_dto(company)


def preview_retirement(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    require_service_admin(u, actor, lock=True)
    company = u.get("companies", path["company_id"], lock=True)
    result = company_retirement.preview(u, company, body["expected_revision"])
    audit(
        u,
        actor,
        "previewOpsCompanyRetirement",
        query,
        target_kind="company",
        target_id=company["id"],
    )
    return result


def retire_company(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    require_service_admin(u, actor, lock=True)
    company = u.get("companies", path["company_id"], lock=True)
    require(
        company_retirement.participants(u, company["id"])
        <= set(query["_locked_user_ids"]),
        "REVISION_CONFLICT",
    )
    result = company_retirement.retire(u, actor, company, body)
    audit(
        u,
        actor,
        "retireOpsCompany",
        query,
        target_kind="company",
        target_id=company["id"],
    )
    return result


def get_company_purge(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    require_service_admin(u, actor)
    result = company_retirement.get_task(u, path["company_id"], path["purge_id"])
    audit(
        u,
        actor,
        "getCompanyPurge",
        query,
        target_kind="company",
        target_id=path["company_id"],
    )
    return result


def write_company_document(
    u: UnitOfWork,
    actor: str,
    body: dict,
    path: dict,
    query: dict,
    app: "Runtime",
    *,
    operation_id: str,
    verified: company_documents.VerifiedDocument,
) -> dict:
    company, original = company_documents.prepare_context(
        u, operation_id, actor, path["company_id"], body, lock=True
    )
    require(verified.source == original, "REVISION_CONFLICT")
    return company_documents.persist(u, app, actor, company, body["org_id"], verified)


def list_assets(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company_id = path["company_id"]
    _, member = companies.authorize(u, company_id, actor)
    org_id = query.get("org_id")
    if org_id:
        companies.team_for_company(u, company_id, org_id)
    kind = query.get("kind")
    assets = []
    if kind in {None, "document"}:
        assets.extend(
            company_documents.company_document_assets(
                u,
                actor,
                company_id,
                is_admin=member["is_admin"],
                org_id=org_id,
            )
        )
    if kind in {None, "report"}:
        assets.extend(company_report_assets(u, actor, company_id, org_id=org_id))
    return page(sorted(assets, key=lambda item: item["id"]), query)


def _query_period(query: dict) -> tuple[datetime, datetime]:
    start = datetime.fromisoformat(query["start_at"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(query["end_at"].replace("Z", "+00:00"))
    require(start < end, "VALIDATION_ERROR", 422)
    return start, end


def _usage(u: UnitOfWork, company: dict, query: dict) -> dict:
    start, end = _query_period(query)
    company_id = company["id"]
    ledger = u.one("company_storage_usage", company_id=company_id)
    return {
        "company_id": company_id,
        "as_of": u.timestamp,
        "storage": {
            "used_bytes": ledger["used_bytes"],
            "reserved_bytes": ledger["reserved_bytes"],
            "quota_bytes": company["quota_bytes"],
        },
        "ai": workflow_service.company_ai_usage(u, company_id, start, end),
    }


def get_usage(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company, _ = companies.authorize(u, path["company_id"], actor, admin=True)
    return _usage(u, company, query)


def get_ops_usage(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    require_service_admin(u, actor)
    company = u.get("companies", path["company_id"])
    result = _usage(u, company, query)
    audit(
        u,
        actor,
        "getOpsCompanyUsage",
        query,
        target_kind="company",
        target_id=company["id"],
    )
    return result


def _company_workflow(
    u: UnitOfWork, company_id: str, workflow_id: str, *, lock=False
) -> dict:
    row = u.one("workflows", id=workflow_id, owner_company_id=company_id, lock=lock)
    require(row is not None, "RESOURCE_NOT_FOUND", 404)
    return row


def _latest_run(u: UnitOfWork, work: dict, *, lock=False) -> dict | None:
    return max(
        u.rows(
            "workflow_runs",
            workflow_id=work["id"],
            owner_company_id=work["owner_company_id"],
            lock=lock,
        ),
        key=lambda run: (run["created_at"], run["id"]),
        default=None,
    )


def _work_item(u: UnitOfWork, work: dict) -> dict:
    run = _latest_run(u, work)
    template = u.one("report_templates", id=run["template_id"]) if run else None
    report = u.one(
        "reports", workflow_id=work["id"], owner_company_id=work["owner_company_id"]
    )
    return dto(
        "CompanyWorkItem",
        work,
        workflow_id=work["id"],
        report_id=report["id"] if report else None,
        run_id=run["id"] if run else None,
        title=template["schema"].get("title", template["template_key"])
        if template
        else "회사 업무",
        status=run["status"] if run else "unassigned",
        org_id=(work["work_context"] or {}).get("org_id"),
        state_version=run["state_version"] if run else 1,
    )


def work_summary(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company_id = path["company_id"]
    companies.authorize(u, company_id, actor, admin=True)
    org_id = query.get("org_id")
    if org_id:
        companies.team_for_company(u, company_id, org_id)
    start, end = _query_period(query)
    return {
        "company_id": company_id,
        "org_id": org_id,
        "start_at": start,
        "end_at": end,
        "as_of": u.timestamp,
        "counts_by_status": company_work_counts(u, company_id, org_id, start, end),
    }


def list_workflows(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company, _ = companies.authorize(u, path["company_id"], actor, admin=True)
    if org_id := query.get("org_id"):
        companies.team_for_company(u, company["id"], org_id)
    work = sorted(
        u.rows("workflows", owner_company_id=company["id"]), key=lambda row: row["id"]
    )
    if "start_at" in query or "end_at" in query:
        require(
            bool(query.get("start_at") and query.get("end_at")), "VALIDATION_ERROR", 422
        )
        start, end = _query_period(query)
        work = [row for row in work if start <= row["created_at"] < end]
    return page(
        [
            _work_item(u, row)
            for row in work
            if not org_id or (row["work_context"] or {}).get("org_id") == org_id
        ],
        query,
        key="workflow_id",
    )


def reassign_workflow(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company, _ = companies.authorize(
        u, path["company_id"], actor, admin=True, write=True
    )
    companies.check_revision(company, body["expected_company_revision"])
    work = _company_workflow(u, company["id"], path["workflow_id"], lock=True)
    run = _latest_run(u, work, lock=True)
    require(
        run and run["state_version"] == body["expected_state_version"],
        "REVISION_CONFLICT",
    )
    require(
        run["status"] == "blocked" and run["blocked_stage"] == "assignee_unavailable"
    )
    assignee = body["assignee_user_id"]
    member = companies.membership(u, company["id"], assignee)
    require(
        member and member["active"] and active_user_by_id(u, assignee),
        "RESOURCE_NOT_FOUND",
        404,
    )
    if org_id := (work["work_context"] or {}).get("org_id"):
        companies.team_for_company(u, company["id"], org_id)
        require(
            u.one("org_memberships", org_id=org_id, user_id=assignee, active=True),
            "RESOURCE_NOT_FOUND",
            404,
        )
    u.change("workflows", {"id": work["id"]}, assignee_user_id=assignee)
    u.change(
        "workflow_runs",
        {"id": run["id"]},
        assignee_user_id=assignee,
        assignment_epoch=run["assignment_epoch"] + 1,
        state_version=run["state_version"] + 1,
    )
    companies.bump_revision(u, company, permissions_changed=True)
    u.bump(assignee)
    return _work_item(u, u.get("workflows", work["id"]))


def _resume_run_dto(u: UnitOfWork, run: dict, actor: str) -> dict:
    from app.use_cases.input_flow import run_dto

    _require_resume_access(u, run, actor)
    return run_dto(u, run, actor=actor)


def _require_resume_access(u: UnitOfWork, run: dict, actor: str) -> None:
    company_id = run.get("owner_company_id")
    require(company_id is not None, "RESOURCE_NOT_FOUND", 404)
    companies.authorize(u, company_id, actor, write=True)
    require(run["assignee_user_id"] == actor, "RESOURCE_NOT_FOUND", 404)
    require(active_user_by_id(u, actor) is not None, "RESOURCE_NOT_FOUND", 404)
    work = workflow_service.workflow_by_id(u, run["workflow_id"])
    if org_id := (work.get("work_context") or {}).get("org_id"):
        companies.require_team_member(u, org_id, actor, company_id=company_id)


def _resume_needs_slot(run: dict) -> bool:
    status = run["resume_status"]
    return status in {
        "collecting",
        "generating",
        "checking",
        "editing",
        "review_pending",
    } or (status == "blocked" and bool(run["resume_slot_held"]))


def _current_review_context(
    u: UnitOfWork, run: dict
) -> tuple[dict | None, dict | None, dict | None]:
    report_row = report.report_for_workflow(u, run["workflow_id"])
    if not report_row or not report_row["latest_revision_id"]:
        return None, u.one("review_assignments", workflow_id=run["workflow_id"]), None
    try:
        revision = report.revision_by_id(u, report_row["latest_revision_id"])
    except AppError as error:
        if error.status == 404:
            return (
                None,
                u.one("review_assignments", workflow_id=run["workflow_id"]),
                None,
            )
        raise
    assignment = u.one("review_assignments", workflow_id=run["workflow_id"])
    pending = (
        u.one(
            "review_requests",
            revision_id=revision["id"],
            workflow_id=run["workflow_id"],
            status="pending",
        )
        if revision
        else None
    )
    return revision, assignment, pending


def _review_assignment_is_valid(
    u: UnitOfWork, run: dict, revision: dict | None, assignment: dict | None
) -> bool:
    if not revision or revision["run_id"] != run["id"] or not assignment:
        return False
    reviewer_id = assignment["reviewer_id"]
    member = companies.membership(u, run["owner_company_id"], reviewer_id)
    return bool(
        active_user_by_id(u, reviewer_id)
        and member
        and member["active"]
        and reviewer_id != run["assignee_user_id"]
        and reviewer_id not in (revision.get("contributor_ids") or [])
    )


def _pending_review_request_is_valid(u: UnitOfWork, run: dict) -> bool:
    revision, assignment, pending = _current_review_context(u, run)
    if not (pending and _review_assignment_is_valid(u, run, revision, assignment)):
        return False
    return bool(
        pending["reviewer_id"] == assignment["reviewer_id"]
        and pending["assigned_at"] == assignment["assigned_at"]
    )


def _resume_queue_position(u: UnitOfWork, run: dict) -> tuple[datetime, int]:
    return (
        run["queue_at"] or u.timestamp,
        run["queue_order"] or workflow_service.queue_sequence(u),
    )


def _resume_has_earlier_waiter(
    u: UnitOfWork, actor: str, queue_at: datetime, queue_order: int
) -> bool:
    queued = workflow_service.waiting_runs(u, actor)
    if queued and (queued[0]["queue_at"], queued[0]["queue_order"]) < (
        queue_at,
        queue_order,
    ):
        return True
    occurrences = workflow_service.eligible_queued_occurrences(
        u, actor, include_company=True
    )
    return bool(
        occurrences
        and (occurrences[0]["scheduled_at"], occurrences[0]["registration_order"])
        < (queue_at, queue_order)
    )


def _restore_interrupted_input_jobs(u: UnitOfWork, run: dict, actor: str) -> None:
    from app.modules import document
    from app.platform.storage.files import upload_reservation

    jobs = workflow_service.run_jobs(u, run["id"])
    for item in document.inputs_for_run(u, run["id"]):
        if item["status"] != "acquiring":
            continue
        matching = [
            job
            for job in jobs
            if job["kind"] in {"extract_document", "transcribe"}
            and job["target_id"]
            == (item["recording_id"] if job["kind"] == "transcribe" else item["id"])
        ]
        if not matching:
            continue
        job = max(matching, key=lambda row: (row["created_at"], row["id"]))
        if job["status"] == "unknown":
            error = (
                job["error_info"]
                or AppError("RESULT_UNKNOWN", 409, external_result="unknown").info
            )
            document.record_input_failure(u, item["id"], error)
            continue
        if job["status"] != "cancelled":
            continue
        input_ref = job["input_ref"]
        effect_key = None
        if job["kind"] == "extract_document":
            upload_id = input_ref.get("upload_id")
            if not upload_id or upload_id != item.get("upload_id"):
                document.record_input_failure(
                    u,
                    item["id"],
                    AppError("UPLOAD_FAILED", 422, stage="input_collection").info,
                )
                continue
            try:
                upload = upload_reservation(u, upload_id, actor)
            except AppError as error:
                if error.status not in {403, 404}:
                    raise
                upload = None
            if (
                not upload
                or upload["status"] != "staged"
                or not upload.get("staged_object_key")
            ):
                document.record_input_failure(
                    u,
                    item["id"],
                    AppError("UPLOAD_FAILED", 422, stage="input_collection").info,
                )
                continue
            effect_key = (
                f"extract_document:{item['id']}:{upload_id}:"
                f"assignee-{run['assignment_epoch']}"
            )
        workflow_service.register_job(
            u,
            job["kind"],
            job["target_id"],
            actor,
            workflow_id=run["workflow_id"],
            run_id=run["id"],
            input_ref=input_ref,
            effect_key=effect_key,
        )


def _resume_as_editing_if_review_is_invalid(u: UnitOfWork, run: dict) -> dict:
    if run["resume_status"] != "review_pending" or _pending_review_request_is_valid(
        u, run
    ):
        return run
    revision, assignment, _ = _current_review_context(u, run)
    from app.use_cases import review_flow

    review_flow.close_reviews(u, status="cancelled", workflow_id=run["workflow_id"])
    if assignment and not _review_assignment_is_valid(u, run, revision, assignment):
        review.remove_assignment(u, run["workflow_id"])
    u.change(
        "workflow_runs",
        {"id": run["id"]},
        resume_status="editing",
    )
    return {**run, "resume_status": "editing"}


def _prepare_resumable_run(u: UnitOfWork, run: dict, body: dict) -> dict:
    require(
        run["state_version"] == body["expected_state_version"]
        and run["assignment_epoch"] == body["expected_assignment_epoch"],
        "REVISION_CONFLICT",
    )
    require(
        run["status"] == "blocked" and run["blocked_stage"] == "assignee_unavailable",
        "INVALID_STATE",
    )
    require(run["resume_status"] is not None, "INVALID_STATE")
    run = _resume_as_editing_if_review_is_invalid(u, run)
    stage = {
        "generating": "generation",
        "checking": "check",
    }.get(run["resume_status"], run["resume_blocked_stage"])
    if stage == "generation":
        target = ("generate_report", run["id"])
    elif stage == "check":
        report_row = report.report_for_workflow(u, run["workflow_id"])
        target = (
            "check_report",
            report_row["latest_revision_id"] if report_row else None,
        )
    else:
        target = None
    if target and target[1]:
        has_unknown_result = any(
            job["status"] == "unknown"
            and job["kind"] == target[0]
            and job["target_id"] == target[1]
            for job in workflow_service.run_jobs(u, run["id"])
        )
        require(
            not has_unknown_result,
            "INVALID_STATE",
            409,
            "이전 외부 작업 결과가 불명확하여 재개할 수 없습니다.",
        )
    return run


def _queue_resumed_run(
    u: UnitOfWork,
    run: dict,
    queue_at: datetime,
    queue_order: int,
) -> None:
    u.change(
        "workflow_runs",
        {"id": run["id"]},
        status="waiting_slot",
        blocked_stage=None,
        state_version=run["state_version"] + 1,
        queue_at=queue_at,
        queue_order=queue_order,
    )


def _restore_resumed_run(u: UnitOfWork, run: dict, actor: str, app: "Runtime") -> dict:
    from app.use_cases.input_flow import run_dto, try_generation

    status = run["resume_status"]
    blocked_stage = run["resume_blocked_stage"] if status == "blocked" else None
    u.change(
        "workflow_runs",
        {"id": run["id"]},
        status=status,
        blocked_stage=blocked_stage,
        state_version=run["state_version"] + 1,
        queue_at=None,
        queue_order=None,
        resume_status=None,
        resume_blocked_stage=None,
        resume_slot_held=None,
    )
    if status == "generating":
        require(run["generation_input_snapshot"] is not None, "INVALID_STATE")
        workflow_service.register_job(
            u,
            "generate_report",
            run["id"],
            actor,
            workflow_id=run["workflow_id"],
            run_id=run["id"],
            input_ref=run["generation_input_snapshot"],
        )
    elif status == "checking":
        report_row = report.report_for_workflow(u, run["workflow_id"])
        require(report_row and report_row["latest_revision_id"], "INVALID_STATE")
        workflow_service.register_job(
            u,
            "check_report",
            report_row["latest_revision_id"],
            actor,
            workflow_id=run["workflow_id"],
            run_id=run["id"],
        )
    elif status == "collecting":
        _restore_interrupted_input_jobs(u, run, actor)
        try_generation(u, run["id"], app)
    u.bump(actor)
    return run_dto(u, workflow_service.run_by_id(u, run["id"]), actor=actor)


def resume_workflow(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    run_ref = workflow_service.run_by_id(u, path["run_id"])
    company_id = run_ref.get("owner_company_id")
    require(company_id is not None, "RESOURCE_NOT_FOUND", 404)
    companies.authorize(u, company_id, actor, write=True)
    require(active_user_by_id(u, actor) is not None, "RESOURCE_NOT_FOUND", 404)
    work = _company_workflow(u, company_id, run_ref["workflow_id"], lock=True)
    run = _latest_run(u, work, lock=True)
    require(run and run["id"] == path["run_id"], "RESOURCE_NOT_FOUND", 404)
    _require_resume_access(u, run, actor)
    run = _prepare_resumable_run(u, run, body)
    if _resume_needs_slot(run):
        queue_at, queue_order = _resume_queue_position(u, run)
        if workflow_service.active_slot_for_owner(
            u, actor
        ) or _resume_has_earlier_waiter(u, actor, queue_at, queue_order):
            _queue_resumed_run(u, run, queue_at, queue_order)
            return _resume_run_dto(u, workflow_service.run_by_id(u, run["id"]), actor)
        workflow_service.acquire(u, actor, run["id"])
    return _restore_resumed_run(u, run, actor, app)


def activate_waiting_run(u: UnitOfWork, run: dict, app: "Runtime") -> bool:
    actor = run.get("assignee_user_id")
    company_id = run.get("owner_company_id")
    if not actor or not company_id:
        return False
    user = u.get("users", actor, lock=True)
    company = u.one("companies", id=company_id, lock=True)
    member = companies.membership(u, company_id, actor, lock=True)
    if (
        user["status"] != "active"
        or not company
        or company["status"] != "active"
        or not member
        or not member["active"]
    ):
        workflow_service.pause_company_assignee_runs(
            u, company_id, actor, org_id=(run.get("work_context") or {}).get("org_id")
        )
        return False
    org_id = (run.get("work_context") or {}).get("org_id")
    if org_id and (
        not u.one("organizations", id=org_id, company_id=company_id, retired_at=None)
        or not u.one("org_memberships", org_id=org_id, user_id=actor, active=True)
    ):
        workflow_service.pause_company_assignee_runs(
            u, company_id, actor, org_id=org_id
        )
        return False
    work = _company_workflow(u, company_id, run["workflow_id"], lock=True)
    current = _latest_run(u, work, lock=True)
    if (
        not current
        or current["id"] != run["id"]
        or current["status"] != "waiting_slot"
        or current["assignee_user_id"] != actor
        or current["resume_status"] is None
        or workflow_service.active_slot_for_owner(u, actor)
    ):
        return False
    current = _resume_as_editing_if_review_is_invalid(u, current)
    workflow_service.acquire(u, actor, current["id"])
    _restore_resumed_run(u, current, actor, app)
    return True


def reassign_schedule(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company, _ = companies.authorize(
        u, path["company_id"], actor, admin=True, write=True
    )
    companies.check_revision(company, body["expected_company_revision"])
    schedule = workflow_service.company_schedule(
        u, company["id"], path["schedule_id"], lock=True
    )
    require(
        schedule["schedule_version"] == body["expected_schedule_version"],
        "REVISION_CONFLICT",
    )
    require(not schedule["enabled"])
    assignee = body["assignee_user_id"]
    companies.authorize(u, company["id"], assignee)
    require(active_user_by_id(u, assignee), "RESOURCE_NOT_FOUND", 404)
    if org_id := schedule["settings_ref"]["work_context"].get("org_id"):
        companies.require_team_member(u, org_id, assignee, company_id=company["id"])
    result = workflow_service.reassign_company_schedule(u, schedule, assignee)
    companies.bump_revision(u, company, permissions_changed=True)
    u.bump(assignee)
    return result


def set_template_enabled(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    companies.authorize(u, path["company_id"], actor, admin=True, write=True)
    return template_registrations.set_company_template_enabled(
        u, path["company_id"], path["template_id"], body
    )


def list_grants(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company, _ = companies.authorize(u, path["company_id"], actor, admin=True)
    return company_grants.list_grants(u, company["id"], query)


def set_grant(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    company, _ = companies.authorize(
        u, path["company_id"], actor, admin=True, write=True
    )
    return company_grants.set_grant(u, company, body)


def pause_team_runs(
    u: UnitOfWork, company_id: str, org_id: str, users: list[str]
) -> None:
    for user_id in users:
        workflow_service.pause_company_assignee_schedules(
            u, company_id, user_id, org_id=org_id
        )
        for run_id in workflow_service.pause_company_assignee_runs(
            u, company_id, user_id, org_id=org_id
        ):
            cancel_run_edits(u, run_id)


def set_company_team_member(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    team = company_teams.set_member(u, actor, body, path, query, app)
    if body["expected_active"] and not body["active"]:
        pause_team_runs(u, path["company_id"], team["id"], [path["user_id"]])
    return team


def retire_company_team(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    team = company_teams.retire_team(u, actor, body, path, query)
    pause_team_runs(u, path["company_id"], team["id"], query["_locked_user_ids"])
    schedule_team_purge(u, team["id"], team["purge_due_at"])
    return companies.team_dto(team)


OPERATIONS = {
    "listCompanyTeams": company_teams.list_teams,
    "createCompanyTeam": company_teams.create_team,
    "attachCompanyTeam": company_teams.attach_team,
    "setCompanyTeamMembership": set_company_team_member,
    "retireCompanyTeam": retire_company_team,
    "listCompanyGrants": list_grants,
    "setCompanyGrant": set_grant,
    "reassignCompanyWorkflow": reassign_workflow,
    "reassignCompanySchedule": reassign_schedule,
    "setCompanyTemplateEnabled": set_template_enabled,
    company_asset_deletion.PREVIEW: company_asset_deletion.preview,
    company_asset_deletion.DELETE: company_asset_deletion.delete,
    "listCompanyWorkflows": list_workflows,
    "getCompanyWorkSummary": work_summary,
    company_documents.IMPORT: write_company_document,
    company_documents.COPY: write_company_document,
    "listCompanyAssets": list_assets,
    "getCompanyUsage": get_usage,
    "getOpsCompanyUsage": get_ops_usage,
    "resumeCompanyRun": resume_workflow,
    "previewOpsCompanyRetirement": preview_retirement,
    "retireOpsCompany": retire_company,
    "getCompanyPurge": get_company_purge,
    "listMyCompanies": list_mine,
    "listOpsCompanies": list_ops,
    "createOpsCompany": create_company,
    "listOpsCompanyMembers": list_ops_members,
    "listCompanyMembers": list_members,
    "lookupCompanyMember": lookup_member,
    "setCompanyMembership": change_membership,
    "setOpsCompanyMembership": change_ops_membership,
    "recoverCompanyAdmin": recover_admin,
    "renameCompany": rename_company,
}
