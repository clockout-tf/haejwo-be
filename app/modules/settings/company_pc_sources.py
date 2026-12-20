"""Company designations for owner-managed PC input sources."""

from datetime import timedelta
from typing import TYPE_CHECKING

from app.core.contracts import dto, page
from app.core.exceptions import require
from app.modules.auth import active_user_by_id, companies
from app.modules.settings.service import device_for_user
from app.platform.database.store import UnitOfWork, uid, utc

if TYPE_CHECKING:
    from app.bootstrap import Runtime

DESIGNATIONS = "company_pc_input_source_designations"


def company_pc_input_source_designation(
    u: UnitOfWork,
    company_id: str,
    source_id: str,
    *,
    active_only: bool = False,
    lock: bool = False,
) -> dict | None:
    filters = {"company_id": company_id, "source_id": source_id}
    if active_only:
        filters["status"] = "active"
    return u.one(DESIGNATIONS, **filters, lock=lock)


def require_active_company_pc_input_designation(
    u: UnitOfWork,
    actor: str,
    company_id: str,
    source_id: str,
    *,
    lock: bool = False,
) -> dict:
    companies.authorize(u, company_id, actor, write=lock)
    source = u.get("sources", source_id, lock=lock)
    require(source["user_id"] == actor, "RESOURCE_NOT_FOUND", 404)
    require(
        source["status"] == "active"
        and source["kind"] == "pc"
        and source["purpose"] == "input",
        "RESOURCE_NOT_FOUND",
        404,
    )
    member = companies.membership(u, company_id, actor)
    require(
        member is not None
        and member["active"]
        and active_user_by_id(u, actor) is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )
    device = u.one("devices", id=source["device_id"], user_id=actor, lock=lock)
    require(
        device is not None and device["revoked_at"] is None, "RESOURCE_NOT_FOUND", 404
    )
    designation = company_pc_input_source_designation(
        u, company_id, source_id, active_only=True, lock=lock
    )
    require(designation is not None, "RESOURCE_NOT_FOUND", 404)
    return designation


def company_pc_input_source_designation_context(
    u: UnitOfWork,
    actor: str,
    company_id: str,
    designation_id: str,
    *,
    manager: bool = False,
    require_owner: bool = False,
    allow_revoked: bool = False,
    lock: bool = False,
) -> tuple[dict, dict]:
    _, member = companies.authorize(
        u, company_id, actor, admin=manager, write=lock or manager
    )
    designation = u.one(
        DESIGNATIONS,
        id=designation_id,
        company_id=company_id,
        lock=lock,
    )
    require(designation is not None, "RESOURCE_NOT_FOUND", 404)
    if not allow_revoked:
        require(designation["status"] == "active", "RESOURCE_NOT_FOUND", 404)
    source = u.get("sources", designation["source_id"], lock=lock)
    owner_membership = companies.membership(u, company_id, source["user_id"])
    require(
        owner_membership is not None
        and owner_membership["active"]
        and active_user_by_id(u, source["user_id"]) is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )
    require(
        source["kind"] == "pc" and source["purpose"] == "input",
        "RESOURCE_NOT_FOUND",
        404,
    )
    if require_owner:
        require(source["user_id"] == actor, "RESOURCE_NOT_FOUND", 404)
    elif not member["is_admin"] and source["user_id"] != actor:
        from app.modules.workflow import company_pc_source_access

        require(
            company_pc_source_access(u, actor, company_id, source["id"]),
            "RESOURCE_NOT_FOUND",
            404,
        )
    if not allow_revoked:
        device = u.one(
            "devices",
            id=source["device_id"],
            user_id=source["user_id"],
            lock=lock,
        )
        require(
            source["status"] == "active"
            and device is not None
            and device["revoked_at"] is None,
            "RESOURCE_NOT_FOUND",
            404,
        )
    return designation, source


def _source_available(u: UnitOfWork, source: dict) -> bool:
    if source["status"] != "active":
        return False
    device = device_for_user(u, source["user_id"], source["device_id"])
    return bool(
        device
        and device["revoked_at"] is None
        and utc(device["last_seen_at"]) + timedelta(seconds=90) > u.timestamp
    )


def _designation_response(u: UnitOfWork, designation: dict, source: dict) -> dict:
    from app.modules.classification import company_pc_source_default

    default = company_pc_source_default(u, designation["id"])
    return dto(
        "CompanyPcInputSource",
        {
            "designation_id": designation["id"],
            "display_alias": designation["display_alias"],
            "designation_status": designation["status"],
            "availability": "available"
            if _source_available(u, source)
            else "unavailable",
            "classification_default": default["classification_default"],
            "designation_version": designation["designation_version"],
            "classification_policy_version": default["policy_version"],
        },
    )


def company_pc_input_source_response(
    u: UnitOfWork,
    actor: str,
    company_id: str,
    designation_id: str,
    *,
    manager: bool = False,
    lock: bool = True,
) -> dict:
    designation, source = company_pc_input_source_designation_context(
        u,
        actor,
        company_id,
        designation_id,
        manager=manager,
        lock=lock,
    )
    return _designation_response(u, designation, source)


def replay_company_pc_input_source(
    u: UnitOfWork, actor: str, company_id: str, designation_id: str
) -> dict:
    designation, source = company_pc_input_source_designation_context(
        u,
        actor,
        company_id,
        designation_id,
        require_owner=True,
        allow_revoked=True,
        lock=True,
    )
    return _designation_response(u, designation, source)


