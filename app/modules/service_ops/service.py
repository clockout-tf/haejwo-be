"""서비스 관리자 전용 조회·팀 관리 유스케이스."""

from datetime import datetime, timedelta, timezone
from typing import Callable, Literal

from app.core.exceptions import AppError, require
from app.modules import auth, workflow
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.files import service_logical_usage

AUDIT_ACTIONS = {
    "listOpsSupportTickets": "support_read",
    "getOpsSupportTicket": "support_read",
    "createOpsSupportReply": "support_reply",
    "listOpsTeams": "teams_read",
    "listOpsTeamMembers": "members_read",
    "lookupOpsUser": "user_lookup",
    "createOpsTeam": "team_create",
    "retireOpsTeam": "team_retire",
    "setOpsMembership": "membership_set",
    "getOpsUserAiUsage": "usage_read",
    "getOpsUsage": "usage_read",
    "getOpsCompanyUsage": "usage_read",
    "listOpsCompanies": "companies_read",
    "createOpsCompany": "company_create",
    "listOpsCompanyMembers": "company_members_read",
    "setOpsCompanyMembership": "company_membership_set",
    "recoverCompanyAdmin": "company_admin_recover",
    "previewOpsCompanyRetirement": "company_retire_preview",
    "retireOpsCompany": "company_retire",
    "getCompanyPurge": "company_purge_read",
}
MUTATIONS = {"createOpsTeam", "retireOpsTeam", "setOpsMembership"}


def authorize(u: UnitOfWork, actor: str, *, lock: bool = True) -> None:
    """활성 운영 권한을 확인한다."""
    auth.require_service_admin(u, actor, lock=lock)


def audit(
    u: UnitOfWork,
    actor: str,
    operation: str,
    query: dict,
    outcome: str = "succeeded",
    target_kind: str | None = None,
    target_id: str | None = None,
) -> None:
    """민감한 입력을 포함하지 않는 운영 감사 행을 기록한다."""
    target_kind, target_id = auth.service_audit_target(u, target_kind, target_id)
    u.add(
        "service_operator_audit_events",
        actor_id=actor,
        actor_kind="operator",
        action=AUDIT_ACTIONS[operation],
        target_kind=target_kind,
        target_id=target_id,
        request_id=query.get("_request_id") or uid(),
        outcome=outcome,
        created_at=u.timestamp,
        expires_at=u.timestamp + timedelta(days=90),
    )


def anonymize_team_audit(u: UnitOfWork, org_id: str) -> None:
    """팀 삭제 시 운영 감사 기록에서 대상 식별자를 제거한다."""
    for event in u.rows(
        "service_operator_audit_events",
        target_kind="team",
        target_id=org_id,
        live=False,
        lock=True,
    ):
        u.change(
            "service_operator_audit_events",
            {"id": event["id"]},
            target_kind=None,
            target_id=None,
        )


def expire_audit_events(u: UnitOfWork) -> None:
    """감사 기록 소유 모듈에서 만료 행을 삭제한다."""
    for event in u.rows("service_operator_audit_events", live=False, lock=True):
        if event["expires_at"] <= u.timestamp:
            u.remove("service_operator_audit_events", id=event["id"])


def record_team_backup_export(
    u: UnitOfWork, actor: str, org_id: str, request_id: str
) -> None:
    """팀 백업 내보내기를 대상 식별자가 검증된 운영 감사로 기록한다."""
    target_kind, target_id = auth.service_audit_target(u, "team", org_id)
    u.add(
        "service_operator_audit_events",
        actor_id=actor,
        actor_kind="user",
        action="team_backup_export",
        target_kind=target_kind,
        target_id=target_id,
        request_id=request_id,
        outcome="succeeded",
    )


def record_team_backup_failure(
    u: UnitOfWork,
    actor: str | None,
    org_id: str | None,
    request_id: str,
    outcome: Literal["denied", "failed"],
) -> None:
    """팀 백업 요청이 거부되거나 실패한 사실을 기록한다."""
    target_kind, target_id = auth.service_audit_target(
        u, "team" if org_id else None, org_id
    )
    u.add(
        "service_operator_audit_events",
        actor_id=actor,
        actor_kind="user" if actor else "unauthenticated",
        action="team_backup_export",
        target_kind=target_kind,
        target_id=target_id,
        request_id=request_id,
        outcome=outcome,
    )


