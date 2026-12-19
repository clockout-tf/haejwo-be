"""정책 관리 범위와 자원 경계를 확인한다. 본문 접근 권한을 부여하지 않는다."""

from collections.abc import Sequence
from uuid import UUID

from app.core.exceptions import require
from app.modules.auth import active_user_by_id, companies
from app.platform.database.store import UnitOfWork

TABLES = {
    "document": "documents",
    "recording": "recordings",
    "transcript": "transcripts",
    "report": "reports",
}


def resource_row(u: UnitOfWork, kind: str, resource_id: str, *, lock=False) -> dict:
    require(kind in TABLES, "VALIDATION_ERROR", 422)
    row = u.get(TABLES[kind], resource_id, lock=lock)
    if kind == "transcript":
        return u.get("recordings", row["recording_id"], lock=lock)
    return row


def require_manager(u: UnitOfWork, actor: str, row: dict) -> None:
    require(active_user_by_id(u, actor) is not None, "ACCESS_DENIED", 403)
    if row.get("owner_company_id"):
        companies.authorize(u, row["owner_company_id"], actor, admin=True)
    else:
        require(row.get("owner_id") == actor, "RESOURCE_NOT_FOUND", 404)


def require_boundary(u: UnitOfWork, actor: str, row: dict) -> None:
    """호출자의 기존 ACL 확인에 더하여 현재 소유 경계를 검사한다."""
    require(active_user_by_id(u, actor) is not None, "CLASSIFICATION_DENIED", 403)
    if row.get("owner_company_id"):
        companies.authorize(u, row["owner_company_id"], actor)
        return
    if row.get("owner_id") == actor:
        if _has_team_context(u, row):
            require_independent_team_access(u, actor, row)
        return
    require_independent_team_access(u, actor, row)


def _has_team_context(u: UnitOfWork, row: dict) -> bool:
    from app.modules import workflow

    if "workflow_id" in row:
        context = workflow.workflow_by_id(u, row["workflow_id"]).get("work_context")
    elif "run_id" in row:
        context = workflow.run_by_id(u, row["run_id"]).get("work_context")
    elif "source_id" in row:
        context = row.get("work_context")
    else:
        require(False, "CLASSIFICATION_DENIED", 403)

    if context is None:
        return False
    require(isinstance(context, dict), "CLASSIFICATION_DENIED", 403)
    if context == {"kind": "personal"}:
        return False
    require(context.get("kind") == "team", "CLASSIFICATION_DENIED", 403)
    return True


def require_independent_team_access(u: UnitOfWork, actor: str, row: dict) -> None:
    """명시적 팀 맥락과 해당 조직의 현재 구성원 여부를 확인한다."""
    owner_id = row.get("owner_id")
    require(isinstance(owner_id, str), "CLASSIFICATION_DENIED", 403)
    if "workflow_id" in row:
        organization_id = _report_team_context(u, row, owner_id)
    elif "run_id" in row:
        organization_id = _recording_team_context(u, row, owner_id)
    elif "source_id" in row:
        organization_id = _document_team_context(u, row)
    else:
        require(False, "CLASSIFICATION_DENIED", 403)

    organization = u.get("organizations", organization_id)
    require(
        organization.get("company_id") is None
        and organization.get("retired_at") is None
        and u.one(
            "org_memberships",
            org_id=organization_id,
            user_id=actor,
            active=True,
        )
        is not None,
        "CLASSIFICATION_DENIED",
        403,
    )


def _team_context_id(context: object) -> str | None:
    if (
        not isinstance(context, dict)
        or set(context) != {"kind", "org_id"}
        or context.get("kind") != "team"
    ):
        return None
    organization_id = context.get("org_id")
    try:
        return str(UUID(organization_id))
    except TypeError, ValueError, AttributeError:
        require(False, "CLASSIFICATION_DENIED", 403)


def _require_team_run_context(
    u: UnitOfWork, run_id: str, expected_owner_id: str | None
) -> str:
    from app.modules import workflow

    run = workflow.run_by_id(u, run_id)
    work = workflow.workflow_by_id(u, run["workflow_id"])
    context = run.get("work_context")
    organization_id = _team_context_id(context)
    require(
        organization_id is not None
        and run.get("owner_company_id") is None
        and work.get("owner_company_id") is None
        and run.get("owner_id") == work.get("owner_id")
        and (expected_owner_id is None or run.get("owner_id") == expected_owner_id)
        and work.get("work_context") == context,
        "CLASSIFICATION_DENIED",
        403,
    )
    return organization_id


def _document_team_context(u: UnitOfWork, row: dict) -> str:
    from app.modules import document, report

    organization_id = _team_context_id(row.get("work_context"))
    require(organization_id is not None, "CLASSIFICATION_DENIED", 403)
    run_ids = document.resource_run_ids(u, "document", row["id"])
    require(run_ids is not None, "CLASSIFICATION_DENIED", 403)
    for run_id in run_ids:
        require(
            _require_team_run_context(u, run_id, None) == organization_id,
            "CLASSIFICATION_DENIED",
            403,
        )
        # 보고서에서 개인 자료를 재사용해도 원래 개인 맥락은 유지한다.
    version_ids = document.resource_version_ids(u, row["id"])
    try:
        report_run_ids = report.resource_run_ids(u, "document", version_ids)
    except TypeError, ValueError, KeyError:
        require(False, "CLASSIFICATION_DENIED", 403)
    for run_id in report_run_ids:
        require(
            _require_team_run_context(u, run_id, None) == organization_id,
            "CLASSIFICATION_DENIED",
            403,
        )
    return organization_id


