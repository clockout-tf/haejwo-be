"""기밀 정책 HTTP 요청을 정책 모듈의 공개 계약에 연결한다."""

from dataclasses import asdict
from datetime import datetime
from typing import Literal

from app.bootstrap import Runtime
from app.core.contracts import validate
from app.core.exceptions import AppError, require
from app.modules.classification import PolicySnapshot
from app.platform.database.store import UnitOfWork

PREVIEWS = {"previewDocumentClassification", "previewReportClassification"}


def classification_change_mode(
    u: UnitOfWork, actor: str, kind: str, resource_id: str
) -> Literal["owner_confirmation", "independent_review", "unavailable"]:
    from app.modules.auth import companies
    from app.modules.classification.resources import resource_row

    if is_personal_only_resource(u, actor, kind, resource_id):
        return "owner_confirmation"
    resource = resource_row(u, kind, resource_id)
    if company_id := resource.get("owner_company_id"):
        candidates = companies.active_admins(u, company_id) - {actor}
        return "independent_review" if candidates else "unavailable"
    reviewer = _fixed_personal_reviewer(u, actor, kind, resource_id, u.timestamp)
    return "independent_review" if reviewer else "unavailable"


def _fixed_personal_reviewer(
    u: UnitOfWork,
    requester: str,
    kind: str,
    resource_id: str,
    assigned_before: datetime,
) -> str | None:
    """문서 사용 참조를 보고서 검토 배정으로 승격하지 않는다."""
    from app.modules import report, review
    from app.modules.auth import active_user_by_id
    from app.modules.classification import effective_policy
    from app.modules.review import current_reviewer_ids

    if kind != "report":
        return None
    resource = report.report_by_id(u, resource_id)
    if resource.get("owner_id") != requester or not resource.get("latest_revision_id"):
        return None
    revision = report.revision_by_id(u, resource["latest_revision_id"])
    candidates = current_reviewer_ids(u, (resource["workflow_id"],)) - {requester}
    if len(candidates) != 1:
        return None
    reviewer = candidates.pop()
    if not active_user_by_id(u, reviewer) or reviewer in (
        revision.get("contributor_ids") or []
    ):
        return None
    assignment = next(
        (
            assignment
            for assignment in review.assignments_for_reviewer(u, reviewer)
            if assignment["workflow_id"] == resource["workflow_id"]
        ),
        None,
    )
    if (
        not assignment
        or assignment["assigned_by"] != requester
        or assignment["assigned_at"] > assigned_before
    ):
        return None
    policy = effective_policy(u, kind, resource_id)
    return reviewer if can_read_classification_resource(u, reviewer, policy) else None


def _authorize_independent_request(u: UnitOfWork, actor: str, request: dict) -> None:
    from app.modules.classification.resources import require_manager, resource_row

    resource = resource_row(u, request["resource_type"], request["resource_id"])
    if resource.get("owner_company_id"):
        require_manager(u, actor, resource)
        return
    reviewer = _fixed_personal_reviewer(
        u,
        request["requested_by"],
        request["resource_type"],
        request["resource_id"],
        request["created_at"],
    )
    require(reviewer == actor, "CLASSIFICATION_DENIED", 403)


def _can_decide_request(u: UnitOfWork, actor: str, request: dict) -> bool:
    if actor == request["requested_by"]:
        return False
    try:
        _authorize_independent_request(u, actor, request)
    except AppError as error:
        if error.status in {403, 404}:
            return False
        raise
    return True


