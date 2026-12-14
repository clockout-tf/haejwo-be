import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Callable
from uuid import UUID

import sqlalchemy as sa

from app.core.contracts import dto
from app.core.exceptions import AppError, require
from app.core.surface import OPERATOR_TOKEN_PREFIX, ApiSurface
from app.platform.database.store import UnitOfWork, utc

SCOPES = {
    "identity": "openid email profile",
    "drive_read": "https://www.googleapis.com/auth/drive.readonly",
    "drive_write": "https://www.googleapis.com/auth/drive.file",
    "gmail_send": "https://www.googleapis.com/auth/gmail.send",
}


def disconnect_integration(
    u: UnitOfWork, integration_id: str, actor: str, deletion_id: str | None = None
) -> None:
    from app.modules.auth.revocation import enqueue

    row = u.owner("integrations", integration_id, actor, "user_id", lock=True)
    enqueue(u, row, deletion_id)
    u.change(
        "integrations",
        {"id": integration_id},
        status="disconnected",
        encrypted_credentials={},
        granted_scopes=[],
    )


def begin_withdrawal(u: UnitOfWork, actor: str) -> list[str]:
    from app.modules.auth import companies

    u.get("users", actor, lock=True)
    departed = companies.withdraw_user(u, actor)
    u.change("users", {"id": actor}, status="withdrawing")
    u.change("sessions", {"user_id": actor}, revoked_at=u.timestamp)
    return departed


def deletion_root(u: UnitOfWork, actor: str, *, lock: bool = False) -> dict | None:
    """탈퇴 범위 조율에 필요한 사용자 소유 기준 행을 반환한다."""
    return u.one("users", id=actor, live=False, lock=lock)


def expire_sessions(u: UnitOfWork) -> None:
    for row in u.rows("sessions", live=False):
        if (
            row["revoked_at"] is not None
            or row["expires_at"] <= u.timestamp
            or row["last_activity_at"] + timedelta(hours=2) <= u.timestamp
        ):
            u.remove("sessions", id=row["id"])


def save_channel_integration(
    u: UnitOfWork, actor: str, provider: str, account: str, protected: dict
) -> str:
    from app.modules.auth.revocation import ensure_reconnect_allowed

    ensure_reconnect_allowed(u, provider, account)
    row = u.one(
        "integrations",
        user_id=actor,
        provider=provider,
        account_ref=account,
        live=False,
    )
    values = {
        "encrypted_credentials": protected,
        "granted_scopes": ["notify"],
        "status": "active",
    }
    if row:
        u.change("integrations", {"id": row["id"]}, **values)
        return row["id"]
    return u.add(
        "integrations", user_id=actor, provider=provider, account_ref=account, **values
    )["id"]


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_session(
    u: UnitOfWork, user_id: str, *, surface: ApiSurface = ApiSurface.MEMBER
) -> str:
    token = secrets.token_urlsafe(32)
    if surface is ApiSurface.OPERATOR:
        token = OPERATOR_TOKEN_PREFIX + token
    u.add(
        "sessions",
        user_id=user_id,
        token_digest=token_digest(token),
        expires_at=u.timestamp + timedelta(hours=24),
        last_activity_at=u.timestamp,
    )
    return token


def revoke_session(u: UnitOfWork, token: str | None) -> None:
    if token:
        session = u.one(
            "sessions", token_digest=token_digest(token), live=False, lock=True
        )
        if session and session["revoked_at"] is None:
            u.change("sessions", {"id": session["id"]}, revoked_at=u.timestamp)


def csrf(secret: str, token: str) -> str:
    return hmac.new(secret.encode(), token.encode(), hashlib.sha256).hexdigest()


def authenticate(u: UnitOfWork, token: str | None) -> dict:
    require(bool(token), "AUTH_REQUIRED", 401, "로그인이 필요합니다.")
    session = u.one("sessions", token_digest=token_digest(token), live=False)
    require(
        session is not None
        and session["revoked_at"] is None
        and utc(session["expires_at"]) > u.timestamp
        and utc(session["last_activity_at"]) + timedelta(hours=2) > u.timestamp,
        "SESSION_EXPIRED",
        401,
        "세션이 만료되었습니다.",
    )
    user = u.one("users", id=session["user_id"])
    require(user is not None and user["status"] == "active", "SESSION_EXPIRED", 401)
    return user