def _report_team_context(u: UnitOfWork, row: dict, owner_id: str) -> str:
    from app.modules import workflow

    work = workflow.workflow_by_id(u, row["workflow_id"])
    require(
        work.get("owner_id") == owner_id and work.get("owner_company_id") is None,
        "CLASSIFICATION_DENIED",
        403,
    )
    organization_id = _team_context_id(work.get("work_context"))
    require(organization_id is not None, "CLASSIFICATION_DENIED", 403)
    runs = workflow.runs_for_workflow(u, work["id"])
    require(bool(runs), "CLASSIFICATION_DENIED", 403)
    for run in runs:
        require(
            _require_team_run_context(u, run["id"], owner_id) == organization_id,
            "CLASSIFICATION_DENIED",
            403,
        )
    return organization_id


def _recording_team_context(u: UnitOfWork, row: dict, owner_id: str) -> str:
    return _require_team_run_context(u, row["run_id"], owner_id)


def resource_file_ids(u: UnitOfWork, kind: str, resource_id: str) -> set[str]:
    if kind == "document":
        return {
            row["file_ref_id"]
            for row in u.rows("document_versions", document_id=resource_id)
            if row["file_ref_id"]
        }
    if kind == "transcript":
        resource_id = u.get("transcripts", resource_id)["recording_id"]
        kind = "recording"
    if kind == "recording":
        recording = u.get("recordings", resource_id)
        refs = {recording["file_ref_id"]} if recording.get("file_ref_id") else set()
        refs.update(
            row["file_ref_id"]
            for row in u.rows("audio_chunks", recording_id=resource_id)
            if row["file_ref_id"]
        )
        return refs
    revisions = u.rows("report_revisions", report_id=resource_id)
    return {
        output["file_ref_id"]
        for revision in revisions
        for output in u.rows("report_outputs", revision_id=revision["id"])
        if output["file_ref_id"]
    }


def has_other_user_grants(
    u: UnitOfWork, owner_id: str, targets: Sequence[tuple[str, str]]
) -> bool:
    """현재 유효한 타인 공유가 있으면 True이며, 불명확한 입력도 안전하게 막는다."""
    try:
        owner = str(UUID(owner_id))
    except TypeError, ValueError, AttributeError:
        return True

    if isinstance(targets, (str, bytes)) or not isinstance(targets, Sequence):
        return True

    normalized = set()
    for target in targets:
        if not isinstance(target, tuple) or len(target) != 2:
            return True
        kind, identity = target
        if not isinstance(kind, str) or not kind.strip():
            return True
        try:
            normalized.add((kind, str(UUID(identity))))
        except TypeError, ValueError, AttributeError:
            return True

    # resource_grants.resource_kind is unconstrained TEXT in the schema. Current
    # writers use document/report/template and file_ref; linked workflow/run/revision
    # targets are accepted as opaque kinds for callers that expand ownership paths.
    for kind, identity in normalized:
        for grant in u.rows(
            "resource_grants", resource_kind=kind, resource_id=identity
        ):
            if (
                grant["user_id"] != owner
                and grant["revoked_at"] is None
                and grant["valid_until"] > u.timestamp
                and active_user_by_id(u, grant["user_id"])
            ):
                return True
    return False


def has_explicit_read_grant(
    u: UnitOfWork, actor: str, kind: str, resource_id: str
) -> bool:
    row = resource_row(u, kind, resource_id)
    if actor in {row.get("owner_id"), row.get("created_by")}:
        return True
    grant_ids = resource_file_ids(u, kind, resource_id)
    for grant in u.rows("resource_grants", user_id=actor):
        if grant["revoked_at"] is not None or grant["valid_until"] <= u.timestamp:
            continue
        if grant["resource_kind"] == kind and grant["resource_id"] == resource_id:
            return True
        if grant["resource_kind"] == "file_ref" and grant["resource_id"] in grant_ids:
            return True
    return False


def require_source_scope(
    u: UnitOfWork,
    actor: str,
    source_id: str,
    scope_type: str,
    scope_id: str,
    *,
    write: bool = False,
) -> None:
    require(active_user_by_id(u, actor) is not None, "ACCESS_DENIED", 403)
    if scope_type == "company":
        companies.authorize(u, scope_id, actor, admin=True, write=write)
        source = u.get("sources", source_id, lock=write)
        source_owner = companies.membership(u, scope_id, source["user_id"])
        require(
            source_owner is not None
            and source_owner["active"]
            and active_user_by_id(u, source["user_id"]) is not None,
            "RESOURCE_NOT_FOUND",
            404,
        )
        if source["kind"] == "pc" and source["purpose"] == "input":
            require(False, "CLASSIFICATION_DENIED", 403)
    elif scope_type == "personal":
        source = u.get("sources", source_id, lock=write)
        require(
            source["user_id"] == actor and scope_id == actor,
            "RESOURCE_NOT_FOUND",
            404,
        )
    elif scope_type == "organization":
        source = u.get("sources", source_id, lock=write)
        require(source["user_id"] == actor, "RESOURCE_NOT_FOUND", 404)
        organization = u.get("organizations", scope_id, lock=write)
        require(
            organization.get("company_id") is None
            and organization.get("retired_at") is None
            and u.one(
                "org_memberships",
                org_id=scope_id,
                user_id=actor,
                active=True,
                is_admin=True,
            ),
            "ACCESS_DENIED",
            403,
        )
    else:
        require(False, "VALIDATION_ERROR", 422)