def is_personal_only_resource(
    u: UnitOfWork, actor: str, kind: str, resource_id: str
) -> bool:
    """소유·원본·파생물·실행·현재 공유를 서버 이력으로 함께 판정한다."""
    from app.modules import document, report, workflow
    from app.modules.auth import active_user_by_id
    from app.modules.classification import input_resources, resource_file_ids
    from app.modules.classification.resources import (
        has_other_user_grants,
        resource_row,
    )
    from app.modules.review import current_reviewer_ids

    if not active_user_by_id(u, actor):
        return False
    pending = [(kind, resource_id)]
    visited: set[tuple[str, str]] = set()
    targets: set[tuple[str, str]] = set()
    run_ids: set[str] = set()
    workflow_ids: set[str] = set()
    try:
        while pending:
            resource_kind, identity = pending.pop()
            if (resource_kind, identity) in visited:
                continue
            visited.add((resource_kind, identity))
            row = resource_row(u, resource_kind, identity)
            if row.get("owner_id") != actor or row.get("owner_company_id"):
                return False
            context = row.get("work_context")
            if context is not None and not _personal_context(context):
                return False
            targets.add((resource_kind, identity))
            targets.update(
                ("file_ref", file_id)
                for file_id in resource_file_ids(u, resource_kind, identity)
            )
            linked_runs = _resource_personal_run_ids(u, resource_kind, identity)
            if linked_runs is None or not linked_runs:
                return False
            run_ids.update(linked_runs)
            for source in input_resources(u, resource_kind, identity):
                pending.append((source.resource_type, source.resource_id))
            for run_id in linked_runs:
                run = workflow.run_by_id(u, run_id)
                if not _personal_context(run.get("work_context")):
                    return False
                targets.add(("workflow_run", run_id))
                workflow_id = run["workflow_id"]
                work = workflow.workflow_by_id(u, workflow_id)
                if work.get("owner_id") != actor or work.get("owner_company_id"):
                    return False
                if work.get("work_context") is not None and not _personal_context(
                    work["work_context"]
                ):
                    return False
                workflow_ids.add(workflow_id)
                targets.add(("workflow", workflow_id))
                for item in document.inputs_for_run(u, run_id):
                    pending.extend(_input_item_resources(u, item))
                snapshot = run.get("generation_input_snapshot")
                if snapshot is not None:
                    for item in snapshot["inputs"]:
                        pending.append(_frozen_input_resource(u, item))
                derived = report.report_for_workflow(u, workflow_id)
                if derived:
                    pending.append(("report", derived["id"]))
                    targets.update(
                        ("report_revision", revision["id"])
                        for revision in report.revisions_for_report(u, derived["id"])
                    )
        if not workflow.all_personal_runs(u, tuple(run_ids), actor):
            return False
        if any(
            reviewer != actor and active_user_by_id(u, reviewer)
            for reviewer in current_reviewer_ids(u, tuple(workflow_ids))
        ):
            return False
        return not has_other_user_grants(u, actor, tuple(targets))
    except ValueError, TypeError, KeyError:
        return False
    except AppError as error:
        if error.status in {403, 404}:
            return False
        raise


def _personal_context(context: object) -> bool:
    return (
        isinstance(context, dict)
        and context.get("kind") == "personal"
        and context.get("org_id") is None
        and context.get("company_id") is None
    )


def _input_item_resources(u: UnitOfWork, item: dict) -> list[tuple[str, str]]:
    from app.modules import document

    resources = []
    if version_id := item.get("document_version_id"):
        resources.append(
            ("document", document.version_by_id(u, version_id)["document_id"])
        )
    if transcript_id := item.get("transcript_id"):
        resources.append(("transcript", transcript_id))
    elif recording_id := item.get("recording_id"):
        resources.append(("recording", recording_id))
    return resources


def _frozen_input_resource(u: UnitOfWork, item: dict) -> tuple[str, str]:
    from app.modules import document

    if item["kind"] == "document":
        return "document", document.version_by_id(u, item["version_id"])["document_id"]
    if item["kind"] == "transcript":
        return "transcript", item["version_id"]
    raise ValueError("확인할 수 없는 고정 입력 종류입니다.")


def _resource_personal_run_ids(
    u: UnitOfWork, kind: str, identity: str
) -> set[str] | None:
    """각 업무 모듈이 소유한 원본 참조를 공개 조회로 조합한다."""
    from app.modules import document, report, transcription, workflow

    if kind == "report":
        resource = report.report_by_id(u, identity)
        revisions = report.revisions_for_report(u, identity)
        if not revisions or any(not revision.get("run_id") for revision in revisions):
            return None
        return {revision["run_id"] for revision in revisions} | {
            run["id"] for run in workflow.runs_for_workflow(u, resource["workflow_id"])
        }
    if kind == "document":
        versions = document.resource_version_ids(u, identity)
        run_ids = set(document.resource_run_ids(u, kind, identity))
        input_kind = "document"
    elif kind in {"recording", "transcript"}:
        versions = transcription.resource_version_ids(u, kind, identity)
        run_ids = set(transcription.resource_run_ids(u, kind, identity))
        run_ids.update(document.resource_run_ids(u, kind, identity))
        input_kind = "transcript"
    else:
        return None
    if not versions:
        return None
    frozen_runs = workflow.resource_run_ids(u, input_kind, versions)
    if frozen_runs is None:
        return None
    run_ids.update(frozen_runs)
    run_ids.update(report.resource_run_ids(u, input_kind, versions))
    return run_ids


