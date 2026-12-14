"""Storage of revocable company resource grants."""

from datetime import datetime

from app.core.exceptions import require
from app.platform.database.store import UnitOfWork


def grant_active(u: UnitOfWork, grant: dict) -> bool:
    return grant["revoked_at"] is None and grant["valid_until"] > u.timestamp


def readable(
    u: UnitOfWork, company_id: str, kind: str, identity: str, actor: str
) -> bool:
    return any(
        grant_active(u, grant)
        for grant in u.rows(
            "resource_grants",
            owner_company_id=company_id,
            resource_kind=kind,
            resource_id=identity,
            user_id=actor,
        )
    )


def grant_by_id(u: UnitOfWork, company_id: str, grant_id: str) -> dict | None:
    return u.one("resource_grants", id=grant_id, owner_company_id=company_id)


def grants_for_company(
    u: UnitOfWork, company_id: str, resource_id: str | None = None
) -> list[dict]:
    filters = {"resource_id": resource_id} if resource_id else {}
    return u.rows("resource_grants", owner_company_id=company_id, **filters)


def set_resource_grant(
    u: UnitOfWork, key: dict[str, str], *, active: bool, expires_at: datetime
) -> tuple[dict, bool]:
    current = u.one("resource_grants", **key, lock=True, live=False)
    if current and grant_active(u, current) == active:
        return current, False
    if current is None:
        require(active, "RESOURCE_NOT_FOUND", 404)
        return u.add(
            "resource_grants",
            **key,
            scope={},
            valid_until=expires_at,
            expires_at=expires_at,
        ), True
    u.change(
        "resource_grants",
        {"id": current["id"]},
        revoked_at=None if active else u.timestamp,
        valid_until=expires_at,
        expires_at=expires_at,
    )
    return u.get("resource_grants", current["id"]), True


def revoke_member(u: UnitOfWork, company_id: str, actor: str) -> None:
    u.change(
        "resource_grants",
        {"owner_company_id": company_id, "user_id": actor, "revoked_at": None},
        revoked_at=u.timestamp,
    )
