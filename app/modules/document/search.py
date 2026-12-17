"""Metadata-only Elasticsearch projection. PostgreSQL is the permission authority."""

from __future__ import annotations

import logging
from time import monotonic
from typing import TYPE_CHECKING

from app.core.exceptions import AppError, require
from app.modules.auth import is_active_user
from app.modules.classification import authorize_resource_access
from app.modules.workflow import register_job
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import file_access

if TYPE_CHECKING:
    from app.bootstrap import Runtime

Row = dict[str, object]


def projection(u: UnitOfWork, version: Row) -> Row | None:
    doc = u.one("documents", id=version["document_id"], owner_id=version["owner_id"])
    if (
        not doc
        or not version["file_ref_id"]
        or not is_active_user(u, version["owner_id"])
    ):
        return None
    try:
        authorize_resource_access(
            u, version["owner_id"], "document", doc["id"], capability="read"
        )
    except AppError as exc:
        if exc.status in {403, 404}:
            return None
        raise
    try:
        file_access(u, version["owner_id"], version["file_ref_id"])
    except AppError as exc:
        if exc.status == 404:
            return None
        raise
    return {
        "owner_id": version["owner_id"],
        "document_id": doc["id"],
        "title": doc["title"],
        "title_folded": doc["title"].casefold(),
        "version_no": version["version_no"],
        "expires_at": min(version["expires_at"], doc["expires_at"]).isoformat(),
    }


def queue_pending(u: UnitOfWork) -> None:
    for version in u.rows("document_versions"):
        if projection(u, version) is None:
            continue
        register_job(u, "index_document", version["id"], version["owner_id"])


def execute_index(runtime: Runtime, job: Row) -> None:
    from app.modules.workflow import live_job, renewal, success

    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, job)
        version = u.owner("document_versions", job["target_id"], job["owner_id"])
        data = projection(u, version)
        require(data is not None, "RESOURCE_NOT_FOUND", 404)
    # Index-by-UUID is idempotent; failure is safe to retry, unlike message send.
    try:
        with renewal(runtime, job):
            runtime.search.put(job["target_id"], data)
    except Exception as exc:
        raise AppError(
            "INTEGRATION_UNAVAILABLE",
            503,
            retryable=True,
            external_result="confirmed_failure",
        ) from exc
    try:
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            live_job(u, job)
            version = u.owner("document_versions", job["target_id"], job["owner_id"])
            require(projection(u, version) == data, "RESOURCE_NOT_FOUND", 404)
            success(u, job, version["id"])
    except AppError:
        # A delete/expiry may have raced the external index write. Remove only
        # an invalid projection; another valid generation must not be deleted.
        try:
            remove_if_stale(runtime, job["target_id"])
        except Exception:
            # The periodic reconciliation remains the crash/failure recovery path.
            logging.getLogger("haejwo").warning("late document index cleanup pending")
        raise


def remove_if_stale(runtime: Runtime, version_id: str) -> None:
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        version = u.one("document_versions", id=version_id)
        stale = not version or projection(u, version) is None
    if stale:
        runtime.search.remove(version_id)


def remove_stale(runtime: Runtime) -> None:
    """Periodic reconciliation also covers withdrawal when no owner Job survives."""
    if (
        not runtime.config.use_test_adapters
        and monotonic() - getattr(runtime, "_search_cleanup_at", -1000) < 60
    ):
        return
    try:
        for version_id in runtime.search.ids():
            remove_if_stale(runtime, version_id)
        runtime._search_cleanup_at = monotonic()
    except Exception:
        # DB access remains denied even while the projection is unavailable.
        logging.getLogger("haejwo").warning("document index cleanup pending")