def can_read_classification_resource(
    u: UnitOfWork, actor: str, policy: PolicySnapshot
) -> bool:
    """등급 판정과 별개인 기존 자원 ACL을 업무 모듈의 공개 계약으로 확인한다."""
    from app.modules import report, review
    from app.modules.classification import authorize_policy_access, resource_file_ids
    from app.platform.storage.files import file_access

    try:
        if policy.resource_type == "report":
            resource = report.report_by_id(u, policy.resource_id)
            assigned = any(
                assignment["workflow_id"] == resource["workflow_id"]
                for assignment in review.assignments_for_reviewer(u, actor)
            )
            report.report_access(
                u, policy.resource_id, actor, reviewer_assigned=assigned
            )
            authorize_policy_access(u, actor, policy, "read")
            return True
        for file_id in resource_file_ids(u, policy.resource_type, policy.resource_id):
            try:
                file_access(u, actor, file_id)
                authorize_policy_access(u, actor, policy, "read")
                return True
            except AppError as error:
                if error.status not in {403, 404}:
                    raise
        return False
    except AppError as error:
        if error.status in {403, 404}:
            return False
        raise


def _preview_policy(
    u: UnitOfWork, actor: str, kind: str, resource_id: str, body: dict
) -> dict:
    from app.modules.classification import access_loss_user_count, preview_policy_change

    def count_losses(before: PolicySnapshot, after: PolicySnapshot) -> int:
        return access_loss_user_count(
            u,
            before,
            after,
            can_read_resource=lambda reader, policy: can_read_classification_resource(
                u, reader, policy
            ),
        )

    return preview_policy_change(
        u,
        actor,
        kind,
        resource_id,
        body,
        access_loss_counter=count_losses,
        change_mode=classification_change_mode(u, actor, kind, resource_id),
    )


def authorize_ai_resource(
    u: UnitOfWork, actor: str, kind: str, resource_id: str, *, external: bool
) -> PolicySnapshot:
    from app.modules.classification import authorize_resource_access

    try:
        return authorize_resource_access(
            u, actor, kind, resource_id, "external_process" if external else "read"
        )
    except AppError as error:
        if not external or error.info["code"] != "CLASSIFICATION_DENIED":
            raise
        raise AppError(
            "AI_POLICY_BLOCKED",
            403,
            "현재 자료의 기밀·외부 전송 정책으로 AI 호출을 진행할 수 없습니다.",
            auto_retry=False,
        ) from None


def authorize_ai_job(u: UnitOfWork, job: dict, *, external: bool) -> list[dict]:
    """실제 입력의 현재 정책을 AI 호출과 결과 확정 시 다시 확인한다."""
    from app.modules import document, report, transcription, workflow

    actor = job.get("actor_user_id") or job["owner_id"]
    if job["kind"] == "check_report":
        revision = report.revision_by_id(u, job["target_id"])
        policy = authorize_ai_resource(
            u, actor, "report", revision["report_id"], external=external
        )
        return [asdict(policy)]
    run = workflow.run_by_id(u, job["run_id"])
    policies = []
    for item in run["generation_input_snapshot"]["inputs"]:
        if item["kind"] == "document":
            version = document.version_by_id(u, item["version_id"])
            kind, resource_id = "document", version["document_id"]
        else:
            transcript = transcription.transcript_by_id(u, item["version_id"])
            kind, resource_id = "transcript", transcript["id"]
        policy = authorize_ai_resource(u, actor, kind, resource_id, external=external)
        policies.append(asdict(policy))
    return policies


