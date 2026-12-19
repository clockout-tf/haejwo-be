"""API/Worker의 승인·편집 트랜잭션 조율. 업무 모듈은 이 진입점을 참조하지 않는다."""

from app.bootstrap import Runtime
from app.core.contracts import page
from app.core.exceptions import AppError, require
from app.modules import delivery, reminder, report, review, workflow
from app.modules.auth import (
    authorize_reviewer_lookup,
    find_reviewers,
    integration,
    require_team_member,
)
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import owned_file_ref, ref_snapshot, sha

REVIEW_MUTATIONS = {
    "approveReport",
    "rejectReport",
    "acknowledgeSensitiveWarnings",
    "setReviewer",
    "requestReview",
    "commitEdit",
    "restoreReport",
    "endRun",
}


def mutation_users(
    u: UnitOfWork, actor: str, operation: str, body: dict, path: dict
) -> set[str]:
    """Freeze known review participants before the first write-side lock."""
    users = {actor}
    if operation in {"approveReport", "rejectReport", "acknowledgeSensitiveWarnings"}:
        request, revision, _ = review.review_access(
            u, path["review_id"], actor, True, lock=False
        )
        users.add(review.review_author(u, revision))
        workflow_id = revision["workflow_id"]
    elif operation in {"setReviewer", "requestReview"}:
        parent = report.review_report_access(u, path["report_id"], actor, lock=False)
        workflow_id = parent["workflow_id"]
        if operation == "setReviewer":
            users.add(body["reviewer_id"])
    elif operation == "commitEdit":
        workflow_id = report.workflow_id_for_edit_owner(u, path["edit_id"], actor)
    elif operation == "restoreReport":
        workflow_id = report.report_access(
            u, path["report_id"], actor, True, lock=False
        )["workflow_id"]
    elif operation == "endRun":
        run = workflow.run_access(u, path["run_id"], actor)
        require(
            actor == (run["assignee_user_id"] or run["owner_id"]),
            "RESOURCE_NOT_FOUND",
            404,
        )
        workflow_id = run["workflow_id"]
    else:
        return users
    users.update(review.participant_ids_for_workflow(u, workflow_id))
    return users


def close_reviews(u: UnitOfWork, **scope: str) -> None:
    for review_id in review.close_pending_reviews(u, **scope):
        reminder.close_request(u, "review", review_id)