def record_operation_failure(
    u: UnitOfWork,
    actor: str | None,
    operation: str,
    target_kind: str | None,
    target_id: str | None,
    request_id: str,
    outcome: Literal["denied", "failed"],
) -> None:
    """운영 요청이 거부되거나 실패한 사실을 기록한다."""
    grant = auth.service_operator_grant(u, actor) if actor else None
    actor_kind = (
        "operator"
        if grant is not None and grant["revoked_at"] is None
        else "user"
        if actor
        else "unauthenticated"
    )
    target_kind, target_id = auth.service_audit_target(u, target_kind, target_id)
    u.add(
        "service_operator_audit_events",
        actor_id=actor,
        actor_kind=actor_kind,
        action=AUDIT_ACTIONS[operation],
        target_kind=target_kind,
        target_id=target_id,
        request_id=request_id,
        outcome=outcome,
        created_at=u.timestamp,
        expires_at=u.timestamp + timedelta(days=90),
    )


def anonymize_user_audit(u: UnitOfWork, actor: str) -> None:
    """회원 탈퇴 시 운영 감사 기록의 행위자·대상 식별자를 제거한다."""
    for event in u.rows(
        "service_operator_audit_events", actor_id=actor, live=False, lock=True
    ):
        u.remove("service_operator_audit_events", id=event["id"])
    for target_kind in ("user", "grant"):
        for event in u.rows(
            "service_operator_audit_events",
            target_kind=target_kind,
            target_id=actor,
            live=False,
            lock=True,
        ):
            u.change(
                "service_operator_audit_events",
                {"id": event["id"]},
                target_kind=None,
                target_id=None,
            )


