import hashlib
import hmac
import secrets
from datetime import timedelta

import sqlalchemy as sa

from app.core.contracts import dto
from app.core.exceptions import AppError, require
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


def begin_withdrawal(u: UnitOfWork, actor: str) -> None:
    u.change("users", {"id": actor}, status="withdrawing")
    u.change("sessions", {"user_id": actor}, revoked_at=u.timestamp)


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


def issue_session(u: UnitOfWork, user_id: str) -> str:
    token = secrets.token_urlsafe(32)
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


def me(u: UnitOfWork, actor: str) -> dict:
    user = u.get("users", actor)
    orgs = [
        m["org_id"]
        for m in u.rows("org_memberships", user_id=actor, active=True, is_admin=True)
    ]
    settings = u.one("user_settings", user_id=actor)
    return dto(
        "User",
        user,
        timezone=settings["timezone"],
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
    table = "organizations" if target_kind == "team" else "users"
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


def service_team_list(u: UnitOfWork) -> list[dict]:
    organizations = u.table("organizations")
    memberships = u.table("org_memberships")
    users = u.table("users")
    active = sa.and_(memberships.c.active.is_(True), users.c.status == "active")
    rows = u.connection.execute(
        sa.select(
            *organizations.c,
            sa.func.count(sa.distinct(sa.case((active, memberships.c.user_id)))).label(
                "active_member_count"
            ),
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
            organizations.outerjoin(
                memberships, memberships.c.org_id == organizations.c.id
            ).outerjoin(users, users.c.id == memberships.c.user_id)
        )
        .group_by(*organizations.c)
        .order_by(organizations.c.id)
    ).mappings()
    return [
        {
            "id": row["id"],
            "name": row["name"],
            "status": "retired" if row["retired_at"] else "active",
            "purge_due_at": row["purge_due_at"],
            "active_member_count": int(row["active_member_count"]),
            "active_admin_count": int(row["active_admin_count"]),
            "revision": row["revision"],
        }
        for row in rows
    ]


def service_lookup_email(u: UnitOfWork, email: str) -> list[dict]:
    users = u.table("users")
    rows = u.connection.execute(
        sa.select(users)
        .where(
            users.c.status == "active", sa.func.lower(users.c.email) == email.lower()
        )
        .limit(2)
    ).mappings()
    return [UnitOfWork._normalize(row) for row in rows]


def service_active_user(u: UnitOfWork, user_id: str) -> dict | None:
    user = u.one("users", id=user_id, live=False)
    return user if user is not None and user["status"] == "active" else None


def service_lookup_membership(u: UnitOfWork, org_id: str, user_id: str) -> dict | None:
    return u.one("org_memberships", org_id=org_id, user_id=user_id, live=False)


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
) -> dict:
    team = service_team(u, org_id, lock=True)
    require(team["retired_at"] is None, "INVALID_STATE", 409)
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
    u.add(
        "team_purge_tasks",
        org_id=team["id"],
        status="pending",
        purge_due_at=due,
        lease_owner=None,
        lease_until=None,
        lease_epoch=0,
        attempt_count=0,
        last_error_code=None,
        expires_at=None,
        completed_at=None,
    )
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
    require(team["retired_at"] is None, "RESOURCE_NOT_FOUND", 404)
    user = u.get("users", user_id, lock=True)
    require(user["status"] == "active", "RESOURCE_NOT_FOUND", 404)
    current = u.one(
        "org_memberships", org_id=org_id, user_id=user_id, live=False, lock=True
    )
    current_state = (
        "absent"
        if current is None
        else "inactive"
        if not current["active"]
        else "admin"
        if current["is_admin"]
        else "member"
    )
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


def integration(u: UnitOfWork, actor: str, scope: str) -> dict:
    for row in u.rows(
        "integrations", user_id=actor, provider="google", status="active"
    ):
        if SCOPES[scope] in row["granted_scopes"] or scope in row["granted_scopes"]:
            return row
    raise AppError("OAUTH_SCOPE_REQUIRED", 403, "필요한 권한을 다시 승인하세요.")


def list_integrations(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    from app.core.contracts import page

    return page(
        [dto("Integration", r) for r in u.rows("integrations", user_id=actor)], query
    )


def get_me(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    return me(u, actor)


OPERATIONS = {"getMe": get_me, "listIntegrations": list_integrations}


def touch_session(u: UnitOfWork, token: str) -> None:
    u.change(
        "sessions", {"token_digest": token_digest(token)}, last_activity_at=u.timestamp
    )