def search_reviewers(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    key = authorize_reviewer_lookup(u, actor, query["nickname"])
    company = query.get("company_id")
    team = query.get("org_id")
    followup = query.get("role") == "followup_assignee"
    require(not followup or bool(query.get("report_id")), "VALIDATION_ERROR", 422)
    excluded = ()
    if report_id := query.get("report_id"):
        parent = report.review_report_access(u, report_id, actor, lock=False)
        company = parent["owner_company_id"]
        work = workflow.workflow_by_id(u, parent["workflow_id"])
        team = (work["work_context"] or {}).get("org_id") if company else None
        if not followup and company and parent["latest_revision_id"]:
            revision = report.revision_by_id(u, parent["latest_revision_id"])
            excluded = tuple(revision["contributor_ids"] or [])
    elif team:
        require_team_member(u, team, actor, company_id=company)
    return {
        "items": find_reviewers(
            u,
            actor,
            key,
            company_id=company,
            team_id=team,
            excluded=excluded,
            include_self=followup,
        )
    }


def set_reviewer(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    assignment, cancelled = review.set_reviewer(u, actor, body, path, query, app)
    for review_id in cancelled:
        reminder.close_request(u, "review", review_id)
    return assignment


def request_review(
    u: UnitOfWork,
    actor: str,
    body: dict,
    path: dict,
    query: dict,
    app: Runtime,
    *,
    verified: dict | None = None,
) -> dict:
    result, reviewer_id, workflow_id, superseded = review.request_review(
        u, actor, body, path, query, app, verified=verified
    )
    reminder.create_request(u, reviewer_id, workflow_id, "review", result["id"])
    for review_id in superseded:
        reminder.complete(u, "revision", review_id)
    return result


def approval_dto(u: UnitOfWork, record: dict) -> dict:
    return review.approval_dto(record, *delivery.approval_effect_ids(u, record["id"]))


def approve(
    u: UnitOfWork,
    actor: str,
    body: dict,
    path: dict,
    query: dict,
    app: Runtime,
    *,
    verified: dict | None = None,
) -> dict:
    approval, revision, parent, request = review.freeze_approval(
        u, actor, body, path, query, app, verified=verified
    )
    # Missing Gmail permission blocks the delivery later, not the approval itself.
    recipients = revision["delivery_config"]["recipients"]
    integration_id = None
    company_sender = approval["snapshot"].get("sender")
    if company_sender:
        integration_id = company_sender["integration_id"]
    elif recipients:
        try:
            integration_id = integration(u, revision["owner_id"], "gmail_send")["id"]
        except AppError as error:
            if error.info["code"] != "OAUTH_SCOPE_REQUIRED":
                raise
    for recipient in recipients:
        delivery.register_approved_delivery(
            u,
            approval["id"],
            revision,
            recipient,
            report.audience(recipient),
            integration_id,
            sender_id=company_sender["user_id"] if company_sender else None,
            test_delivery_only=app.config.use_test_adapters,
        )
    pc_sender = approval["snapshot"].get("pc_sender")
    for source_id in revision["delivery_config"]["output_source_ids"]:
        delivery.register_approved_storage(
            u,
            approval["id"],
            revision,
            source_id,
            sender_id=pc_sender["user_id"] if pc_sender else None,
        )
    review.finish_approval(u, approval, revision, parent, request)
    reminder.complete(u, "review", request["id"])
    return approval_dto(u, approval)


def reject(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    result, owner, workflow_id = review.reject(u, actor, body, path, query, app)
    reminder.complete(u, "review", result["id"])
    reminder.create_request(u, owner, workflow_id, "revision", result["id"])
    return result


def list_approvals(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return page(
        [
            approval_dto(u, row)
            for row in review.approval_records(u, actor, path["report_id"])
        ],
        query,
    )


def commit_edit(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    result, previous_id = report.commit_edit(u, actor, body, path, query, app)
    close_reviews(u, status="superseded", revision_id=previous_id)
    return result


def restore(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    result, previous_id = report.restore(u, actor, body, path, query, app)
    if previous_id:
        close_reviews(u, status="superseded", revision_id=previous_id)
    return result


def output_review_inputs(u: UnitOfWork, job: dict) -> list[tuple]:
    """Collect existing file snapshots needed by the scheduled review."""
    if not job["input_ref"].get("auto_review"):
        return []
    revision, reviewer, _ = report.auto_review_context(u, job["target_id"])
    ref_ids = review.linked_files(u, revision)
    ref_ids.update(
        row["file_ref_id"] for row in report.outputs_for_revision(u, revision["id"])
    )
    return [
        ref_snapshot(u, owned_file_ref(u, ref_id, revision["owner_id"]))
        for ref_id in sorted(ref_ids)
    ]


def finish_outputs(
    u: UnitOfWork,
    job: dict,
    app: Runtime,
    snapshot: dict,
    rendered: dict,
    verified: dict | None = None,
) -> str:
    revision_id = report.commit_outputs(u, job, app, snapshot, rendered)
    if job["input_ref"].get("auto_review"):
        revision, reviewer, output_ids = report.auto_review_context(u, revision_id)
        owner = revision["owner_id"]
        path = {"report_id": revision["report_id"]}
        set_reviewer(
            u,
            owner,
            {"reviewer_id": reviewer, "expected_revision_id": revision_id},
            path,
            {},
            app,
        )
        files = dict(verified or {})
        for output_id in output_ids:
            output = report.output_by_id(u, output_id)
            ref = owned_file_ref(u, output["file_ref_id"], owner)
            facts = ref_snapshot(u, ref)
            if ref["id"] not in files:
                require(output["audience_key"] in rendered, "ATTACHMENT_UNAVAILABLE")
                data, _ = rendered[output["audience_key"]]
                require(
                    sha(data) == facts[4] and len(data) == facts[5],
                    "ATTACHMENT_UNAVAILABLE",
                )
                files[ref["id"]] = (facts, data)
        request_review(
            u,
            owner,
            {"expected_revision_id": revision_id, "output_ids": output_ids},
            path,
            {},
            app,
            verified=files,
        )
    return revision_id


OPERATIONS = {
    "searchReviewers": search_reviewers,
    "setReviewer": set_reviewer,
    "requestReview": request_review,
    "approveReport": approve,
    "rejectReport": reject,
    "listApprovals": list_approvals,
    "commitEdit": commit_edit,
    "restoreReport": restore,
}
