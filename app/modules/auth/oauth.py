"""Google OAuth/OIDC 실제 연결. Redis 일회용 state와 KMS 자격증명 보호."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import (
    SplitResult,
    parse_qsl,
    unquote,
    urlencode,
    urlsplit,
    urlunsplit,
)

from fastapi.responses import RedirectResponse

from app.core.exceptions import AppError, require
from app.core.surface import ApiSurface
from app.modules.auth.constants import OAUTH_STATE_TTL_SECONDS
from app.modules.auth.credentials import (
    credential_guard_on,
    oauth_revocation_guard,
    principal,
    same_credential,
)
from app.modules.auth.service import (
    SCOPES,
    _lock_user_email,
    issue_session,
    require_service_admin,
    revoke_session,
)
from app.platform.database.store import UnitOfWork, now

if TYPE_CHECKING:
    from redis import Redis

    from app.bootstrap import Runtime
    from app.core.config import Config


def redis_client(runtime: Runtime) -> Redis:
    from redis import Redis

    return Redis.from_url(runtime.config.redis_url, decode_responses=True)


def _state_key(surface: ApiSurface, state: str) -> str:
    return ("operator-oauth:" if surface is ApiSurface.OPERATOR else "oauth:") + state


def _callback_uri(config: Config) -> str:
    route = (
        "/ops/auth/google/callback"
        if config.api_surface is ApiSurface.OPERATOR
        else "/auth/google/callback"
    )
    return config.origin + "/api/v1" + route


def _validated_google_id_token(
    token: str, keys: dict, client_id: str, nonce: str
) -> dict:
    from joserfc import jwk, jwt

    decoded = jwt.decode(
        token,
        jwk.KeySet.import_key_set(keys),
        algorithms=["RS256"],
    )
    claims = decoded.claims
    jwt.JWTClaimsRegistry(
        iss={
            "essential": True,
            "values": ["https://accounts.google.com", "accounts.google.com"],
        },
        aud={"essential": True, "value": client_id},
        exp={"essential": True},
    ).validate(claims)
    if claims.get("nonce") != nonce:
        raise ValueError("Invalid OIDC nonce")
    return claims


def _split_internal_return_to(
    target: object, error_code: str, status: int
) -> SplitResult:
    if not isinstance(target, str):
        raise AppError(error_code, status)
    if (
        not target.startswith("/")
        or target.startswith("//")
        or "\\" in target
        or any(unicodedata.category(char) == "Cc" for char in target)
        or re.search(r"%(?![0-9a-fA-F]{2})", target)
    ):
        raise AppError(error_code, status)
    decoded_target = unquote(target)
    if any(unicodedata.category(char) == "Cc" for char in decoded_target):
        raise AppError(error_code, status)
    try:
        parsed = urlsplit(target)
    except ValueError:
        raise AppError(error_code, status) from None
    path = unquote(parsed.path)
    if (
        parsed.scheme
        or parsed.netloc
        or not parsed.path.startswith("/")
        or "//" in path
        or "\\" in path
        or any(segment in {".", ".."} for segment in path.split("/"))
    ):
        raise AppError(error_code, status)
    return parsed


def start(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    browser_binding: str,
) -> dict[str, str]:
    c = app.config
    require(c.google_client_id, "INTEGRATION_UNAVAILABLE", 503)
    target = b.get("return_to", "/")
    _split_internal_return_to(target, "VALIDATION_ERROR", 422)
    operator = c.api_surface is ApiSurface.OPERATOR
    if operator:
        require(
            b["requested_scopes"] == ["identity"] and target == "/",
            "VALIDATION_ERROR",
            422,
        )
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    scopes = " ".join(
        dict.fromkeys(
            (
                SCOPES["identity"]
                + " "
                + " ".join(SCOPES[s] for s in b["requested_scopes"])
            ).split()
        )
    )
    app.telemetry.call(
        "redis",
        "oauth_state_store",
        redis_client(app).set,
        _state_key(c.api_surface, state),
        json.dumps(
            {
                "nonce": nonce,
                "verifier": verifier,
                "target": target,
                "browser_digest": hashlib.sha256(browser_binding.encode()).hexdigest(),
                "started_at": u.timestamp.isoformat(),
            }
        ),
        ex=OAUTH_STATE_TTL_SECONDS,
        nx=True,
    )
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    query = urlencode(
        {
            "client_id": c.google_client_id,
            "redirect_uri": _callback_uri(c),
            "response_type": "code",
            "scope": scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "access_type": "online" if operator else "offline",
            "include_granted_scopes": "false" if operator else "true",
            "prompt": "select_account" if operator else "consent",
        }
    )
    return {
        "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?" + query
    }


def _consume_callback_state(
    app: Runtime,
    q: dict,
    browser_binding: str | None,
    *,
    is_user_cancellation: bool = False,
) -> dict:
    key = _state_key(app.config.api_surface, q.get("state", ""))
    raw = app.telemetry.call(
        "redis",
        "oauth_state_lookup",
        redis_client(app).get,
        key,
    )
    if is_user_cancellation:
        valid_result = q.get("error") == "access_denied" and not q.get("code")
    else:
        valid_result = q.get("code") and not q.get("error")
    require(raw and browser_binding and valid_result, "OAUTH_STATE_INVALID", 400)
    state = json.loads(raw)
    expected = state.get("browser_digest", "")
    require(
        isinstance(expected, str)
        and hmac.compare_digest(
            expected, hashlib.sha256(browser_binding.encode()).hexdigest()
        ),
        "OAUTH_STATE_INVALID",
        400,
    )
    consumed = app.telemetry.call(
        "redis",
        "oauth_state_consume",
        redis_client(app).getdel,
        key,
    )
    require(consumed == raw, "OAUTH_STATE_INVALID", 400)
    _authorization_started_at(state)
    _split_internal_return_to(state.get("target"), "OAUTH_STATE_INVALID", 400)
    return state


def _cancelled_response(config: Config, state: dict) -> RedirectResponse:
    target = _split_internal_return_to(state.get("target"), "OAUTH_STATE_INVALID", 400)
    query = [
        (key, value)
        for key, value in parse_qsl(target.query, keep_blank_values=True)
        if key != "oauth"
    ]
    query.append(("oauth", "cancelled"))
    location = urlunsplit(("", "", target.path, urlencode(query), target.fragment))
    _split_internal_return_to(location, "OAUTH_STATE_INVALID", 400)
    return RedirectResponse(
        location,
        303,
        headers={"Cache-Control": "no-store"},
    )


def exchange_callback(
    app: Runtime, q: dict, browser_binding: str | None
) -> tuple[dict, dict, dict]:
    import httpx2

    c = app.config
    state = _consume_callback_state(app, q, browser_binding)
    response = app.telemetry.call(
        "provider",
        "google_oauth_exchange",
        httpx2.post,
        "https://oauth2.googleapis.com/token",
        data={
            "code": q["code"],
            "grant_type": "authorization_code",
            "client_id": c.google_client_id,
            "client_secret": c.google_client_secret,
            "redirect_uri": _callback_uri(c),
            "code_verifier": state["verifier"],
        },
        timeout=15,
    )
    require(response.status_code == 200, "OAUTH_STATE_INVALID", 400)
    tokens = response.json()
    keys = app.telemetry.call(
        "provider",
        "google_oidc_keys",
        httpx2.get,
        "https://www.googleapis.com/oauth2/v3/certs",
        timeout=10,
    ).json()
    try:
        claims = _validated_google_id_token(
            tokens["id_token"], keys, c.google_client_id, state["nonce"]
        )
    except Exception:
        raise AppError("OAUTH_STATE_INVALID", 400) from None
    require(
        claims.get("email_verified") is True and claims.get("sub"),
        "OAUTH_STATE_INVALID",
        400,
    )
    require(
        isinstance(tokens.get("access_token"), str) and tokens["access_token"],
        "OAUTH_STATE_INVALID",
        400,
    )
    return state, claims, tokens


def _snapshot(
    u: UnitOfWork, sub: str, *, lock: bool = False
) -> tuple[dict | None, dict | None]:
    user = u.one("users", google_sub=sub, lock=lock)
    integration = (
        u.one("integrations", user_id=user["id"], provider="google", lock=lock)
        if user
        else None
    )
    return user, integration


def _authorization_started_at(state: dict) -> datetime:
    try:
        value = datetime.fromisoformat(state["started_at"])
    except KeyError, TypeError, ValueError:
        raise AppError("OAUTH_STATE_INVALID", 400) from None
    require(value.tzinfo is not None, "OAUTH_STATE_INVALID", 400)
    return value


def _matches(
    previous: dict | None,
    current: dict | None,
    old_integration: dict | None,
    new_integration: dict | None,
    authorization_started_at: datetime,
) -> bool:
    if previous is None:
        return current is None
    return (
        current is not None
        and current["id"] == previous["id"]
        and current["status"] == "active"
        and (
            old_integration["updated_at"] <= authorization_started_at
            and same_credential(new_integration, old_integration)
            if old_integration
            else new_integration is None
        )
    )


def _callback_locked(
    app: Runtime,
    q: dict,
    old_cookie: str | None,
    initialize_settings: Callable[[UnitOfWork, str], None],
    mark_reauthorized: Callable[[UnitOfWork, str, str], None],
    browser_binding: str | None,
    connection,
) -> RedirectResponse:
    """Exchange and encrypt outside the database transaction, then reauthorize."""
    from app.modules.auth.revocation import queue_rejected_authorization
    from app.platform.storage.files import lock_object

    c = app.config
    state, claims, tokens = exchange_callback(app, q, browser_binding)
    started_at = _authorization_started_at(state)
    sub = claims["sub"]
    key = principal("google", sub)
    adapter = app.adapters.google
    with credential_guard_on(connection, key) as guarded_connection:
        require(guarded_connection is not None, "INTEGRATION_UNAVAILABLE", 503)
        with connection.begin():
            u = UnitOfWork(connection)
            user, old = _snapshot(u, sub)
            pending = u.one(
                "credential_revocations",
                principal_digest=key,
                status="pending",
                live=False,
            )
        values = {
            k: tokens[k] for k in ("access_token", "refresh_token") if tokens.get(k)
        }
        # Reuse a previous refresh token only if the captured grant can still
        # be activated. A disconnected grant must not be read as a live one.
        if (
            old
            and old["status"] != "disconnected"
            and old["encrypted_credentials"]
            and not pending
            and user["status"] == "active"
            and "refresh_token" not in values
        ):
            previous = adapter.credentials(old)
            if previous.get("refresh_token"):
                values["refresh_token"] = previous["refresh_token"]
        protected = adapter.protect_credentials(values)
        seconds = tokens.get("expires_in")
        expiry = (
            now() + timedelta(seconds=seconds)
            if type(seconds) is int and seconds > 0
            else None
        )
        token = None
        state_expired = False
        with connection.begin():
            u = UnitOfWork(connection)
            current_user, current = _snapshot(u, sub, lock=True)
            lock_object(u, "credential:" + key)
            if current_user is None:
                _lock_user_email(u, claims["email"])
            u.timestamp = u.clock()
            # For first login, recheck after the principal lock as well.
            state_expired = u.timestamp >= started_at + timedelta(
                seconds=OAUTH_STATE_TTL_SECONDS
            )
            if state_expired:
                allowed = False
            elif current_user is None and u.one("users", google_sub=sub):
                allowed = False
            else:
                allowed = _matches(user, current_user, old, current, started_at)
            pending = u.one(
                "credential_revocations",
                principal_digest=key,
                status="pending",
                live=False,
            )
            if not allowed or pending:
                queue_rejected_authorization(u, sub, protected)
            else:
                if current_user is None:
                    current_user = u.add(
                        "users",
                        google_sub=sub,
                        email=claims["email"],
                        display_name=claims.get("name", ""),
                        status="active",
                        state_version=1,
                    )
                    initialize_settings(u, current_user["id"])
                credential = {
                    "granted_scopes": tokens.get("scope", "").split(),
                    "encrypted_credentials": protected,
                    "status": "active",
                    "expires_at": expiry,
                }
                if current:
                    u.change("integrations", {"id": current["id"]}, **credential)
                    if SCOPES["drive_read"] in credential["granted_scopes"]:
                        mark_reauthorized(u, current_user["id"], current["id"])
                else:
                    u.add(
                        "integrations",
                        user_id=current_user["id"],
                        provider="google",
                        account_ref=sub,
                        **credential,
                    )
                token = issue_session(u, current_user["id"])
                revoke_session(u, old_cookie)
        if state_expired:
            raise AppError("OAUTH_STATE_INVALID", 400)
        require(
            token,
            "OAUTH_SCOPE_REQUIRED",
            403,
            "연동 상태가 변경되었습니다. 인증을 다시 시작하세요.",
        )
    return _login_response(c, state["target"], token)


def _login_response(config: Config, target: str, token: str) -> RedirectResponse:
    _split_internal_return_to(target, "OAUTH_STATE_INVALID", 400)
    response = RedirectResponse(target, 303)
    response.set_cookie(
        config.session_cookie_name,
        token,
        httponly=True,
        secure=config.cookie_secure,
        samesite="lax",
        path="/",
        max_age=86400,
    )
    return response


def _operator_callback(
    app: Runtime, query: dict, old_cookie: str | None, browser_binding: str | None
) -> RedirectResponse:
    # An operator login only verifies identity. It never creates accounts or changes provider grants.
    state, claims, _ = exchange_callback(app, query, browser_binding)
    with app.engine.begin() as connection:
        u = UnitOfWork(connection)
        require(
            u.timestamp
            < _authorization_started_at(state)
            + timedelta(seconds=OAUTH_STATE_TTL_SECONDS),
            "OAUTH_STATE_INVALID",
            400,
        )
        user = u.one("users", google_sub=claims["sub"], lock=True)
        require(user and user["status"] == "active", "ACCESS_DENIED", 403)
        require_service_admin(u, user["id"], lock=True)
        revoke_session(u, old_cookie)
        token = issue_session(u, user["id"], surface=ApiSurface.OPERATOR)
    return _login_response(app.config, "/", token)


def callback(
    app: Runtime,
    q: dict,
    old_cookie: str | None,
    initialize_settings: Callable[[UnitOfWork, str], None],
    browser_binding: str | None,
    *,
    mark_reauthorized: Callable[[UnitOfWork, str, str], None],
) -> RedirectResponse:
    """Hold the shared provider lock for exchange, validation, and final save."""
    if (
        app.config.api_surface is ApiSurface.MEMBER
        and q.get("error") == "access_denied"
    ):
        state = _consume_callback_state(
            app, q, browser_binding, is_user_cancellation=True
        )
        require(
            now()
            < _authorization_started_at(state)
            + timedelta(seconds=OAUTH_STATE_TTL_SECONDS),
            "OAUTH_STATE_INVALID",
            400,
        )
        return _cancelled_response(app.config, state)
    if app.config.api_surface is ApiSurface.OPERATOR:
        return _operator_callback(app, q, old_cookie, browser_binding)
    with oauth_revocation_guard(app.engine, exclusive=False) as connection:
        require(connection is not None, "INTEGRATION_UNAVAILABLE", 503)
        return _callback_locked(
            app,
            q,
            old_cookie,
            initialize_settings,
            mark_reauthorized,
            browser_binding,
            connection,
        )


OPERATIONS = {
    "startGoogleLogin": start,
    "completeGoogleLogin": callback,
    "startOpsGoogleLogin": start,
    "completeOpsGoogleLogin": callback,
}