def me(u: UnitOfWork, actor: str, timezone: str) -> dict:
    user = u.get("users", actor)
    orgs = [
        m["org_id"]
        for m in u.rows("org_memberships", user_id=actor, active=True, is_admin=True)
    ]
    return dto(
        "User",
        user,
        timezone=timezone,
        is_org_admin=bool(orgs),
        admin_org_ids=orgs,
        is_service_admin=is_service_admin(u, actor),
    )


def is_service_admin(u: UnitOfWork, actor: str) -> bool:
    grant = service_operator_grant(u, actor)
    return grant is not None and grant["revoked_at"] is None


def service_operator_grant(
    u: UnitOfWork, actor: str, *, lock: bool = False
) -> dict | None:
    """서비스 운영 권한 행을 조회한다. 변경 전 재검사에는 행 잠금을 건다."""
    return u.one("service_operator_grants", user_id=actor, lock=lock, live=False)


def service_audit_target(
    u: UnitOfWork, target_kind: str | None, target_id: str | None
) -> tuple[str | None, str | None]:
    """삭제와 감사가 경합해도 삭제된 대상의 식별자를 다시 남기지 않는다."""
    if target_kind is None or target_id is None:
        return None, None
    table = {"team": "organizations", "company": "companies"}.get(target_kind, "users")
    if u.one(table, id=target_id, lock=True, live=False) is None:
        return None, None
    return target_kind, target_id


def require_service_admin(u: UnitOfWork, actor: str, *, lock: bool = False) -> None:
    grant = service_operator_grant(u, actor, lock=lock)
    require(grant is not None and grant["revoked_at"] is None, "ACCESS_DENIED", 403)


def service_team(u: UnitOfWork, org_id: str, *, lock: bool = False) -> dict:
    return u.get("organizations", org_id, lock=lock)


def service_team_if_exists(u: UnitOfWork, org_id: str) -> dict | None:
    return u.one("organizations", id=org_id, live=False)


def last_admin_teams(u: UnitOfWork, actor: str, *, lock: bool = False) -> list[dict]:
    """탈퇴 시 사용자가 유일한 활성 팀 관리자인 팀을 반환한다."""
    teams = []
    memberships = u.rows("org_memberships", user_id=actor, active=True, is_admin=True)
    for member in sorted(memberships, key=lambda item: item["org_id"]):
        org = u.get("organizations", member["org_id"], lock=lock)
        if org["retired_at"] is not None or org["company_id"] is not None:
            continue
        admins = [
            other
            for other in u.rows(
                "org_memberships", org_id=org["id"], active=True, is_admin=True
            )
            if u.one("users", id=other["user_id"], status="active")
        ]
        if len(admins) == 1 and admins[0]["user_id"] == actor:
            teams.append(
                {"org_id": org["id"], "name": org["name"], "revision": org["revision"]}
            )
    return teams


def lock_account_teams_for_withdrawal(u: UnitOfWork, actor: str) -> list[dict]:
    """탈퇴 확인의 사용자·팀 잠금 순서를 유지하고 활성 소속을 반환한다."""
    u.get("users", actor, lock=True)
    memberships = u.rows("org_memberships", user_id=actor, active=True)
    for org_id in sorted({member["org_id"] for member in memberships}):
        if u.get("organizations", org_id)["company_id"] is None:
            u.get("organizations", org_id, lock=True)
    return memberships


