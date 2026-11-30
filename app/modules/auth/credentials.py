"""Serialize a provider principal without holding a business transaction over IO."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from threading import RLock

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from app.core.exceptions import require
from app.platform.database.store import UnitOfWork

# SQLite is the single-process local/test backend. Production uses PG locks.
_LOCAL_LOCKS = tuple(RLock() for _ in range(64))
_OAUTH_REVOCATION_LOCK = int.from_bytes(
    sha256(b"oauth-provider-revocation").digest()[:8], "big", signed=True
)


def principal(provider: str, account_ref: str) -> str:
    return sha256(f"{provider}:{account_ref}".encode()).hexdigest()


@contextmanager
def oauth_revocation_guard(
    engine: Engine, *, exclusive: bool, wait: bool = True
) -> Iterator[Connection | None]:
    """Serialize OAuth callbacks against provider revocation without a subject.

    OAuth uses a shared session lock from before token exchange through its final
    database write. Revocation uses the exclusive form before its principal lock.
    """
    if engine.dialect.name == "sqlite":
        lock = _LOCAL_LOCKS[_OAUTH_REVOCATION_LOCK % len(_LOCAL_LOCKS)]
        if not lock.acquire(blocking=wait):
            yield None
            return
        try:
            with engine.connect() as connection:
                yield connection
        finally:
            lock.release()
        return
    require(engine.dialect.name == "postgresql", "INTEGRATION_UNAVAILABLE", 503)
    with engine.connect() as connection:
        with connection.begin():
            if wait:
                name = "pg_advisory_lock" if exclusive else "pg_advisory_lock_shared"
                connection.execute(
                    sa.select(getattr(sa.func, name)(_OAUTH_REVOCATION_LOCK))
                )
                acquired = True
            else:
                name = (
                    "pg_try_advisory_lock"
                    if exclusive
                    else "pg_try_advisory_lock_shared"
                )
                acquired = bool(
                    connection.execute(
                        sa.select(getattr(sa.func, name)(_OAUTH_REVOCATION_LOCK))
                    ).scalar_one()
                )
        if not acquired:
            yield None
            return
        try:
            yield connection
        finally:
            try:
                if connection.in_transaction():
                    connection.rollback()
                with connection.begin():
                    name = (
                        "pg_advisory_unlock"
                        if exclusive
                        else "pg_advisory_unlock_shared"
                    )
                    released = connection.execute(
                        sa.select(getattr(sa.func, name)(_OAUTH_REVOCATION_LOCK))
                    ).scalar_one()
                    if not released:
                        connection.invalidate()
            except Exception:
                connection.invalidate()
                raise


@contextmanager
def credential_guard(
    engine: Engine, principal_digest: str, *, wait: bool = True
) -> Iterator[Connection | None]:
    """Yield one connection between short transactions, or None if busy.

    The dedicated PG session lock covers refresh, reconnect and revoke. Local
    disconnection deliberately does not acquire it: access is closed immediately.
    """
    with engine.connect() as connection:
        with credential_guard_on(connection, principal_digest, wait=wait) as locked:
            yield locked


@contextmanager
def credential_guard_on(
    connection: Connection, principal_digest: str, *, wait: bool = True
) -> Iterator[Connection | None]:
    """Acquire a principal lock on a caller-owned connection/session."""
    number = int.from_bytes(
        sha256(("credential-io:" + principal_digest).encode()).digest()[:8],
        "big",
        signed=True,
    )
    if connection.dialect.name == "sqlite":
        lock = _LOCAL_LOCKS[number % len(_LOCAL_LOCKS)]
        if not lock.acquire(blocking=wait):
            yield None
            return
        try:
            yield connection
        finally:
            lock.release()
        return
    require(connection.dialect.name == "postgresql", "INTEGRATION_UNAVAILABLE", 503)
    with connection.begin():
        if wait:
            connection.execute(sa.select(sa.func.pg_advisory_lock(number)))
            acquired = True
        else:
            acquired = bool(
                connection.execute(
                    sa.select(sa.func.pg_try_advisory_lock(number))
                ).scalar_one()
            )
    if not acquired:
        yield None
        return
    try:
        yield connection
    finally:
        try:
            if connection.in_transaction():
                connection.rollback()
            with connection.begin():
                released = connection.execute(
                    sa.select(sa.func.pg_advisory_unlock(number))
                ).scalar_one()
                if not released:
                    connection.invalidate()
        except Exception:
            # Never return a possibly locked session to the connection pool.
            connection.invalidate()
            raise


def current_google(
    u: UnitOfWork, integration: dict, *, lock: bool = False
) -> dict | None:
    current = u.one("integrations", id=integration["id"], lock=lock)
    if (
        not current
        or current["status"] != "active"
        or current["provider"] != "google"
        or current["user_id"] != integration["user_id"]
        or current["account_ref"] != integration["account_ref"]
        or not set(integration["granted_scopes"]) <= set(current["granted_scopes"])
        or not u.one("users", id=current["user_id"], status="active")
    ):
        return None
    return current


def same_credential(current: dict | None, snapshot: dict) -> bool:
    return current is not None and all(
        current[key] == snapshot[key]
        for key in (
            "id",
            "user_id",
            "provider",
            "account_ref",
            "status",
            "encrypted_credentials",
            "expires_at",
            "granted_scopes",
            "updated_at",
        )
    )


def finish_refresh(
    u: UnitOfWork,
    integration: dict,
    snapshot: dict,
    *,
    protected: dict | None,
    expires_at: datetime | None,
    scopes: list[str],
    reauth: bool,
) -> bool:
    """Commit only to the captured credential; hand late rotation to revocation."""
    current = current_google(u, integration, lock=True)
    if not same_credential(current, snapshot):
        if protected is not None:
            from app.modules.auth.revocation import handoff_rotation

            handoff_rotation(u, snapshot, protected)
        return False
    changes = {}
    if protected is not None:
        changes.update(
            encrypted_credentials=protected,
            expires_at=expires_at,
            granted_scopes=scopes,
        )
    if reauth:
        changes.update(status="reauth_required", expires_at=None)
    if changes:
        u.change("integrations", {"id": snapshot["id"]}, **changes)
    return True
