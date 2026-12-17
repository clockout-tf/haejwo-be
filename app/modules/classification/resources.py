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
    else:
        require(row.get("owner_id") == actor, "CLASSIFICATION_DENIED", 403)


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
    u: UnitOfWork, actor: str, source_id: str, scope_type: str, scope_id: str
) -> None:
    source = u.get("sources", source_id, lock=True)
    require(source["user_id"] == actor, "RESOURCE_NOT_FOUND", 404)
    require(active_user_by_id(u, actor) is not None, "ACCESS_DENIED", 403)
    if scope_type == "personal":
        require(scope_id == actor, "RESOURCE_NOT_FOUND", 404)
    elif scope_type == "company":
        companies.authorize(u, scope_id, actor, admin=True)
    elif scope_type == "organization":
        organization = u.get("organizations", scope_id, lock=True)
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
