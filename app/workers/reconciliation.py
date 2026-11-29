"""Unknown external effects: read-only proof, never another send/write."""

from datetime import timedelta
from typing import Any

from app.bootstrap import Runtime
from app.core.exceptions import AppError, require
from app.modules.auth.service import integration
from app.modules.delivery.storage_jobs import name_for
from app.modules.workflow.jobs import (
    RECONCILE_DELAYS as DELAYS,
)
from app.modules.workflow.jobs import first_check as first_check
from app.modules.workflow.jobs import (
    record_reconciled_job,
    resume_reconciled_job,
    schedule_reconciliation,
)
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import read_snapshot, ref_snapshot, sha


def prepare(
    u: UnitOfWork, job: dict[str, Any], runtime: Runtime
) -> tuple[Any, ...] | None:
    attempt = u.one("job_attempts", job_id=job["id"], lease_epoch=job["lease_epoch"])
    if not attempt or not u.one("users", id=job["owner_id"], status="active"):
        return None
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
        task = u.get("storage_tasks", job["target_id"])
        source = u.owner("sources", task["source_id"], job["owner_id"], "user_id")
        if source["kind"] != "drive" or source["status"] != "active":
            return None
        it = integration(u, job["owner_id"], "drive_write")
        require(it["id"] == source["integration_id"], "OAUTH_SCOPE_REQUIRED", 403)
        approval = u.get("approvals", task["approval_id"])
        version = u.owner("report_revisions", approval["revision_id"], job["owner_id"])
        rows = u.rows("storage_items", storage_task_id=task["id"])
        if len(rows) != 3 or {row["role"] for row in rows} != {
            "pdf",
            "json",
            "manifest",
        }:
            return None
        items = []
        for item in rows:
            ref = u.owner("file_refs", item["file_ref_id"], job["owner_id"])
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
    if kind == "notify":
        return proof[1]


def finish(
    u: UnitOfWork,
    job: dict[str, Any],
    proof: tuple[Any, ...],
    observed: Any,
    runtime: Runtime,
) -> None:
    if proof[0] == "drive":
        from app.modules.delivery.storage_jobs import reconcile_drive_items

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
        from app.modules.reminder.service import record_reconciled_notification

        record_reconciled_notification(u, job["target_id"], observed)
    record_reconciled_job(u, job)


def reconcile_due(runtime: Runtime) -> None:
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        ids = [
            j["id"]
            for j in u.rows("jobs", status="unknown")
            if j["next_reconcile_at"] and j["next_reconcile_at"] <= u.timestamp
        ]
    for job_id in ids:
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            job = u.one("jobs", id=job_id, status="unknown", lock=True)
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
                task = u.one("storage_tasks", id=job["target_id"])
                source = u.one("sources", id=task["source_id"]) if task else None
                if source and source["kind"] == "pc":
                    from app.modules.delivery.storage_jobs import (
                        queue_pc_reconciliation,
                    )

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
                current = u.one("jobs", id=job_id, status="unknown", lock=True)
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
