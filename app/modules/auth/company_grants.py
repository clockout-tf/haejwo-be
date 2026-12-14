"""Explicit, revocable company resource permissions."""

from app.core.contracts import dto, page
from app.core.exceptions import require
from app.modules.auth import companies
from app.platform.database.store import UnitOfWork
from app.platform.storage.company_grants import (
    grant_active,
    grant_by_id,
    grants_for_company,
    set_resource_grant,
)

TABLES = {"document": "documents", "report": "reports", "template": "report_templates"}


def _lookup(u: UnitOfWork, company_id: str, kind: str, identity: str) -> dict:
    table = TABLES[kind]
    require("owner_company_id" in u.table(table).c, "RESOURCE_NOT_FOUND", 404)
    resource = u.one(table, id=identity, owner_company_id=company_id)
    require(resource is not None, "RESOURCE_NOT_FOUND", 404)
    return resource


def _grant_dto(u: UnitOfWork, row: dict) -> dict:
    return dto("CompanyGrant", row, active=grant_active(u, row))


def get(u: UnitOfWork, company_id: str, grant_id: str) -> dict:
    row = grant_by_id(u, company_id, grant_id)
    require(row is not None, "RESOURCE_NOT_FOUND", 404)
    _lookup(u, company_id, row["resource_kind"], row["resource_id"])
    return _grant_dto(u, row)


def list_grants(u: UnitOfWork, company_id: str, query: dict) -> dict:
    rows = sorted(
        grants_for_company(u, company_id, query.get("resource_id")),
        key=lambda row: row["id"],
    )
    return page([_grant_dto(u, row) for row in rows], query)


def set_grant(u: UnitOfWork, company: dict, body: dict) -> dict:
    company_id = company["id"]
    companies.check_revision(company, body["expected_company_revision"])
    resource = _lookup(u, company_id, body["resource_kind"], body["resource_id"])
    member = companies.membership(u, company_id, body["user_id"])
    require(member and member["active"], "RESOURCE_NOT_FOUND", 404)
    key = {
        name: body[name] for name in ("resource_kind", "resource_id", "user_id", "role")
    }
    key["owner_company_id"] = company_id
    current, changed = set_resource_grant(
        u, key, active=body["active"], expires_at=resource["expires_at"]
    )
    if changed:
        companies.bump_revision(u, company, permissions_changed=True)
        u.bump(body["user_id"])
    return _grant_dto(u, current)
