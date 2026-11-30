"""Durable, limited provider credential revocation after local access is closed."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
from typing import TYPE_CHECKING

from app.core.exceptions import AppError, require
from app.modules.auth.credentials import (
    credential_guard,
    credential_guard_on,
    oauth_revocation_guard,
    principal,
)
from app.platform.database.maintenance import record_minimum_audit
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import lock_object

if TYPE_CHECKING:
    from app.bootstrap import Runtime

PENDING = "pending"
TERMINAL = {"revoked", "unconfirmed", "not_supported"}


def ensure_reconnect_allowed(u: UnitOfWork, provider: str, account_ref: str) -> None:
    key = principal(provider, account_ref)
    lock_object(u, "credential:" + key)
    require(
        not u.one(
            "credential_revocations", principal_digest=key, status=PENDING, live=False
        ),
        "INVALID_STATE",
        409,
        "이전 연동 폐기 처리가 진행 중입니다. 종료 후 다시 연결하세요.",
    )


def enqueue(u: UnitOfWork, integration: dict, deletion_id: str | None = None) -> None:
    credentials = integration["encrypted_credentials"]
    if not credentials:
        return
    key = principal(integration["provider"], integration["account_ref"])
    lock_object(u, "credential:" + key)
    # Each local integration is disconnected once under its row lock.
    row = u.add(
        "credential_revocations",
        deletion_id=deletion_id,
        provider=integration["provider"],
        principal_digest=key,
        encrypted_credentials=credentials,
        status=PENDING,
        attempt_count=0,
        next_attempt_at=u.timestamp,
    )
    # Channel bot installations may share credentials across local users.
    # Revoking a shared provider principal would affect another user's grant.
    if integration["provider"] in {"slack", "discord"}:
        shared = any(
            other["id"] != integration["id"]
            for other in u.rows(
                "integrations",
                provider=integration["provider"],
                account_ref=integration["account_ref"],
                status="active",
            )
        )
        if shared or integration["provider"] == "discord":
            finalize(u, row, "not_supported")


def handoff_rotation(u: UnitOfWork, snapshot: dict, protected: dict) -> None:
    """A refresh started before disconnect; revoke the rotated token instead.

    Called under the principal IO guard, so the captured revocation cannot
    have been sent while the refresh was still running.
    """
    key = principal(snapshot["provider"], snapshot["account_ref"])
    lock_object(u, "credential:" + key)
    matches = [
        row
        for row in u.rows(
            "credential_revocations",
            principal_digest=key,
            status=PENDING,
            live=False,
            lock=True,
        )
        if row["encrypted_credentials"] == snapshot["encrypted_credentials"]
    ]
    if matches:
        for row in matches:
            u.change(
                "credential_revocations",
                {"id": row["id"]},
                encrypted_credentials=protected,
            )
    elif not u.one(
        "integrations",
        provider=snapshot["provider"],
        account_ref=snapshot["account_ref"],
        status="active",
    ):
        # Account purge may have removed the integration; preserve a protected
        # cleanup target rather than letting its late result reactivate access.
        u.add(
            "credential_revocations",
            provider=snapshot["provider"],
            principal_digest=key,
            encrypted_credentials=protected,
            status=PENDING,
            attempt_count=0,
            next_attempt_at=u.timestamp,
        )


def queue_rejected_authorization(
    u: UnitOfWork, account_ref: str, protected: dict
) -> None:
    """Retain a late OAuth grant only when no current active grant owns it.

    Unlike a refresh rotation, a new authorization may produce a separate
    valid token, so keep the already queued credential as well.
    """
    key = principal("google", account_ref)
    lock_object(u, "credential:" + key)
    if u.one(
        "integrations", provider="google", account_ref=account_ref, status="active"
    ):
        return
    pending = u.one(
        "credential_revocations", principal_digest=key, status=PENDING, live=False
    )
    u.add(
        "credential_revocations",
        deletion_id=pending["deletion_id"] if pending else None,
        provider="google",
        principal_digest=key,
        encrypted_credentials=protected,
        status=PENDING,
        attempt_count=0,
        next_attempt_at=u.timestamp,
    )


def status_for(u: UnitOfWork, deletion_id: str) -> str | None:
    states = {
        r["status"]
        for r in u.rows("credential_revocations", deletion_id=deletion_id, live=False)
    }
    if not states:
        return None
    if PENDING in states:
        return PENDING
    if "unconfirmed" in states:
        return "unconfirmed"
    if "not_supported" in states:
        return "not_supported"
    return "revoked"


def finalize(u: UnitOfWork, row: dict, status: str) -> None:
    require(status in TERMINAL)
    record_minimum_audit(u, "credential_revocation", status)
    if row["provider"] == "google" and row["principal_digest"]:
        for integration in u.rows(
            "integrations", provider=row["provider"], status="disconnected", live=False
        ):
            if (
                principal(row["provider"], integration["account_ref"])
                == row["principal_digest"]
            ):
                _mark_disconnected_if_unchanged(u, integration)
    if row["deletion_id"] is None or row["expires_at"] <= u.timestamp:
        u.remove("credential_revocations", id=row["id"])
    else:
        u.change(
            "credential_revocations",
            {"id": row["id"]},
            status=status,
            encrypted_credentials={},
            principal_digest=None,
            next_attempt_at=None,
            lease_until=None,
        )


def _mark_disconnected_if_unchanged(u: UnitOfWork, integration: dict) -> None:
    """Use updated_at as a Google OAuth completion marker without stale writes."""
    u.change(
        "integrations",
        {
            "id": integration["id"],
            "status": "disconnected",
            "updated_at": integration["updated_at"],
            "encrypted_credentials": integration["encrypted_credentials"],
            "granted_scopes": integration["granted_scopes"],
        },
        status="disconnected",
    )


def process_due(runtime: Runtime, deletion_id: str | None = None) -> None:
    """Revocation is idempotent for the captured token, not a new send.

    Claims and attempts are committed before contacting the provider; no
    credential is logged. A pending grant prevents reconnect until terminal.
    """
    filters = {"deletion_id": deletion_id} if deletion_id else {}
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        ids = [r["id"] for r in u.rows("credential_revocations", live=False, **filters)]
    for id in ids:
        with runtime.engine.begin() as conn:
            row = UnitOfWork(conn).one("credential_revocations", id=id, live=False)
        if not row:
            continue
        # Lock order is global provider IO, then principal IO, then DB rows.
        # OAuth must know the subject only after token exchange, so it takes the
        # shared global lock before exchange while this worker takes exclusive.
        global_guard = (
            oauth_revocation_guard(runtime.engine, exclusive=True, wait=False)
            if row["provider"] == "google"
            else nullcontext(True)
        )
        with global_guard as global_connection:
            if row["provider"] == "google" and global_connection is None:
                continue
            if row["principal_digest"]:
                # A refresh in flight can still rotate a pending token. Defer
                # without consuming an attempt until the principal is idle.
                principal_guard = (
                    credential_guard_on(
                        global_connection, row["principal_digest"], wait=False
                    )
                    if row["provider"] == "google"
                    else credential_guard(
                        runtime.engine, row["principal_digest"], wait=False
                    )
                )
                with principal_guard as conn:
                    if conn is not None:
                        _process_one(runtime, conn, id)
            else:
                if row["provider"] == "google":
                    _process_one(runtime, global_connection, id)
                else:
                    with runtime.engine.connect() as conn:
                        _process_one(runtime, conn, id)


def _process_one(runtime, conn, id: str) -> None:
    with conn.begin():
        u = UnitOfWork(conn)
        row = u.one("credential_revocations", id=id, live=False, lock=True)
        if not row:
            return
        if row["status"] in TERMINAL:
            if row["expires_at"] <= u.timestamp:
                u.remove("credential_revocations", id=id)
            return
        if row["lease_until"] and row["lease_until"] > u.timestamp:
            return
        if row["expires_at"] <= u.timestamp or row["attempt_count"] >= 3:
            finalize(u, row, "unconfirmed")
            return
        if row["next_attempt_at"] and row["next_attempt_at"] > u.timestamp:
            return
        attempt = row["attempt_count"] + 1
        u.change(
            "credential_revocations",
            {"id": id},
            attempt_count=attempt,
            lease_until=u.timestamp + timedelta(seconds=60),
        )
    try:
        result = runtime.adapters.revoke_integration(
            row["provider"], row["encrypted_credentials"]
        )
        require(result in {"revoked", "not_supported"}, "INTEGRATION_UNAVAILABLE", 503)
        retry = False
        delay = 0
    except AppError as error:
        result = "unconfirmed"
        retry = error.info["retryable"]
        delay = getattr(error, "retry_after_seconds", 0)
    except Exception:
        result = "unconfirmed"
        retry = True
        delay = 0
    with conn.begin():
        u = UnitOfWork(conn)
        current = u.one(
            "credential_revocations", id=id, status=PENDING, live=False, lock=True
        )
        if not current or current["attempt_count"] != attempt:
            return
        if retry and attempt < 3 and current["expires_at"] > u.timestamp:
            next_at = u.timestamp + timedelta(
                seconds=max(5 if attempt == 1 else 15, delay)
            )
            u.change(
                "credential_revocations",
                {"id": id},
                next_attempt_at=next_at,
                lease_until=None,
            )
        else:
            finalize(u, current, result)
