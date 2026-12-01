"""서비스 관리자 전용 조회·팀 관리 유스케이스."""

from datetime import datetime, timedelta, timezone

from app.core.exceptions import AppError, require
from app.modules.auth import service as auth
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.files import service_logical_usage

AUDIT_ACTIONS = {
    "listOpsTeams": "teams_read",
    "listOpsTeamMembers": "members_read",
    "lookupOpsUser": "user_lookup",
    "createOpsTeam": "team_create",
    "retireOpsTeam": "team_retire",
    "setOpsMembership": "membership_set",
    "getOpsUserAiUsage": "usage_read",
    "getOpsUsage": "usage_read",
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


def team_dto(u: UnitOfWork, team: dict) -> dict:
    return auth.service_team_dto(u, team)


def list_teams(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    authorize(u, actor)
    items = auth.service_team_list(u)
    from app.core.contracts import page

    result = page(items, query)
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
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    authorize(u, actor, lock=True)
    updated = auth.service_retire_team(
        u,
        path["org_id"],
        body["expected_revision"],
        set(query.get("_locked_user_ids", [])),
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
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    authorize(u, actor)
    scope, user_id, org_id = query["scope"], query.get("user_id"), query.get("org_id")
    as_of = u.timestamp
    if scope == "service":
        require(user_id is None and org_id is None, "VALIDATION_ERROR", 422)
        result = {
            "scope": "service",
            "as_of": as_of,
            "storage": service_logical_usage(u, as_of=as_of),
            "physical": {"status": "unavailable", "bytes": None, "as_of": None},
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
    "retireOpsTeam": retire_team,
    "setOpsMembership": membership_set,
    "getOpsUserAiUsage": ai_usage,
    "getOpsUsage": storage_usage,
}