def retire_team_for_withdrawal(
    u: UnitOfWork,
    actor: str,
    org_id: str,
    expected_revision: int,
    purge_due_at: datetime,
) -> list[str]:
    """탈퇴 선택에 따라 팀 접근을 차단하고 팀원 상태를 갱신한다."""
    team = u.get("organizations", org_id, lock=True)
    require(team["retired_at"] is None, "DELETE_IMPACT_CHANGED")
    require(team["revision"] == expected_revision, "DELETE_IMPACT_CHANGED")
    members = u.rows("org_memberships", org_id=org_id, active=True, lock=True)
    admins = [
        member
        for member in members
        if member["is_admin"] and u.one("users", id=member["user_id"], status="active")
    ]
    require(
        len(admins) == 1
        and admins[0]["user_id"] == actor
        and any(member["user_id"] == actor for member in members),
        "DELETE_IMPACT_CHANGED",
    )
    u.change(
        "organizations",
        {"id": org_id},
        retired_at=u.timestamp,
        purge_due_at=purge_due_at,
        revision=team["revision"] + 1,
    )
    for member in members:
        u.change(
            "org_memberships",
            {"id": member["id"]},
            active=False,
            is_admin=False,
        )
    affected = [member["user_id"] for member in members if member["user_id"] != actor]
    u.bump(*affected)
    return affected


def detach_account_membership(u: UnitOfWork, actor: str, org_id: str) -> None:
    """탈퇴하는 사용자를 보존 대상이 아닌 팀에서 분리한다."""
    team = u.get("organizations", org_id, lock=True)
    membership = u.one(
        "org_memberships", org_id=org_id, user_id=actor, active=True, lock=True
    )
    if not membership:
        return
    require(team["retired_at"] is None, "DELETE_IMPACT_CHANGED")
    u.change(
        "org_memberships",
        {"id": membership["id"]},
        active=False,
        is_admin=False,
    )
    u.change("organizations", {"id": org_id}, revision=team["revision"] + 1)


def user_integration_ids(u: UnitOfWork, actor: str) -> list[str]:
    """사용자 연동 ID를 auth 소유 기능으로 조회한다."""
    return [row["id"] for row in u.rows("integrations", user_id=actor, lock=True)]


def owned_integration(u: UnitOfWork, actor: str, integration_id: str) -> dict:
    """사용자가 소유한 연동을 반환한다."""
    return u.owner("integrations", integration_id, actor, "user_id")


def team_backup_summary(u: UnitOfWork, org_id: str) -> dict[str, int]:
    """팀 백업에 넣을 활성 구성원·관리자 수를 반환한다."""
    active_members = [
        member
        for member in u.rows("org_memberships", org_id=org_id, active=True)
        if u.one("users", id=member["user_id"], status="active")
    ]
    return {
        "active_member_count": len(active_members),
        "active_admin_count": sum(member["is_admin"] for member in active_members),
    }


def lock_team_for_purge(u: UnitOfWork, org_id: str) -> bool:
    """삭제 기한이 지난 팀을 잠가 팀 변경과 삭제를 직렬화한다."""
    team = u.one("organizations", id=org_id, live=False, lock=True)
    if not team:
        return False
    require(
        team["retired_at"] is not None
        and team["purge_due_at"] is not None
        and team["purge_due_at"] <= u.timestamp,
        "INVALID_STATE",
        409,
    )
    return True


def purge_team_memberships(u: UnitOfWork, org_id: str) -> None:
    """삭제 대상 팀에 남은 소속을 auth 소유 데이터에서 제거한다."""
    for membership in u.rows("org_memberships", org_id=org_id, live=False, lock=True):
        u.remove("org_memberships", id=membership["id"])


def finish_team_purge(u: UnitOfWork, org_id: str) -> None:
    """연관 모듈 정리가 끝난 삭제 대상 팀을 제거한다."""
    team = u.one("organizations", id=org_id, live=False, lock=True)
    if not team:
        return
    require(
        team["retired_at"] is not None
        and team["purge_due_at"] is not None
        and team["purge_due_at"] <= u.timestamp,
        "INVALID_STATE",
        409,
    )
    require(not u.rows("org_memberships", org_id=org_id, live=False))
    u.remove("organizations", id=org_id)


def service_team_members(u: UnitOfWork, org_id: str) -> list[dict]:
    return u.rows("org_memberships", org_id=org_id, live=False)


