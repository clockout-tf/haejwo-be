"""Execute due company deletion without a member session."""

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from app.core.exceptions import require
from app.modules.auth import (
    lock_purge_company,
    lock_users_for_maintenance,
    remove_company_memberships,
)
from app.modules.lifecycle import purge
from app.platform.database.maintenance import record_minimum_audit
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.files import (
    grants_for_resource,
    purge_pending_blobs,
    purge_staged_objects,
)

if TYPE_CHECKING:
    from app.bootstrap import Runtime

TASKS = "company_purge_tasks"
SCOPE = (
    "workflows",
    "workflow_runs",
    "schedules",
    "recordings",
    "template_registration_drafts",
    "report_templates",
    "reports",
    "report_revisions",
    "backup_packages",
    "backup_checks",
    "jobs",
    "documents",
    "document_versions",
    "file_refs",
    "upload_reservations",
    "resource_grants",
)
ASSET_TABLES = {
    "document": "documents",
    "report": "reports",
    "template": "report_templates",
}


def asset_scope(
    u: UnitOfWork, company_id: str, resource: dict, *, confirmed: bool = False
) -> dict:
    table = ASSET_TABLES[resource["kind"]]
    row = u.one(
        table, id=resource["id"], owner_company_id=company_id, live=not confirmed
    )
    if row is None:
        require(confirmed, "RESOURCE_NOT_FOUND", 404)
        return {}
    roots = [(table, row)]
    roots.extend(
        ("resource_grants", grant)
        for grant in grants_for_resource(
            u, resource["kind"], resource["id"], live=False
        )
        if grant["owner_company_id"] == company_id
    )
    selected = purge.expand(u, roots)
    _include_revision_backup_checks(u, company_id, selected)
    return selected


def _include_revision_backup_checks(
    u: UnitOfWork, company_id: str, selected: dict
) -> None:
    revision_ids = {
        row["id"] for (table, _), row in selected.items() if table == "report_revisions"
    }
    for revision_id in revision_ids:
        for check in u.rows(
            "backup_checks",
            revision_id=revision_id,
            owner_company_id=company_id,
            live=False,
        ):
            selected[purge.identity(u, "backup_checks", check)] = check


def block_asset(u: UnitOfWork, company_id: str, resource: dict, selected: dict) -> None:
    _require_company_scope(company_id, selected)
    if resource["kind"] == "template":
        table = ASSET_TABLES["template"]
        u.change(
            table, {"id": resource["id"], "owner_company_id": company_id}, enabled=False
        )
    purge.block_rows(u, selected)


def record_asset_purge(
    u: UnitOfWork, company_id: str, resource: dict, impact_digest: str
) -> dict:
    return u.add(
        TASKS,
        company_id=company_id,
        asset_id=resource["id"],
        asset_kind=resource["kind"],
        status="pending",
        stage="scope",
        impact_digest=impact_digest,
        purge_due_at=u.timestamp,
        lease_epoch=0,
        attempt_count=0,
        expires_at=None,
    )


def pending_asset_purge(u: UnitOfWork, company_id: str, resource: dict) -> bool:
    return any(
        row["status"] != "succeeded"
        for row in u.rows(
            TASKS,
            company_id=company_id,
            asset_id=resource["id"],
            asset_kind=resource["kind"],
            live=False,
        )
    )


def asset_purge_status(u: UnitOfWork, company_id: str, deletion_id: str) -> dict:
    row = u.one(TASKS, company_id=company_id, id=deletion_id, live=False)
    require(row and row["asset_kind"], "RESOURCE_NOT_FOUND", 404)
    return {"deletion_id": row["id"], "status": row["status"]}


def _due(u: UnitOfWork, task: dict) -> bool:
    if task["purge_due_at"] > u.timestamp:
        return False
    if task["status"] == "running":
        return task["lease_until"] <= u.timestamp
    if task["status"] == "retry_wait":
        return task["next_attempt_at"] <= u.timestamp
    return task["status"] == "pending"


def _claim(u: UnitOfWork, task_id: str) -> dict | None:
    task = u.one(TASKS, id=task_id, lock=True, live=False)
    if not task or not _due(u, task):
        return None
    claim = {
        "status": "running",
        "lease_owner": uid(),
        "lease_epoch": task["lease_epoch"] + 1,
        "lease_until": u.timestamp + timedelta(minutes=5),
        "attempt_count": task["attempt_count"] + 1,
        "next_attempt_at": None,
        "error_code": None,
    }
    u.change(TASKS, {"id": task_id}, **claim)
    return {**task, **claim}


