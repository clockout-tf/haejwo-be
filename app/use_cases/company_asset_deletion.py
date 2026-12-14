"""Bind individual asset deletion to a recent preview from its current company administrator."""

from datetime import datetime, timedelta

from app.core.contracts import digest
from app.core.exceptions import require
from app.modules.auth import companies
from app.modules.lifecycle import company_purge
from app.platform.database.store import UnitOfWork

PREVIEW = "previewCompanyAssetDelete"
DELETE = "deleteCompanyAsset"


def _plan(u: UnitOfWork, company: dict, resource: dict) -> tuple[str, dict]:
    require(
        not company_purge.pending_asset_purge(u, company["id"], resource),
        "INVALID_STATE",
    )
    selected = company_purge.asset_scope(u, company["id"], resource)
    snapshot = sorted((table, digest(row)) for (table, _), row in selected.items())
    return digest(
        {
            "scope": company["id"],
            "resource": resource,
            "revision": company["revision"],
            "items": snapshot,
        }
    ), selected


def preview(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    company, _ = companies.authorize(u, path["company_id"], actor, admin=True)
    checksum, selected = _plan(u, company, body)
    return {
        "resource": body,
        "expected_company_revision": company["revision"],
        "impact_digest": checksum,
        "affected_items": len(selected),
        "expires_at": u.timestamp + timedelta(minutes=10),
    }


def _check_preview(
    u: UnitOfWork, company: dict, actor: str, body: dict, checksum: str
) -> None:
    companies.check_revision(company, body["expected_company_revision"])
    require(checksum == body["impact_digest"], "REVISION_CONFLICT")
    require(
        any(
            proof.get("impact_digest") == checksum
            and proof.get("company_id") == company["id"]
            and datetime.fromisoformat(proof["expires_at"]) > u.timestamp
            for command in u.rows("command_keys", user_id=actor, scope=PREVIEW)
            if (proof := command["result_context"])
        ),
        "REVISION_CONFLICT",
    )


def delete(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    company, _ = companies.authorize(
        u, path["company_id"], actor, admin=True, write=True
    )
    resource = body["resource"]
    checksum, selected = _plan(u, company, resource)
    _check_preview(u, company, actor, body, checksum)
    company_purge.block_asset(u, company["id"], resource, selected)
    task = company_purge.record_asset_purge(u, company["id"], resource, checksum)
    companies.bump_revision(u, company)
    return {"deletion_id": task["id"], "status": task["status"]}


def replay_preview(u: UnitOfWork, actor: str, company_id: str, proof: dict) -> dict:
    companies.authorize(u, company_id, actor, admin=True)
    require(proof and proof.get("company_id") == company_id, "RESOURCE_NOT_FOUND", 404)
    return {key: value for key, value in proof.items() if key != "company_id"}