def service_team_dto(u: UnitOfWork, team: dict) -> dict:
    memberships = u.table("org_memberships")
    users = u.table("users")
    counts = (
        u.connection.execute(
            sa.select(
                sa.func.count(sa.distinct(memberships.c.user_id)).label("members"),
                sa.func.count(
                    sa.distinct(
                        sa.case(
                            (memberships.c.is_admin.is_(True), memberships.c.user_id)
                        )
                    )
                ).label("admins"),
            )
            .select_from(memberships.join(users, memberships.c.user_id == users.c.id))
            .where(
                memberships.c.org_id == team["id"],
                memberships.c.active.is_(True),
                users.c.status == "active",
            )
        )
        .mappings()
        .one()
    )
    return {
        "id": team["id"],
        "name": team["name"],
        "status": "retired" if team["retired_at"] else "active",
        "purge_due_at": team["purge_due_at"],
        "active_member_count": int(counts["members"]),
        "active_admin_count": int(counts["admins"]),
        "revision": team["revision"],
    }


def service_team_page(u: UnitOfWork, *, cursor: str | None, limit: int) -> dict:
    """활성 팀과 삭제 대기 팀의 요청 페이지와 전체 건수를 반환한다."""
    organizations = u.table("organizations")
    page = sa.select(organizations).order_by(organizations.c.id).limit(limit + 1)
    if cursor:
        try:
            cursor_id = str(UUID(cursor))
        except ValueError:
            raise AppError("VALIDATION_ERROR", 422) from None
        require(
            cursor == cursor_id and service_team_if_exists(u, cursor_id) is not None,
            "VALIDATION_ERROR",
            422,
        )
        page = page.where(organizations.c.id > cursor_id)
    page_teams = page.subquery()
    total_count = u.connection.execute(
        sa.select(sa.func.count()).select_from(organizations)
    ).scalar_one()
    memberships = u.table("org_memberships")
    users = u.table("users")
    active = sa.and_(memberships.c.active.is_(True), users.c.status == "active")
    rows = (
        u.connection.execute(
            sa.select(
                *page_teams.c,
                sa.func.count(
                    sa.distinct(sa.case((active, memberships.c.user_id)))
                ).label("active_member_count"),
                sa.func.count(
                    sa.distinct(
                        sa.case(
                            (
                                sa.and_(active, memberships.c.is_admin.is_(True)),
                                memberships.c.user_id,
                            )
                        )
                    )
                ).label("active_admin_count"),
            )
            .select_from(
                page_teams.outerjoin(
                    memberships, memberships.c.org_id == page_teams.c.id
                ).outerjoin(users, users.c.id == memberships.c.user_id)
            )
            .group_by(*page_teams.c)
            .order_by(page_teams.c.id)
        )
        .mappings()
        .all()
    )
    items = [
        {
            "id": row["id"],
            "name": row["name"],
            "status": "retired" if row["retired_at"] else "active",
            "purge_due_at": row["purge_due_at"],
            "active_member_count": int(row["active_member_count"]),
            "active_admin_count": int(row["active_admin_count"]),
            "revision": row["revision"],
        }
        for row in rows[:limit]
    ]
    return {
        "items": items,
        "next_cursor": items[-1]["id"] if len(rows) > limit else None,
        "total_count": total_count,
    }


def service_lookup_email(
    u: UnitOfWork, email: str, *, company_id: str | None = None
) -> list[dict]:
    users = u.table("users")
    query = sa.select(users).where(
        users.c.status == "active", sa.func.lower(users.c.email) == email.lower()
    )
    if company_id is not None:
        members = u.table("company_memberships")
        query = query.join(members, members.c.user_id == users.c.id).where(
            members.c.company_id == company_id, members.c.active.is_(True)
        )
    rows = u.connection.execute(query.limit(2)).mappings()
    return [UnitOfWork._normalize(row) for row in rows]


def _lock_user_email(u: UnitOfWork, email: str) -> None:
    """가입과 팀원 등록이 같은 이메일을 동시에 확정하지 않도록 한다."""
    if u.connection.dialect.name != "postgresql":
        return
    digest = hashlib.sha256(("user-email:" + email.lower()).encode()).digest()
    key = int.from_bytes(digest[:8], "big", signed=True)
    u.connection.execute(sa.select(sa.func.pg_advisory_xact_lock(key)))


