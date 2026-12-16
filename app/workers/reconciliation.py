"""Unknown external effects: read-only proof, never another send/write."""

from datetime import timedelta
from typing import Any

from app.bootstrap import Runtime
from app.core.exceptions import AppError, require
from app.modules.auth import integration, is_active_user
from app.modules.delivery import (
    name_for,
    queue_pc_reconciliation,
    reconcile_drive_items,
    storage_items_for_task,
    storage_task_by_id,
    storage_task_if_exists,
)
from app.modules.report import owned_revision
from app.modules.review import approval_by_id
from app.modules.settings import is_pc_source, owned_source
from app.modules.workflow import (
    RECONCILE_DELAYS as DELAYS,
)
from app.modules.workflow import (
    due_reconciliation_ids,
    job_actor,
    job_attempt_for_lease,
    lock_unknown_job,
    record_reconciled_job,
    resume_reconciled_job,
    schedule_reconciliation,
)
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import owned_file_ref, read_snapshot, ref_snapshot, sha


def prepare(
    u: UnitOfWork, job: dict[str, Any], runtime: Runtime
) -> tuple[Any, ...] | None:
    attempt = job_attempt_for_lease(u, job["id"], job["lease_epoch"])
    if not attempt or not is_active_user(u, job_actor(job)):
        return None
    if job["kind"] == "send_support_email":
        return (
            ("support_email", attempt["provider_result_ref"])
            if attempt["provider_result_ref"]
            else None
        )
    if job["kind"] == "send_message":
        # gmail.send cannot read the mailbox; a durably recorded response is sufficient.
        if attempt["provider_result_ref"]:
            return (
                "send",
                attempt["provider_result_ref"],
                attempt["recipient_membership_snapshot"],
            )
        if runtime.config.use_test_adapters:
            return (
                "test_send",
                job["target_id"],
                attempt["recipient_membership_snapshot"],
            )
        return None
    if job["kind"] == "notify":
        # A successful send response was persisted; otherwise no message ID is known.
        return (
            ("notify", attempt["provider_result_ref"])
            if attempt["provider_result_ref"]
            else None
        )
    if job["kind"] == "store_backup":
        task = storage_task_by_id(u, job["target_id"])
        source = owned_source(u, job["owner_id"], task["source_id"])
        if source["kind"] != "drive" or source["status"] != "active":
            return None
        it = integration(u, job["owner_id"], "drive_write")
        require(it["id"] == source["integration_id"], "OAUTH_SCOPE_REQUIRED", 403)
        approval = approval_by_id(u, task["approval_id"])
        version = owned_revision(u, approval["revision_id"], job["owner_id"])
        rows = storage_items_for_task(u, task["id"])
        if len(rows) != 3 or {row["role"] for row in rows} != {
            "pdf",
            "json",
            "manifest",
        }:
            return None
        items = []
        for item in rows:
            ref = owned_file_ref(u, item["file_ref_id"], job["owner_id"])
            snapshot = ref_snapshot(u, ref)
            expected = snapshot[4]
            if item["status"] == "succeeded":
                require(
                    item["verified_sha256"] == expected and item["external_ref"],
                    "RESULT_UNKNOWN",
                )
                continue
            if item["status"] in {"pending", "retry_wait"}:
                # No write effect was started, or failure was explicitly confirmed.
                continue
            if item["status"] not in {"unknown", "writing"} or not item["external_ref"]:
                return None
            items.append(
                (
                    item["id"],
                    name_for(version["id"], item["role"]),
                    expected,
                    item["external_ref"],
                    snapshot,
                )
            )
        return ("drive", it, source["locator"], sorted(items))
    return None


def observe(runtime: Runtime, proof: tuple[Any, ...]) -> Any:
    kind = proof[0]
    if kind == "drive":
        _, it, folder, items = proof
        results = {}
        for item_id, name, expected, external_ref, snapshot in items:
            read_snapshot(runtime.storage, snapshot)
            actual = runtime.adapters.read_backup_id(it, folder, name, external_ref)
            if actual and actual[0] == external_ref and sha(actual[1]) == expected:
                results[item_id] = (actual[0], expected)
        return results
    if kind == "test_send":
        return (
            ("test-accepted-" + proof[1], proof[2])
            if (runtime.adapters.root / f"{proof[1]}.eml").is_file()
            else None
        )
    if kind == "send":
        return proof[1:]
    if kind in {"notify", "support_email"}:
        return proof[1]


def finish(
    u: UnitOfWork,
    job: dict[str, Any],
    proof: tuple[Any, ...],
    observed: Any,
    runtime: Runtime,
) -> None:
    if proof[0] == "drive":
        status = reconcile_drive_items(u, job, observed)
        if status == "unknown":
            return
        if status != "succeeded":
            resume_reconciled_job(u, job, status)
            return
    elif proof[0] in {"send", "test_send"}:
        from app.use_cases.delivery_flow import finalize_send

        provider, members = observed
        require(members is not None)
        finalize_send(u, job, runtime, provider, members)
    elif proof[0] == "notify":
        from app.modules.reminder import record_reconciled_notification

        record_reconciled_notification(u, job["target_id"], observed)
    elif proof[0] == "support_email":
        from app.modules.support import mark_accepted

        mark_accepted(u, job["target_id"], observed)
    record_reconciled_job(u, job)


def reconcile_due(runtime: Runtime) -> None:
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        ids = due_reconciliation_ids(u)
    for job_id in ids:
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            job = lock_unknown_job(u, job_id)
            if (
                not job
                or not job["next_reconcile_at"]
                or job["next_reconcile_at"] > u.timestamp
            ):
                continue
            if job["reconcile_count"] >= len(DELAYS):
                schedule_reconciliation(u, job_id, None)
                continue
            if job["kind"] == "store_backup":
                task = storage_task_if_exists(u, job["target_id"])
                if task and is_pc_source(u, task["source_id"]):
                    try:
                        queue_pc_reconciliation(u, job)
                    except AppError as exc:
                        # No write is retried. A disconnected device can return later.
                        next_at = (
                            next(
                                (
                                    job["unknown_since"] + timedelta(seconds=delay)
                                    for delay in DELAYS
                                    if job["unknown_since"] + timedelta(seconds=delay)
                                    > u.timestamp
                                ),
                                None,
                            )
                            if exc.info["code"] == "PC_OFFLINE"
                            else None
                        )
                        schedule_reconciliation(u, job_id, next_at)
                    continue
            try:
                proof = prepare(u, job, runtime)
            except AppError:
                proof = None
            count = job["reconcile_count"] + 1 if proof else job["reconcile_count"]
            next_at = (
                job["unknown_since"] + timedelta(seconds=DELAYS[count])
                if proof and count < len(DELAYS)
                else None
            )
            schedule_reconciliation(u, job_id, next_at, count=count)
        if not proof:
            continue
        try:
            observed = observe(runtime, proof)
            if observed is None:
                continue
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                current = lock_unknown_job(u, job_id)
                if (
                    not current
                    or current["lease_epoch"] != job["lease_epoch"]
                    or current["reconcile_count"] != count
                ):
                    continue
                # Reauthorize and ensure the source/expected bytes have not
                # changed.
                if prepare(u, current, runtime) == proof:
                    finish(u, current, proof, observed, runtime)
        except AppError:
            continue