def list_company_pc_input_sources(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    _, member = companies.authorize(u, path["company_id"], actor, write=True)
    visible = []
    designations = sorted(
        u.rows(DESIGNATIONS, company_id=path["company_id"], status="active"),
        key=lambda row: (row["display_alias"].casefold(), row["id"]),
    )
    for designation in designations:
        source = u.get("sources", designation["source_id"])
        if query.get("owner_only") == "true" and source["user_id"] != actor:
            continue
        owner_membership = companies.membership(
            u, path["company_id"], source["user_id"]
        )
        if (
            owner_membership is None
            or not owner_membership["active"]
            or active_user_by_id(u, source["user_id"]) is None
        ):
            continue
        if not member["is_admin"] and source["user_id"] != actor:
            from app.modules.workflow import company_pc_source_access

            if not company_pc_source_access(u, actor, path["company_id"], source["id"]):
                continue
        visible.append(_designation_response(u, designation, source))
    return page(visible, query, key="designation_id")


def designate_company_pc_input_source(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    company_id = path["company_id"]
    companies.authorize(u, company_id, actor, write=True)
    source = u.get("sources", body["source_id"], lock=True)
    require(source["user_id"] == actor, "RESOURCE_NOT_FOUND", 404)
    require(
        source["status"] == "active"
        and source["kind"] == "pc"
        and source["purpose"] == "input",
        "SOURCE_ACCESS_FAILED",
        403,
    )
    member = companies.membership(u, company_id, actor)
    require(
        member is not None
        and member["active"]
        and active_user_by_id(u, actor) is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )
    device = u.one("devices", id=source["device_id"], user_id=actor, lock=True)
    require(
        device is not None and device["revoked_at"] is None, "SOURCE_ACCESS_FAILED", 403
    )
    alias = body["display_alias"].strip()
    require(1 <= len(alias) <= 80, "VALIDATION_ERROR", 422)
    row = company_pc_input_source_designation(u, company_id, source["id"], lock=True)
    before = (
        {"status": row["status"], "designation_version": row["designation_version"]}
        if row
        else None
    )
    if row:
        require(row["status"] == "revoked", "CLASSIFICATION_CONFLICT", 409)
        u.change(
            DESIGNATIONS,
            {"id": row["id"]},
            display_alias=alias,
            status="active",
            designation_version=row["designation_version"] + 1,
            updated_at=u.timestamp,
            revoked_at=None,
        )
        row = u.get(DESIGNATIONS, row["id"])
    else:
        row = u.add(
            DESIGNATIONS,
            id=uid(),
            company_id=company_id,
            source_id=source["id"],
            display_alias=alias,
            status="active",
            designation_version=1,
            created_at=u.timestamp,
            updated_at=u.timestamp,
            revoked_at=None,
        )
    from app.modules.classification import record_company_pc_source_designation_event

    record_company_pc_source_designation_event(
        u, actor, source["id"], row, before, "company_pc_source_designated"
    )
    return _designation_response(u, row, source)


def revoke_company_pc_input_source(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    company_id = path["company_id"]
    companies.authorize(u, company_id, actor, write=True)
    designation, source = company_pc_input_source_designation_context(
        u,
        actor,
        company_id,
        path["designation_id"],
        require_owner=True,
        allow_revoked=True,
        lock=True,
    )
    require(
        designation["designation_version"] == body["expected_designation_version"],
        "CLASSIFICATION_CONFLICT",
        409,
    )
    if designation["status"] == "active":
        before = {
            "status": designation["status"],
            "designation_version": designation["designation_version"],
        }
        u.change(
            DESIGNATIONS,
            {"id": designation["id"]},
            status="revoked",
            designation_version=designation["designation_version"] + 1,
            updated_at=u.timestamp,
            revoked_at=u.timestamp,
        )
        designation = u.get(DESIGNATIONS, designation["id"])
        from app.modules.classification import (
            record_company_pc_source_designation_event,
        )

        record_company_pc_source_designation_event(
            u,
            actor,
            source["id"],
            designation,
            before,
            "company_pc_source_revoked",
        )
    return _designation_response(u, designation, source)


def revoke_company_pc_input_source_designations_for_member(
    u: UnitOfWork, company_id: str, user_id: str
) -> None:
    for designation in u.rows(
        DESIGNATIONS,
        company_id=company_id,
        status="active",
        lock=True,
    ):
        source = u.get("sources", designation["source_id"])
        if source["user_id"] != user_id:
            continue
        before = {
            "status": designation["status"],
            "designation_version": designation["designation_version"],
        }
        u.change(
            DESIGNATIONS,
            {"id": designation["id"]},
            status="revoked",
            designation_version=designation["designation_version"] + 1,
            updated_at=u.timestamp,
            revoked_at=u.timestamp,
        )
        from app.modules.classification import (
            record_company_pc_source_designation_event,
        )

        record_company_pc_source_designation_event(
            u,
            None,
            source["id"],
            u.get(DESIGNATIONS, designation["id"]),
            before,
            "company_pc_source_membership_revoked",
        )


OPERATIONS = {
    "listCompanyPcInputSources": list_company_pc_input_sources,
    "designateCompanyPcInputSource": designate_company_pc_input_source,
    "revokeCompanyPcInputSource": revoke_company_pc_input_source,
}