def service_active_user(u: UnitOfWork, user_id: str) -> dict | None:
    user = u.one("users", id=user_id, live=False)
    return user if user is not None and user["status"] == "active" else None


def service_lookup_membership(u: UnitOfWork, org_id: str, user_id: str) -> dict | None:
    return u.one("org_memberships", org_id=org_id, user_id=user_id, live=False)


def _managed_team(
    u: UnitOfWork, actor: str, org_id: str, *, lock: bool = False
) -> dict:
    team = service_team(u, org_id, lock=lock)
    require(team["retired_at"] is None, "RESOURCE_NOT_FOUND", 404)
    admin(u, actor, org_id)
    return team


def authorize_admin_member_lookup(u: UnitOfWork, actor: str, org_id: str) -> dict:
    """가입자 검색 전에 활성 팀 관리자 권한을 확인한다."""
    from app.modules.auth import companies

    team = service_team(u, org_id)
    company_id = team["company_id"]
    if company_id is None:
        return _managed_team(u, actor, org_id)
    companies.authorize(u, company_id, actor, admin=True)
    return companies.team_for_company(u, company_id, org_id)


def _membership_state(membership: dict | None) -> str:
    if membership is None:
        return "absent"
    if not membership["active"]:
        return "inactive"
    return "admin" if membership["is_admin"] else "member"


def team_member_result(u: UnitOfWork, actor: str, org_id: str, user_id: str) -> dict:
    """등록 요청 재전송 시 현재 권한과 대상 상태를 다시 확인한다."""
    team = _managed_team(u, actor, org_id)
    require(service_active_user(u, user_id) is not None, "RESOURCE_NOT_FOUND", 404)
    membership = service_lookup_membership(u, org_id, user_id)
    return {
        "user_id": user_id,
        "membership_state": _membership_state(membership),
        "team_revision": team["revision"],
    }