def _current(u: UnitOfWork, expected: dict) -> dict | None:
    current = u.one(
        TASKS,
        id=expected["id"],
        lease_owner=expected["lease_owner"],
        lease_epoch=expected["lease_epoch"],
        status="running",
        lock=True,
        live=False,
    )
    if current and current["lease_until"] > u.timestamp:
        return current
    return None


def _require_company_scope(company_id: str, selected: dict) -> None:
    for (table, _), row in selected.items():
        require(
            row.get("owner_company_id") in {None, company_id}
            and row.get("ownership_company_id") in {None, company_id}
            and row.get("owner_id") is None
            and not (table == "jobs" and row["status"] == "unknown"),
            "INVALID_STATE",
        )


def _purge_scope(u: UnitOfWork, runtime: "Runtime", task: dict) -> dict:
    company_id = task["company_id"]
    asset_kind = task["asset_kind"]
    if asset_kind:
        resource = {"kind": asset_kind, "id": task["asset_id"]}
        selected = asset_scope(u, company_id, resource, confirmed=True)
        if asset_kind == "template" and _template_is_pinned(u, resource["id"]):
            selected.pop((ASSET_TABLES["template"], (("id", resource["id"]),)), None)
    else:
        roots = [
            (table, row)
            for table in SCOPE
            for row in u.rows(table, owner_company_id=company_id, live=False)
        ]
        selected = purge.expand(u, roots)
    _require_company_scope(company_id, selected)
    staged = {
        row["staged_object_key"]
        for (table, _), row in selected.items()
        if table == "upload_reservations" and row["staged_object_key"]
    }
    blobs = purge.purge_rows(u, runtime, selected, independent=False)
    if not asset_kind:
        remove_company_memberships(u, company_id)
    manifest = {"blob_ids": sorted(blobs), "staged_keys": sorted(staged)}
    u.change(TASKS, {"id": task["id"]}, stage="objects", purge_manifest=manifest)
    return manifest


def _template_is_pinned(u: UnitOfWork, template_id: str) -> bool:
    from app.modules.report import template_has_revision
    from app.modules.workflow import template_has_run

    return template_has_revision(u, template_id) or template_has_run(u, template_id)


def _process(runtime: "Runtime", claimed: dict) -> bool:
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        lock_users_for_maintenance(u)
        lock_purge_company(
            u, claimed["company_id"], asset_purge=claimed["asset_kind"] is not None
        )
        if (task := _current(u, claimed)) is None:
            return False
        manifest = task["purge_manifest"]
        if task["stage"] == "scope":
            manifest = _purge_scope(u, runtime, task)
        require(manifest is not None)
    clean_blobs = purge_pending_blobs(runtime, set(manifest["blob_ids"]))
    clean_objects = purge_staged_objects(runtime, set(manifest["staged_keys"]))
    return clean_blobs and clean_objects


def _finish(u: UnitOfWork, claimed: dict, complete: bool) -> None:
    if _current(u, claimed) is None:
        return
    changes = (
        {
            "status": "succeeded",
            "stage": "done",
            "completed_at": u.timestamp,
            "expires_at": u.timestamp + timedelta(days=180),
            "purge_manifest": None,
        }
        if complete
        else {
            "status": "retry_wait",
            "error_code": "COMPANY_PURGE_INCOMPLETE",
            "next_attempt_at": u.timestamp + timedelta(minutes=1),
        }
    )
    u.change(
        TASKS, {"id": claimed["id"]}, lease_owner=None, lease_until=None, **changes
    )
    record_minimum_audit(u, "company_purge", "succeeded" if complete else "failed")


def process_due(runtime: "Runtime") -> None:
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        ids = []
        for task in u.rows(TASKS, live=False):
            if task["expires_at"] and task["expires_at"] <= u.timestamp:
                u.remove(TASKS, id=task["id"])
            elif _due(u, task):
                ids.append(task["id"])
    for task_id in sorted(ids):
        with runtime.engine.begin() as connection:
            claimed = _claim(UnitOfWork(connection), task_id)
        if claimed is None:
            continue
        try:
            complete = _process(runtime, claimed)
        except Exception as error:
            logging.getLogger("haejwo").warning(
                "company purge remains pending: %s", type(error).__name__
            )
            complete = False
        with runtime.engine.begin() as connection:
            _finish(UnitOfWork(connection), claimed, complete)