def list_teams(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    authorize(u, actor)
    limit = int(query.get("limit", 20))
    require(1 <= limit <= 100, "VALIDATION_ERROR", 422)
    result = auth.service_team_page(u, cursor=query.get("cursor"), limit=limit)
    audit(u, actor, "listOpsTeams", query)
    return result


def list_team_members(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    authorize(u, actor)
    team = auth.service_team(u, path["org_id"])
    items = []
    for row in auth.service_team_members(u, team["id"]):
        items.append(
            {
                "user_id": row["user_id"],
                "state": "inactive"
                if not row["active"]
                else "admin"
                if row["is_admin"]
                else "member",
            }
        )
    items.sort(key=lambda item: item["user_id"])
    from app.core.contracts import page

    result = page(items, query, key="user_id")
    result = {
        "org_id": team["id"],
        "revision": team["revision"],
        **result,
    }
    audit(
        u, actor, "listOpsTeamMembers", query, target_kind="team", target_id=team["id"]
    )
    return result


def lookup_user(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    authorize(u, actor)
    email = body["email"].strip().casefold()
    matches = auth.service_lookup_email(u, email)
    require(
        len(matches) <= 1,
        "VALIDATION_ERROR",
        422,
        "같은 이메일의 활성 계정이 여러 개입니다. 운영 절차를 확인하세요.",
    )
    user = matches[0] if matches else None
    membership = None
    if body.get("org_id"):
        team = auth.service_team_if_exists(u, body["org_id"])
        require(team is not None, "RESOURCE_NOT_FOUND", 404)
        if user:
            row = auth.service_lookup_membership(u, team["id"], user["id"])
            state = (
                "absent"
                if row is None
                else "inactive"
                if not row["active"]
                else "admin"
                if row["is_admin"]
                else "member"
            )
            membership = {"org_id": team["id"], "state": state}
    result = {"user_id": user["id"] if user else None, "membership": membership}
    audit(
        u,
        actor,
        "lookupOpsUser",
        query,
        target_kind="user" if user else None,
        target_id=user["id"] if user else None,
    )
    return result


def create_team(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    authorize(u, actor, lock=True)
    name = body["name"].strip()
    require(0 < len(name) <= 100, "VALIDATION_ERROR", 422)
    team = auth.service_create_team(u, actor, name, body["initial_admin_user_id"])
    org_id = team["id"]
    audit(u, actor, "createOpsTeam", query, target_kind="team", target_id=org_id)
    return team


def retire_team(
    u: UnitOfWork,
    actor: str,
    body: dict,
    path: dict,
    query: dict,
    app: object,
    *,
    schedule_purge: Callable[[UnitOfWork, str, datetime], None],
) -> dict:
    authorize(u, actor, lock=True)
    updated = auth.service_retire_team(
        u,
        path["org_id"],
        body["expected_revision"],
        set(query.get("_locked_user_ids", [])),
        schedule_purge=schedule_purge,
    )
    audit(
        u, actor, "retireOpsTeam", query, target_kind="team", target_id=path["org_id"]
    )
    return updated


def membership_set(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    authorize(u, actor, lock=True)
    org_id, user_id = path["org_id"], path["user_id"]
    team = auth.service_set_membership(
        u,
        actor,
        org_id,
        user_id,
        body["expected_revision"],
        body["expected_state"],
        body["state"],
    )
    audit(u, actor, "setOpsMembership", query, target_kind="user", target_id=user_id)
    return team


def _parse_period(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise AppError("VALIDATION_ERROR", 422) from None
    require(
        parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0),
        "VALIDATION_ERROR",
        422,
    )
    return parsed.astimezone(timezone.utc)


def ai_usage(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    authorize(u, actor)
    user_id = path["user_id"]
    require(
        auth.service_active_user(u, user_id) is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )
    start, end = (
        _parse_period(query["period_start"]),
        _parse_period(query["period_end"]),
    )
    as_of = u.timestamp
    require(start < end and end - start <= timedelta(days=31), "VALIDATION_ERROR", 422)
    require(
        end <= as_of and start >= as_of - timedelta(days=90), "VALIDATION_ERROR", 422
    )
    usage = workflow.service_ai_usage(u, user_id, start, end, as_of)
    result = {
        "user_id": user_id,
        "period_start": start,
        "period_end": end,
        "as_of": as_of,
        **usage,
    }
    audit(u, actor, "getOpsUserAiUsage", query, target_kind="user", target_id=user_id)
    return result


def storage_usage(
    u: UnitOfWork,
    actor: str,
    body: dict,
    path: dict,
    query: dict,
    *,
    physical_usage: tuple[int, datetime] | None = None,
) -> dict:
    authorize(u, actor)
    scope, user_id, org_id = query["scope"], query.get("user_id"), query.get("org_id")
    as_of = u.timestamp
    if scope == "service":
        require(user_id is None and org_id is None, "VALIDATION_ERROR", 422)
        physical_bytes, measured_at = physical_usage or (None, None)
        result = {
            "scope": "service",
            "as_of": as_of,
            "storage": service_logical_usage(u, as_of=as_of),
            "physical": {
                "status": "available" if physical_bytes is not None else "unavailable",
                "bytes": physical_bytes,
                "as_of": measured_at,
            },
        }
    elif scope == "user":
        require(user_id is not None and org_id is None, "VALIDATION_ERROR", 422)
        require(
            auth.service_active_user(u, user_id) is not None,
            "RESOURCE_NOT_FOUND",
            404,
        )
        result = {
            "scope": "user",
            "as_of": as_of,
            "user_id": user_id,
            "storage": service_logical_usage(u, {user_id}, as_of=as_of),
        }
    elif scope == "team":
        require(org_id is not None and user_id is None, "VALIDATION_ERROR", 422)
        team = auth.service_team_if_exists(u, org_id)
        require(
            team is not None and team["retired_at"] is None, "RESOURCE_NOT_FOUND", 404
        )
        single, multi = auth.service_team_usage_groups(u, org_id)
        result = {
            "scope": "team",
            "as_of": as_of,
            "org_id": org_id,
            "single_team": service_logical_usage(u, single, as_of=as_of),
            "multi_team": service_logical_usage(u, multi, as_of=as_of),
        }
    else:
        raise AppError("VALIDATION_ERROR", 422)
    audit(
        u,
        actor,
        "getOpsUsage",
        query,
        target_kind="team" if org_id else "user" if user_id else None,
        target_id=org_id or user_id,
    )
    return result


def replay_mutation(
    u: UnitOfWork,
    actor: str,
    operation: str,
    result_id: str,
    path: dict,
    query: dict,
) -> dict:
    authorize(u, actor)
    team = auth.service_team(u, result_id)
    if operation == "createOpsTeam":
        target_kind, target_id = "team", team["id"]
    elif operation == "retireOpsTeam":
        require(team["id"] == path["org_id"] and team["retired_at"] is not None)
        target_kind, target_id = "team", team["id"]
    else:
        require(team["id"] == path["org_id"])
        target_kind, target_id = "user", path["user_id"]
    audit(u, actor, operation, query, target_kind=target_kind, target_id=target_id)
    return auth.service_team_dto(u, team)


OPERATIONS = {
    "listOpsTeams": list_teams,
    "listOpsTeamMembers": list_team_members,
    "lookupOpsUser": lookup_user,
    "createOpsTeam": create_team,
    "setOpsMembership": membership_set,
    "getOpsUserAiUsage": ai_usage,
}