def admin_lookup_member(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    org_id = path["org_id"]
    team = authorize_admin_member_lookup(u, actor, org_id)
    email = body["email"].strip().casefold()
    company_id = team["company_id"]
    matches = (
        service_lookup_email(u, email, company_id=company_id)
        if company_id is not None
        else service_lookup_email(u, email)
    )
    require(
        len(matches) <= 1,
        "VALIDATION_ERROR",
        422,
        "같은 이메일의 활성 계정이 여러 개입니다. 운영 절차를 확인하세요.",
    )
    user_id = matches[0]["id"] if matches else None
    membership = service_lookup_membership(u, org_id, user_id) if user_id else None
    return {
        "user_id": user_id,
        "membership_state": _membership_state(membership) if user_id else None,
        "team_revision": team["revision"],
    }


def admin_add_team_member(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    org_id, user_id = path["org_id"], path["user_id"]
    u.lock_users(actor, user_id)
    _managed_team(u, actor, org_id, lock=True)
    target = service_active_user(u, user_id)
    require(target is not None, "RESOURCE_NOT_FOUND", 404)
    _lock_user_email(u, target["email"])
    matches = service_lookup_email(u, target["email"])
    require(
        len(matches) == 1 and matches[0]["id"] == user_id,
        "VALIDATION_ERROR",
        422,
        "같은 이메일의 활성 계정이 여러 개입니다. 운영 절차를 확인하세요.",
    )
    team = service_set_membership(
        u,
        actor,
        org_id,
        user_id,
        body["expected_revision"],
        body["expected_state"],
        "member",
    )
    return {
        "user_id": user_id,
        "membership_state": "member",
        "team_revision": team["revision"],
    }


def service_operator_mutation_users(
    u: UnitOfWork, actor: str, operation: str, body: dict, path: dict
) -> list[str]:
    """운영 팀 변경에서 충돌할 사용자 행을 잠금 순서에 따라 반환한다."""
    users = {actor}
    if operation == "createOpsTeam":
        users.add(body["initial_admin_user_id"])
    elif operation == "setOpsMembership":
        users.add(path["user_id"])
    elif operation == "retireOpsTeam":
        team = service_team_if_exists(u, path["org_id"])
        if team is not None:
            users.update(
                row["user_id"]
                for row in service_team_members(u, team["id"])
                if row["active"]
            )
    return sorted(users)


def service_create_team(
    u: UnitOfWork, actor: str, name: str, initial_admin_id: str
) -> dict:
    require(initial_admin_id != actor, "INVALID_STATE", 409)
    u.lock_users(initial_admin_id)
    user = u.one("users", id=initial_admin_id, lock=True)
    require(user is not None and user["status"] == "active", "RESOURCE_NOT_FOUND", 404)
    team = u.add(
        "organizations",
        name=name,
        retired_at=None,
        purge_due_at=None,
        revision=1,
    )
    u.add(
        "org_memberships",
        org_id=team["id"],
        user_id=initial_admin_id,
        is_admin=True,
        active=True,
    )
    u.bump(initial_admin_id)
    return service_team_dto(u, team)


def service_retire_team(
    u: UnitOfWork,
    org_id: str,
    expected_revision: int,
    locked_user_ids: set[str],
    *,
    schedule_purge: Callable[[UnitOfWork, str, datetime], None],
) -> dict:
    team = service_team(u, org_id, lock=True)
    require(
        team.get("company_id") is None and team["retired_at"] is None,
        "INVALID_STATE",
        409,
    )
    require(team["revision"] == expected_revision, "INVALID_STATE", 409)
    due = u.timestamp + timedelta(days=90)
    memberships = u.rows("org_memberships", org_id=team["id"], live=False, lock=True)
    affected = [row["user_id"] for row in memberships if row["active"]]
    require(set(affected) <= locked_user_ids, "INVALID_STATE", 409)
    u.change(
        "organizations",
        {"id": team["id"]},
        retired_at=u.timestamp,
        purge_due_at=due,
        revision=team["revision"] + 1,
    )
    u.change(
        "org_memberships",
        {"org_id": team["id"]},
        active=False,
        is_admin=False,
    )
    schedule_purge(u, team["id"], due)
    u.bump(*affected)
    return service_team_dto(u, service_team(u, team["id"]))


def service_set_membership(
    u: UnitOfWork,
    actor: str,
    org_id: str,
    user_id: str,
    expected_revision: int,
    expected_state: str,
    desired: str,
) -> dict:
    require(user_id != actor, "INVALID_STATE", 409)
    u.lock_users(user_id)
    team = service_team(u, org_id, lock=True)
    require(
        team.get("company_id") is None and team["retired_at"] is None,
        "RESOURCE_NOT_FOUND",
        404,
    )
    user = u.get("users", user_id, lock=True)
    require(user["status"] == "active", "RESOURCE_NOT_FOUND", 404)
    current = u.one(
        "org_memberships", org_id=org_id, user_id=user_id, live=False, lock=True
    )
    current_state = _membership_state(current)
    require(team["revision"] == expected_revision, "INVALID_STATE", 409)
    require(current_state == expected_state, "INVALID_STATE", 409)
    if desired != current_state:
        if current_state == "admin" and desired != "admin":
            admins = u.connection.execute(
                sa.select(u.table("org_memberships").c.user_id)
                .select_from(
                    u.table("org_memberships").join(
                        u.table("users"),
                        u.table("org_memberships").c.user_id == u.table("users").c.id,
                    )
                )
                .where(
                    u.table("org_memberships").c.org_id == org_id,
                    u.table("org_memberships").c.active.is_(True),
                    u.table("org_memberships").c.is_admin.is_(True),
                    u.table("users").c.status == "active",
                    u.table("org_memberships").c.user_id != user_id,
                )
            ).first()
            require(admins is not None, "INVALID_STATE", 409)
        active = desired in {"member", "admin"}
        is_admin = desired == "admin"
        if current:
            u.change(
                "org_memberships",
                {"id": current["id"]},
                active=active,
                is_admin=is_admin,
            )
        else:
            u.add(
                "org_memberships",
                org_id=org_id,
                user_id=user_id,
                active=active,
                is_admin=is_admin,
            )
        u.change("organizations", {"id": org_id}, revision=team["revision"] + 1)
        u.bump(user_id)
        team = service_team(u, org_id)
    return service_team_dto(u, team)


def service_team_usage_groups(u: UnitOfWork, org_id: str) -> tuple[set[str], set[str]]:
    memberships = u.table("org_memberships")
    organizations = u.table("organizations")
    users = u.table("users")
    target_users = (
        sa.select(memberships.c.user_id)
        .select_from(
            memberships.join(
                organizations, memberships.c.org_id == organizations.c.id
            ).join(users, memberships.c.user_id == users.c.id)
        )
        .where(
            memberships.c.org_id == org_id,
            memberships.c.active.is_(True),
            organizations.c.retired_at.is_(None),
            users.c.status == "active",
        )
    )
    rows = u.connection.execute(
        sa.select(memberships.c.user_id, sa.func.count().label("team_count"))
        .select_from(
            memberships.join(
                organizations, memberships.c.org_id == organizations.c.id
            ).join(users, memberships.c.user_id == users.c.id)
        )
        .where(
            memberships.c.user_id.in_(target_users),
            memberships.c.active.is_(True),
            organizations.c.retired_at.is_(None),
            users.c.status == "active",
        )
        .group_by(memberships.c.user_id)
    ).mappings()
    single, multi = set(), set()
    for row in rows:
        (single if row["team_count"] == 1 else multi).add(row["user_id"])
    return single, multi


def admin(u: UnitOfWork, actor: str, org: str, target: str | None = None) -> None:
    require(
        u.one("organizations", id=org, company_id=None, retired_at=None),
        "RESOURCE_NOT_FOUND",
        404,
    )
    require(
        u.one("org_memberships", user_id=actor, org_id=org, active=True, is_admin=True)
        is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )
    if target:
        require(
            u.one("org_memberships", user_id=target, org_id=org, active=True)
            is not None,
            "RESOURCE_NOT_FOUND",
            404,
        )


def team_resource_admin(
    u: UnitOfWork, actor: str, org_id: str, *, write: bool = False
) -> dict:
    """단어집과 알림을 관리할 수 있는 현재 팀을 반환한다."""
    from app.modules.auth import companies

    team = service_team(u, org_id)
    company_id = team["company_id"]
    if company_id is None:
        return _managed_team(u, actor, org_id, lock=write)
    companies.authorize(u, company_id, actor, write=write)
    team = companies.team_for_company(u, company_id, org_id, lock=write)
    require(
        u.one(
            "org_memberships", user_id=actor, org_id=org_id, active=True, is_admin=True
        ),
        "RESOURCE_NOT_FOUND",
        404,
    )
    return team


def integration(u: UnitOfWork, actor: str, scope: str) -> dict:
    for row in u.rows(
        "integrations", user_id=actor, provider="google", status="active"
    ):
        if SCOPES[scope] in row["granted_scopes"] or scope in row["granted_scopes"]:
            return row
    raise AppError("OAUTH_SCOPE_REQUIRED", 403, "필요한 권한을 다시 승인하세요.")


def active_google_integration(
    u: UnitOfWork, actor: str, integration_id: str | None = None
) -> dict | None:
    """사용자의 활성 Google 연동을 반환한다. 범위 검사는 호출 유스케이스가 맡는다."""
    filters = {"user_id": actor, "provider": "google", "status": "active"}
    if integration_id is not None:
        filters["id"] = integration_id
    return u.one("integrations", **filters)


def is_active_user(u: UnitOfWork, user_id: str) -> bool:
    return u.one("users", id=user_id, status="active") is not None


def user_by_id(u: UnitOfWork, user_id: str, *, lock: bool = False) -> dict:
    """사용자 원본 행을 읽는 모듈 공개 계약."""
    return u.get("users", user_id, lock=lock)


def user_if_exists(u: UnitOfWork, user_id: str, *, lock: bool = False) -> dict | None:
    """활성 여부와 무관하게 사용자 행을 선택적으로 조회한다."""
    return u.one("users", id=user_id, lock=lock)


def active_user_by_email(u: UnitOfWork, email: str) -> dict | None:
    """활성 계정을 이메일로 선택적으로 조회한다."""
    return u.one("users", email=email, status="active")


def active_user_by_id(
    u: UnitOfWork, user_id: str, *, lock: bool = False
) -> dict | None:
    return u.one("users", id=user_id, status="active", lock=lock)


def user_by_email(u: UnitOfWork, email: str) -> dict | None:
    return u.one("users", email=email)


def lock_users_for_maintenance(u: UnitOfWork) -> None:
    """보존 정리에서 접근이 차단된 계정까지 ID 순서로 잠근다."""
    u.lock_users(*(row["id"] for row in u.rows("users", live=False)))


def withdrawing_user_ids_for_update(u: UnitOfWork) -> list[str]:
    """탈퇴 진행 중인 계정을 잠그고 식별자를 반환한다."""
    return [user["id"] for user in u.rows("users", status="withdrawing", lock=True)]


def active_users(u: UnitOfWork) -> list[dict]:
    """활성 계정 목록을 반환한다."""
    return u.rows("users", status="active")


def users_by_ids(u: UnitOfWork, user_ids: set[str]) -> list[dict]:
    """이메일 비교에 필요한 지정 사용자 행을 반환한다."""
    return [u.get("users", user_id) for user_id in user_ids]


def active_member_user_ids(u: UnitOfWork, organization_id: str) -> set[str]:
    """조직의 활성 구성원 사용자 ID를 반환한다."""
    return {
        row["user_id"]
        for row in u.rows("org_memberships", org_id=organization_id, active=True)
    }


def active_memberships_for_user(u: UnitOfWork, user_id: str) -> list[dict]:
    return u.rows("org_memberships", user_id=user_id, active=True)


def membership_for_user_org(
    u: UnitOfWork, user_id: str, organization_id: str
) -> dict | None:
    return u.one(
        "org_memberships", user_id=user_id, org_id=organization_id, active=True
    )


def lock_organization(u: UnitOfWork, organization_id: str) -> dict:
    """조직 설정 변경을 위해 조직 행을 잠근다."""
    return u.get("organizations", organization_id, lock=True)


def advance_organization_revision(
    u: UnitOfWork, organization_id: str, expected_revision: int
) -> int:
    """잠긴 조직의 변경 순번을 하나 올린다."""
    organization = u.get("organizations", organization_id, lock=True)
    require(organization["revision"] == expected_revision, "REVISION_CONFLICT", 409)
    revision = expected_revision + 1
    u.change("organizations", {"id": organization_id}, revision=revision)
    return revision


def provider_integrations_by_account(
    u: UnitOfWork, provider: str, account_ref: str
) -> list[dict]:
    """연동 제공자 계정에 연결된 모든 상태의 연동을 반환한다."""
    return u.rows("integrations", provider=provider, account_ref=account_ref)


def integration_by_id(
    u: UnitOfWork, integration_id: str, *, lock: bool = False
) -> dict:
    """연동 원본 행을 조회하고 필요한 경우 잠근다."""
    return u.get("integrations", integration_id, lock=lock)


def active_integration_for_user(
    u: UnitOfWork, user_id: str, integration_id: str
) -> dict | None:
    """사용자가 소유한 활성 연동을 조회한다."""
    return u.one("integrations", id=integration_id, user_id=user_id, status="active")


def list_integrations(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    from app.core.contracts import page

    return page(
        [dto("Integration", r) for r in u.rows("integrations", user_id=actor)], query
    )


OPERATIONS = {
    "listIntegrations": list_integrations,
    "adminLookupMember": admin_lookup_member,
    "adminAddTeamMember": admin_add_team_member,
}


def touch_session(u: UnitOfWork, token: str) -> None:
    u.change(
        "sessions", {"token_digest": token_digest(token)}, last_activity_at=u.timestamp
    )
