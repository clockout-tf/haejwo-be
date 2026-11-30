import hashlib
import hmac
import secrets
from datetime import timedelta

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
        is_service_admin=False,
    )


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