def preview_document(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return _preview_policy(u, actor, "document", path["document_id"], body)


def preview_report(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return _preview_policy(u, actor, "report", path["report_id"], body)


def request_document(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    from app.modules.classification import request_policy_change

    resource_id = path["document_id"]
    return request_policy_change(
        u,
        actor,
        "document",
        resource_id,
        body,
        change_mode_checker=lambda: classification_change_mode(
            u, actor, "document", resource_id
        ),
    )


def request_report(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    from app.modules.classification import request_policy_change

    resource_id = path["report_id"]
    return request_policy_change(
        u,
        actor,
        "report",
        resource_id,
        body,
        change_mode_checker=lambda: classification_change_mode(
            u, actor, "report", resource_id
        ),
    )


def update_source_default(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    from app.modules.classification import set_source_default

    validate({"enum": ["personal", "company", "organization"]}, path["scope_type"])
    return set_source_default(
        u, actor, path["source_id"], path["scope_type"], path["scope_id"], body
    )


def get_company_pc_source_default(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    from app.modules.classification import read_company_pc_source_default

    return read_company_pc_source_default(
        u, actor, path["company_id"], path["designation_id"]
    )


def update_company_pc_source_default(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    from app.modules.classification import set_company_pc_source_default

    return set_company_pc_source_default(
        u, actor, path["company_id"], path["designation_id"], body
    )


def list_requests(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    from app.modules.classification import list_policy_requests

    result = list_policy_requests(
        u,
        actor,
        query,
        can_decide_request=lambda request: _can_decide_request(u, actor, request),
    )
    for item in result["items"]:
        _add_request_context(u, actor, item)
    return result


def _add_request_context(u: UnitOfWork, actor: str, item: dict) -> None:
    """목록 인가를 통과한 항목 중 현재 열람할 수 있는 대상만 상세 정보를 제공한다."""
    from app.modules.auth import active_user_by_id
    from app.modules.classification import effective_policy
    from app.modules.classification.resources import resource_row

    kind, identity = item["resource_type"], item["resource_id"]
    policy = effective_policy(u, kind, identity)
    if kind == "document":
        # 문서 자체의 열람 권한을 검사한다. 첨부 파일이 없는 문서도 있다.
        from app.modules.classification import authorize_policy_access

        try:
            authorize_policy_access(u, actor, policy, "read")
        except AppError as error:
            if error.status not in {403, 404}:
                raise
            return
    elif not can_read_classification_resource(u, actor, policy):
        return
    resource = resource_row(u, kind, identity)
    if kind == "report":
        resource = (
            u.one(
                "report_revisions",
                id=resource.get("latest_revision_id"),
                report_id=identity,
            )
            or {}
        )
    request = u.get("classification_requests", item["id"])
    requester = active_user_by_id(u, request["requested_by"]) or {}
    item.update(
        resource_title=resource.get("title") or None,
        requester_name=requester.get("nickname")
        or requester.get("display_name")
        or None,
        request_reason=request["reason"],
    )


def decide_request(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    from app.modules.classification import decide_policy_request

    return decide_policy_request(
        u,
        actor,
        path["request_id"],
        body,
        decision_authorizer=lambda request: _authorize_independent_request(
            u, actor, request
        ),
    )


def replay(
    u: UnitOfWork, actor: str, operation: str, result_ref: str | None, path: dict
) -> dict:
    """중복 요청도 현재 관리 범위와 자원 권한을 다시 확인한다."""
    if operation == "updateSourceClassificationDefault":
        from app.modules.classification import read_source_default

        return read_source_default(
            u, actor, path["source_id"], path["scope_type"], path["scope_id"]
        )
    if operation == "updateCompanyPcInputSourceClassificationDefault":
        from app.modules.classification import read_company_pc_source_default

        return read_company_pc_source_default(
            u, actor, path["company_id"], path["designation_id"]
        )
    from app.modules.classification import replay_request

    return replay_request(
        u,
        actor,
        result_ref or path["request_id"],
        can_decide_request=(
            (lambda request: _can_decide_request(u, actor, request))
            if operation == "decideClassificationRequest"
            else None
        ),
    )


OPERATIONS = {
    "updateSourceClassificationDefault": update_source_default,
    "getCompanyPcInputSourceClassificationDefault": get_company_pc_source_default,
    "updateCompanyPcInputSourceClassificationDefault": update_company_pc_source_default,
    "previewDocumentClassification": preview_document,
    "requestDocumentClassification": request_document,
    "previewReportClassification": preview_report,
    "requestReportClassification": request_report,
    "listClassificationRequests": list_requests,
    "decideClassificationRequest": decide_request,
}
