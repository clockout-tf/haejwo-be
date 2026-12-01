from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Callable

import sqlalchemy as sa

from app.core.contracts import digest, dto, page
from app.core.exceptions import AppError, require
from app.modules.settings.service import settings, time_value, tz
from app.platform.database.store import UnitOfWork


def service_ai_usage(
    u: UnitOfWork,
    user_id: str,
    period_start: datetime,
    period_end: datetime,
    as_of: datetime,
) -> dict:
    """서비스 운영 화면에 공개할 개인 AI 사용량을 집계한다."""
    attempts = u.table("job_attempts")
    valid_period = sa.and_(
        attempts.c.started_at >= period_start,
        attempts.c.started_at < period_end,
        attempts.c.access_state == "active",
        attempts.c.expires_at > as_of,
    )
    attributed = sa.and_(valid_period, attempts.c.usage_user_id == user_id)
    sums = (
        u.connection.execute(
            sa.select(
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                attempts.c.usage_state == "confirmed",
                                attempts.c.actual_input_tokens,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("input_tokens"),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                attempts.c.usage_state == "confirmed",
                                attempts.c.actual_output_tokens,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("output_tokens"),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                attempts.c.usage_state == "confirmed",
                                attempts.c.actual_cost_microusd,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("confirmed_cost"),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                attempts.c.usage_state.in_(["reserved", "unknown"]),
                                attempts.c.reserved_cost_microusd,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("reserved_cost"),
                sa.func.count()
                .filter(attempts.c.usage_state == "unknown")
                .label("unknown_count"),
            ).where(attributed)
        )
        .mappings()
        .one()
    )
    missing = u.connection.execute(
        sa.select(sa.func.count())
        .select_from(attempts)
        .where(
            valid_period,
            attempts.c.usage_state.in_(["confirmed", "reserved", "unknown"]),
            attempts.c.usage_user_id.is_(None),
        )
    ).scalar_one()
    return {
        "coverage": "partial" if missing else "complete",
        "ai": {
            "confirmed_input_tokens": int(sums["input_tokens"]),
            "confirmed_output_tokens": int(sums["output_tokens"]),
            "confirmed_cost_microusd": int(sums["confirmed_cost"]),
            "reserved_cost_microusd": int(sums["reserved_cost"]),
            "unknown_attempt_count": int(sums["unknown_count"]),
        },
    }


if TYPE_CHECKING:
    from app.bootstrap import Runtime


def acquire(u: UnitOfWork, actor: str, run_id: str) -> None:
    u.get("users", actor, lock=True)
    require(not u.one("active_slots", owner_id=actor), "ACTIVE_SLOT_BUSY")
    u.add("active_slots", owner_id=actor, run_id=run_id, acquired_at=u.timestamp)


def release(u: UnitOfWork, actor: str, run_id: str) -> None:
    u.get("users", actor, lock=True)
    u.remove("active_slots", owner_id=actor, run_id=run_id)


def access(u: UnitOfWork, workflow_id: str, actor: str, write: bool = False) -> dict:
    row = u.get("workflows", workflow_id)
    require(
        u.get("users", row["owner_id"])["status"] == "active", "RESOURCE_NOT_FOUND", 404
    )
    if row["owner_id"] != actor:
        require(
            not write
            and u.one("review_assignments", workflow_id=workflow_id, reviewer_id=actor),
            "RESOURCE_NOT_FOUND",
            404,
        )
    return row


def run_access(u: UnitOfWork, run_id: str, actor: str, write: bool = False) -> dict:
    row = u.get("workflow_runs", run_id, lock=write)
    if row["owner_id"] != actor:
        access(u, row["workflow_id"], actor, write)
    require(
        u.get("users", row["owner_id"])["status"] == "active", "RESOURCE_NOT_FOUND", 404
    )
    return row


def reopen_selection(u: UnitOfWork, run_id: str) -> None:
    u.change(
        "workflow_runs",
        {"id": run_id},
        input_selection_closed_at=None,
        selection_finalized_at=None,
    )


def finalize_selection(u: UnitOfWork, run_id: str) -> None:
    u.change("workflow_runs", {"id": run_id}, selection_finalized_at=u.timestamp)


def close_input_selection(
    u: UnitOfWork, run: dict, modes: list[str], pending: bool
) -> None:
    u.change(
        "workflow_runs",
        {"id": run["id"]},
        settings_snapshot={**run["settings_snapshot"], "input_modes": modes},
        input_selection_closed_at=u.timestamp,
        selection_finalized_at=None
        if pending and "automatic" in modes
        else u.timestamp,
    )


def reopen_collection(u: UnitOfWork, run_id: str) -> None:
    u.change("workflow_runs", {"id": run_id}, selection_finalized_at=None)


def block_collection(u: UnitOfWork, run: dict) -> None:
    u.change(
        "workflow_runs",
        {"id": run["id"]},
        status="blocked",
        blocked_stage="input_collection",
    )
    u.bump(run["owner_id"])


def handoff_to_pc(u: UnitOfWork, job: dict) -> None:
    u.change(
        "jobs", {"id": job["id"]}, status="blocked", lease_owner=None, lease_until=None
    )
    u.change(
        "job_attempts",
        {"id": job["attempt_id"]},
        finished_at=u.timestamp,
        outcome="succeeded",
    )


def finish_tracking(
    u: UnitOfWork,
    job: dict,
    outcome: str,
    version_id: str | None,
    error_code: str | None,
) -> None:
    u.change(
        "jobs",
        {"id": job["id"]},
        status=outcome,
        result_ref=version_id,
        error_code=error_code,
    )
    u.bump(job["owner_id"])


def record_external_effect_start(u: UnitOfWork, attempt_id: str) -> None:
    u.change("job_attempts", {"id": attempt_id}, effect_started_at=u.timestamp)


def record_external_receipt(u: UnitOfWork, attempt_id: str, provider_ref: str) -> None:
    u.change("job_attempts", {"id": attempt_id}, provider_result_ref=provider_ref)


def record_storage_outcome(
    u: UnitOfWork, job: dict, task_id: str, status: str, code: str
) -> None:
    require(status in {"unknown", "failed", "succeeded"})
    error = AppError(
        code,
        409,
        stage="storage",
        external_result="unknown" if status == "unknown" else "confirmed_failure",
    ).info
    values = dict(
        status=status,
        error_code=code if status != "succeeded" else None,
        error_info=error if status != "succeeded" else None,
        result_ref=task_id if status == "succeeded" else None,
        next_reconcile_at=None,
    )
    if status == "unknown":
        unknown_since = job["unknown_since"] or u.timestamp
        values["unknown_since"] = unknown_since
        pending = any(
            c["action"] == "check" and c["status"] in {"pending", "claimed"}
            for c in u.rows("pc_commands", job_id=job["id"])
        )
        from app.modules.workflow.jobs import RECONCILE_DELAYS as DELAYS

        if not pending and job["reconcile_count"] < len(DELAYS):
            values["next_reconcile_at"] = unknown_since + timedelta(
                seconds=DELAYS[job["reconcile_count"]]
            )
    u.change("jobs", {"id": job["id"]}, **values)


def resume_pc_unstarted(u: UnitOfWork, job_id: str) -> None:
    u.change(
        "jobs",
        {"id": job_id},
        status="blocked",
        error_code=None,
        error_info=None,
        next_reconcile_at=None,
        unknown_since=None,
    )


def record_pc_reconciliation(u: UnitOfWork, job_id: str, count: int) -> None:
    require(1 <= count <= 3, "RESULT_UNKNOWN")
    u.change("jobs", {"id": job_id}, reconcile_count=count, next_reconcile_at=None)


def finish_pc_backup_check(u: UnitOfWork, job_id: str, check_id: str) -> None:
    if not any(
        c["status"] in {"pending", "claimed"}
        for c in u.rows("pc_commands", job_id=job_id)
    ):
        u.change("jobs", {"id": job_id}, status="succeeded", result_ref=check_id)


def report_generated(u: UnitOfWork, run_id: str) -> None:
    u.change("workflow_runs", {"id": run_id}, status="checking")


def resume_editing(u: UnitOfWork, run_id: str) -> None:
    u.change("workflow_runs", {"id": run_id}, status="editing")


def await_review(u: UnitOfWork, run_id: str) -> None:
    u.change("workflow_runs", {"id": run_id}, status="review_pending")


def mark_approved(u: UnitOfWork, run_id: str) -> None:
    u.change("workflow_runs", {"id": run_id}, status="approved")


def end_waiting_run(u: UnitOfWork, run_id: str) -> None:
    run = u.one("workflow_runs", id=run_id)
    if run and run["status"] == "waiting_slot":
        u.change("workflow_runs", {"id": run_id}, status="ended")


def end_report_runs(u: UnitOfWork, workflow_id: str) -> None:
    for run in u.rows("workflow_runs", workflow_id=workflow_id):
        if run["status"] not in {"approved", "ended"}:
            u.change("workflow_runs", {"id": run["id"]}, status="ended")
            u.remove("active_slots", run_id=run["id"])


def release_run_slot(u: UnitOfWork, run_id: str) -> None:
    u.remove("active_slots", run_id=run_id)


def record_purge_targets(
    u: UnitOfWork, job: dict, blob_ids: set[str], staged_keys: set[str]
) -> None:
    u.change(
        "jobs",
        {"id": job["id"]},
        input_ref={
            **job["input_ref"],
            "purge_blob_ids": sorted(blob_ids),
            "purge_staged_keys": sorted(staged_keys),
        },
    )


def cancel_unstarted_notification(u: UnitOfWork, delivery_id: str) -> None:
    for job in u.rows("jobs", target_id=delivery_id, kind="notify"):
        if job["status"] in {"pending", "retry_wait", "blocked"}:
            u.change("jobs", {"id": job["id"]}, status="cancelled")


def readiness(u: UnitOfWork, r: dict) -> bool:
    if not r["input_selection_closed_at"] or not r["selection_finalized_at"]:
        return False
    inputs = [
        i for i in u.rows("input_items", run_id=r["id"]) if i["status"] != "excluded"
    ]
    if not inputs or any(i["status"] != "valid" for i in inputs):
        return False
    kinds = {
        "automatic" if i["source_kind"] in {"pc", "drive"} else i["source_kind"]
        for i in inputs
    }
    return set(r["settings_snapshot"]["input_modes"]) <= kinds


def run_dto(u: UnitOfWork, row: dict) -> dict:
    return dto(
        "Run",
        row,
        slot_held=bool(u.one("active_slots", run_id=row["id"])),
        input_ready=readiness(u, row),
    )


def workflow_dto(u: UnitOfWork, row: dict) -> dict:
    slot = u.one("active_slots", owner_id=row["owner_id"])
    active = u.one("workflow_runs", id=slot["run_id"]) if slot else None
    run_id = active["id"] if active and active["workflow_id"] == row["id"] else None
    rep = u.one("reports", workflow_id=row["id"])
    return dto(
        "Workflow",
        row,
        active_run_id=run_id,
        latest_report_id=rep["id"] if rep else None,
    )


def register_job(
    u: UnitOfWork,
    kind: str,
    target_id: str,
    actor: str,
    *,
    workflow_id: str | None = None,
    run_id: str | None = None,
    input_ref: dict | None = None,
    effect_key: str | None = None,
) -> dict:
    key = effect_key or f"{kind}:{target_id}"
    row = u.one("jobs", effect_key=key, live=False)
    if row:
        return row
    from app.platform.observability import job_context

    return u.add(
        "jobs",
        **job_context(),
        owner_id=actor,
        workflow_id=workflow_id,
        run_id=run_id,
        kind=kind,
        target_id=target_id,
        effect_key=key,
        status="pending",
        attempt_count=0,
        recovery_round=0,
        lease_epoch=0,
        input_ref=input_ref or {},
        next_attempt_at=u.timestamp,
        next_dispatch_at=u.timestamp,
        reconcile_count=0,
    )


def invalidate_job(u: UnitOfWork, job: dict) -> None:
    """접근 회수 후 실행권을 종료한다. 시작한 외부 효과는 취소로 위조하지 않는다."""
    if job["status"] == "unknown":
        u.change("jobs", {"id": job["id"]}, next_reconcile_at=None)
        return
    if job["status"] not in {"pending", "retry_wait", "blocked", "paused", "running"}:
        return
    attempt = u.one(
        "job_attempts", job_id=job["id"], lease_epoch=job["lease_epoch"], live=False
    )
    unknown = job["status"] == "running" and bool(
        attempt and attempt["effect_started_at"]
    )
    changes = dict(
        status="unknown" if unknown else "cancelled",
        lease_epoch=job["lease_epoch"] + 1,
        lease_owner=None,
        lease_until=None,
        next_reconcile_at=None,
        next_dispatch_at=None,
        next_attempt_at=None,
    )
    if unknown:
        error = AppError("RESULT_UNKNOWN", 409, external_result="unknown").info
        changes.update(
            unknown_since=u.timestamp, error_code=error["code"], error_info=error
        )
    u.change("jobs", {"id": job["id"]}, **changes)
    if job["status"] == "running" and attempt:
        result = dict(
            finished_at=u.timestamp, outcome="unknown" if unknown else "failed"
        )
        if unknown:
            result.update(error_code=error["code"], error_info=error)
        u.change("job_attempts", {"id": attempt["id"]}, **result)
        if job["kind"] in {"generate_report", "check_report"}:
            from app.modules.workflow.ai_usage import failed_usage

            failed_usage(u, attempt["id"])


def generation_context(
    u: UnitOfWork, run_id: str
) -> tuple[dict, list[dict], dict] | None:
    r = u.get("workflow_runs", run_id, lock=True)
    if (
        r["status"] not in {"collecting", "blocked"}
        or r["generation_input_snapshot"] is not None
        or not readiness(u, r)
    ):
        return None
    inputs = [i for i in u.rows("input_items", run_id=run_id) if i["status"] == "valid"]
    template = u.get("report_templates", r["template_id"])
    return r, inputs, template


def register_frozen_generation(
    u: UnitOfWork,
    r: dict,
    inputs: list[dict],
    template: dict,
    frozen_inputs: list[dict],
    app: Runtime,
) -> None:
    snapshot = {
        "input_ids": [i["id"] for i in inputs],
        "inputs": frozen_inputs,
        "template_id": template["id"],
        "template_version": template["version"],
        "template_digest": digest(template["schema"]),
        "generation_model": app.config.generation_model,
        "review_model": app.config.review_model,
        "prompt_version": "1",
    }
    run_id = r["id"]
    u.change(
        "workflow_runs",
        {"id": run_id},
        status="generating",
        generation_input_snapshot=snapshot,
        blocked_stage=None,
    )
    register_job(
        u,
        "generate_report",
        run_id,
        r["owner_id"],
        workflow_id=r["workflow_id"],
        run_id=run_id,
        input_ref=snapshot,
    )
    u.bump(r["owner_id"])


def waiting_runs(u: UnitOfWork, owner: str) -> list[dict]:
    return sorted(
        u.rows("workflow_runs", owner_id=owner, status="waiting_slot"),
        key=lambda r: (r["queue_at"], r["queue_order"]),
    )


def queued_occurrences(u: UnitOfWork, owner: str) -> list[dict]:
    ids = {s["id"] for s in u.rows("schedules", owner_id=owner)}
    return sorted(
        [
            o
            for o in u.rows("schedule_occurrences", status="queued")
            if o["schedule_id"] in ids
        ],
        key=lambda o: (o["scheduled_at"], o["registration_order"]),
    )


def queue_sequence(u: UnitOfWork) -> int:
    from app.platform.storage.files import lock_object

    # Registration order is global across users and occurrence/workflow queues.
    lock_object(u, "workflow:queue-sequence")
    return (
        max(
            [
                o["registration_order"]
                for o in u.rows("schedule_occurrences", live=False)
            ]
            + [
                r["queue_order"]
                for r in u.rows("workflow_runs", live=False)
                if r["queue_order"] is not None
            ]
            + [0]
        )
        + 1
    )


def restore_workflow(
    u: UnitOfWork, workflow_id: str, actor: str, existing: dict | None
) -> None:
    if not existing:
        u.add(
            "workflows",
            id=workflow_id,
            owner_id=actor,
            start_key=f"backup:{workflow_id}",
        )
    elif existing["access_state"] == "purged":
        u.change(
            "workflows",
            {"id": workflow_id},
            owner_id=actor,
            start_key=f"backup:{workflow_id}",
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )


def register_restored_run(
    u: UnitOfWork,
    workflow_id: str,
    actor: str,
    template_id: str | None,
    snapshot: dict,
    start: datetime,
    end: datetime,
    *,
    editable: bool,
) -> dict:
    if editable:
        require(
            not waiting_runs(u, actor) and not queued_occurrences(u, actor),
            "INVALID_STATE",
        )
    run = u.add(
        "workflow_runs",
        workflow_id=workflow_id,
        owner_id=actor,
        kind="restore",
        status="editing" if editable else "ended",
        template_id=template_id,
        settings_snapshot=snapshot,
        period_start=start,
        period_end=end,
        state_version=1,
    )
    if editable:
        acquire(u, actor, run["id"])
    return run


def next_report_run(
    u: UnitOfWork, rep: dict, v: dict, kind: str, allow_wait: bool = False
) -> dict:
    old = u.get("workflow_runs", v["run_id"])
    owner = rep["owner_id"]
    u.get("users", owner, lock=True)
    waiting = bool(
        u.one("active_slots", owner_id=owner)
        or waiting_runs(u, owner)
        or queued_occurrences(u, owner)
    )
    require(not waiting or allow_wait, "ACTIVE_SLOT_BUSY")
    run = u.add(
        "workflow_runs",
        workflow_id=rep["workflow_id"],
        owner_id=owner,
        kind=kind,
        status="waiting_slot" if waiting else "editing",
        template_id=v["template_id"],
        settings_snapshot=old["settings_snapshot"],
        period_start=old["period_start"],
        period_end=old["period_end"],
        deadline_at=old["deadline_at"],
        state_version=1,
        queue_at=u.timestamp if waiting else None,
        queue_order=queue_sequence(u) if waiting else None,
    )
    if not waiting:
        acquire(u, owner, run["id"])
    return run


def activate_waiting_edit(u: UnitOfWork, run: dict) -> str | bool:
    u.get("users", run["owner_id"], lock=True)
    if u.one("active_slots", owner_id=run["owner_id"]):
        return False
    edit = u.one("edit_sessions", run_id=run["id"], status="waiting_slot")
    if not edit:
        u.change("workflow_runs", {"id": run["id"]}, status="ended")
        return False
    acquire(u, run["owner_id"], run["id"])
    u.change("workflow_runs", {"id": run["id"]}, status="editing")
    u.bump(run["owner_id"])
    return edit["id"]


def start(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
) -> dict:
    u.get("users", a, lock=True)
    require(not u.one("active_slots", owner_id=a), "ACTIVE_SLOT_BUSY")
    require(not waiting_runs(u, a) and not queued_occurrences(u, a), "ACTIVE_SLOT_BUSY")
    template = u.get("report_templates", b["template_id"])
    require(template["enabled"], "RESOURCE_NOT_FOUND", 404)
    for sid in b["source_ids"]:
        source = u.owner("sources", sid, a, "user_id")
        require(
            source["purpose"] == "input" and source["status"] == "active",
            "INVALID_STATE",
        )
    start_at = (
        time_value(b["period_start"])
        if b.get("period_start")
        else u.timestamp - timedelta(days=7)
    )
    end_at = time_value(b["period_end"]) if b.get("period_end") else u.timestamp
    require(start_at < end_at, "VALIDATION_ERROR", 422)
    w = u.add("workflows", owner_id=a, start_key=app.command_key)
    snapshot = {
        **settings(u, a)["defaults"],
        "input_modes": b["input_modes"],
        "source_ids": b["source_ids"],
        "template_id": b["template_id"],
    }
    if "title_query" in b:
        snapshot["title_query"] = b["title_query"].strip()
    r = u.add(
        "workflow_runs",
        workflow_id=w["id"],
        owner_id=a,
        kind="initial",
        status="collecting",
        template_id=b["template_id"],
        settings_snapshot=snapshot,
        period_start=start_at,
        period_end=end_at,
        deadline_at=time_value(b["deadline_at"]) if b.get("deadline_at") else None,
        state_version=1,
    )
    acquire(u, a, r["id"])
    if "automatic" in b["input_modes"]:
        from app.modules.workflow.pc import begin_collection

        begin_collection(u, r)
    return {"workflow": workflow_dto(u, w), "run": run_dto(u, r)}


def get_workflow(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return workflow_dto(u, access(u, p["workflow_id"], a))


def list_workflows(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    rows = u.rows("workflows", owner_id=a)
    rows += [
        u.get("workflows", r["workflow_id"])
        for r in u.rows("review_assignments", reviewer_id=a)
    ]
    return page([workflow_dto(u, r) for r in rows], q)


def get_run(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    return run_dto(u, run_access(u, p["run_id"], a))


def list_runs(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    access(u, p["workflow_id"], a)
    return page(
        [run_dto(u, r) for r in u.rows("workflow_runs", workflow_id=p["workflow_id"])],
        q,
    )


def end_run(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    u.get("users", a, lock=True)
    r = run_access(u, p["run_id"], a, True)
    require(r["status"] not in {"approved", "ended"})
    u.change("workflow_runs", {"id": r["id"]}, status="ended")
    release(u, a, r["id"])
    for j in u.rows("jobs", run_id=r["id"]):
        if j["status"] in {"pending", "retry_wait", "blocked", "paused"}:
            u.change("jobs", {"id": j["id"]}, status="cancelled")
        for c in u.rows("pc_commands", job_id=j["id"]):
            if c["status"] in {"pending", "claimed"}:
                u.change(
                    "pc_commands",
                    {"id": c["id"]},
                    status="cancelled",
                    claim_token_digest=None,
                )
    return get_run(u, a, b, p, q, app)


def job_dto(row: dict) -> dict:
    return dto("Job", row, error=row["error_info"])


def get_job(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    return job_dto(u.owner("jobs", p["job_id"], a))


def list_jobs(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    run_access(u, p["run_id"], a)
    return page([job_dto(r) for r in u.rows("jobs", run_id=p["run_id"])], q)


def retry_job(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> tuple[dict, str | None]:
    j = u.owner("jobs", p["job_id"], a, lock=True)
    from app.modules.document.tracking import reauthorized

    scope_reauthorized = reauthorized(u, j)
    explicit_limit_retry = j["kind"] in {"generate_report", "check_report"} and j[
        "error_code"
    ] in {"AI_COST_LIMIT", "AI_INPUT_LIMIT"}
    require(
        j["status"] in {"failed", "blocked"}
        and j["error_info"]
        and (
            j["error_info"].get("retryable")
            or scope_reauthorized
            or explicit_limit_retry
        ),
        "JOB_NOT_RETRYABLE",
    )
    retry_input_id = None
    if j["run_id"]:
        run = u.owner("workflow_runs", j["run_id"], a, lock=True)
        require(run["status"] not in {"ended", "approved"}, "JOB_NOT_RETRYABLE")
        if (
            j["kind"] in {"generate_report", "check_report"}
            and run["status"] == "blocked"
        ):
            stage = "generation" if j["kind"] == "generate_report" else "check"
            require(run["blocked_stage"] == stage, "JOB_NOT_RETRYABLE")
            initial_job = (
                j["kind"] == "check_report"
                and not j["input_ref"].get("edit_session_id")
                and not j["input_ref"].get("section_ids")
            )
            require(j["kind"] != "check_report" or initial_job, "JOB_NOT_RETRYABLE")
            u.change(
                "workflow_runs",
                {"id": run["id"]},
                status="generating" if j["kind"] == "generate_report" else "checking",
                blocked_stage=None,
            )
        if j["kind"] == "collect_document" and j["input_ref"].get("discover"):
            u.change(
                "workflow_runs",
                {"id": run["id"]},
                status="collecting",
                blocked_stage=None,
            )
        elif j["kind"] in {"extract_document", "collect_document"}:
            retry_input_id = j["target_id"]
    requeue_job(u, j)
    return get_job(u, a, b, p, q, app), retry_input_id


def requeue_job(u: UnitOfWork, j: dict) -> None:
    u.change(
        "jobs",
        {"id": j["id"]},
        status="pending",
        attempt_count=0,
        recovery_round=j["recovery_round"] + 1,
        next_attempt_at=u.timestamp,
        next_dispatch_at=u.timestamp,
        error_info=None,
        error_code=None,
    )


def schedule_dto(r: dict) -> dict:
    return {
        "id": r["id"],
        "schedule_version": r["schedule_version"],
        "config": {
            "frequency": r["frequency"],
            "timezone": r["timezone"],
            "period_rule": r["period_rule"],
            "enabled": r["enabled"],
            "defaults": r["settings_ref"],
            **r["local_rule"],
        },
    }


def schedule_values(b: dict) -> dict:
    tz(b["timezone"])
    from datetime import time

    require(b["frequency"] != "weekly" or "weekday" in b, "VALIDATION_ERROR", 422)
    require(b["frequency"] != "monthly" or "month_day" in b, "VALIDATION_ERROR", 422)
    try:
        time.fromisoformat(b["local_time"])
    except ValueError:
        raise AppError("VALIDATION_ERROR", 422) from None
    return {
        "frequency": b["frequency"],
        "timezone": b["timezone"],
        "period_rule": b["period_rule"],
        "enabled": b["enabled"],
        "settings_ref": b["defaults"],
        "local_rule": {
            k: b[k] for k in ("local_time", "weekday", "month_day") if k in b
        },
    }


def save_schedule_version(u: UnitOfWork, row: dict) -> None:
    from app.modules.settings.service import record_schedule_version

    record_schedule_version(
        u,
        row["owner_id"],
        row["id"],
        row["schedule_version"],
        schedule_dto(row)["config"],
    )


def create_schedule(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    row = u.add("schedules", owner_id=a, schedule_version=1, **schedule_values(b))
    save_schedule_version(u, row)
    return schedule_dto(row)


def update_schedule(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    u.owner("schedules", p["schedule_id"], a)
    u.get("users", a, lock=True)
    r = u.owner("schedules", p["schedule_id"], a, lock=True)
    require(
        r["schedule_version"] == b["expected_schedule_version"],
        "SCHEDULE_VERSION_CONFLICT",
    )
    save_schedule_version(u, r)
    register_occurrences(u, owner_id=a)
    u.change(
        "schedules",
        {"id": r["id"]},
        schedule_version=r["schedule_version"] + 1,
        **schedule_values(b["config"]),
    )
    row = u.get("schedules", r["id"])
    save_schedule_version(u, row)
    return schedule_dto(row)


def list_schedules(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return page([schedule_dto(r) for r in u.rows("schedules", owner_id=a)], q)


def occurrence_dto(u: UnitOfWork, r: dict) -> dict:
    w = u.one("workflows", occurrence_id=r["id"])
    return dto("Occurrence", r, workflow_id=w["id"] if w else None)


def list_occurrences(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    u.owner("schedules", p["schedule_id"], a)
    return page(
        [
            occurrence_dto(u, r)
            for r in u.rows("schedule_occurrences", schedule_id=p["schedule_id"])
        ],
        q,
    )


def cancel_occurrence(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    r = u.get("schedule_occurrences", p["occurrence_id"], lock=True)
    u.owner("schedules", r["schedule_id"], a)
    require(r["status"] in {"scheduled", "queued"})
    u.change("schedule_occurrences", {"id": r["id"]}, status="cancelled")
    return occurrence_dto(u, u.get("schedule_occurrences", r["id"]))


OPERATIONS = {
    "startWorkflow": start,
    "getWorkflow": get_workflow,
    "listWorkflows": list_workflows,
    "getRun": get_run,
    "listRuns": list_runs,
    "getJob": get_job,
    "listRunJobs": list_jobs,
    "createSchedule": create_schedule,
    "updateSchedule": update_schedule,
    "listSchedules": list_schedules,
    "listOccurrences": list_occurrences,
    "cancelOccurrence": cancel_occurrence,
}


def register_occurrences(u: UnitOfWork, *, owner_id: str | None = None) -> None:
    """현지 일자별 예정 회차를 등록한다. 설정 변경 직전에도 사용한다."""
    from calendar import monthrange
    from datetime import datetime, time, timezone

    from app.platform.database.store import utc

    def due_dates(s: dict, day: date) -> bool:
        rule = s["local_rule"]
        freq = s["frequency"]
        if freq == "weekly":
            return day.weekday() == rule.get("weekday", 0)
        if freq == "monthly":
            return day.day == min(
                rule.get("month_day", 1), monthrange(day.year, day.month)[1]
            )
        return True

    def instant(s: dict, day: date) -> datetime:
        zone = tz(s["timezone"])
        wall = datetime.combine(day, time.fromisoformat(s["local_rule"]["local_time"]))
        # DST 중복은 fold=0, 누락은 다음 최초 유효 현지 분.
        for _ in range(24 * 60 + 1):
            local = wall.replace(tzinfo=zone, fold=0)
            instant = local.astimezone(timezone.utc)
            if instant.astimezone(zone).replace(tzinfo=None) == wall:
                return instant
            wall += timedelta(minutes=1)
        raise AppError("VALIDATION_ERROR", 422, "현지 예약 시각을 계산할 수 없습니다.")

    def previous(s: dict, day: date) -> datetime:
        day -= timedelta(days=1)
        while not due_dates(s, day):
            day -= timedelta(days=1)
        return instant(s, day)

    candidates = u.rows(
        "schedules", enabled=True, **({"owner_id": owner_id} if owner_id else {})
    )
    u.lock_users(*(candidate["owner_id"] for candidate in candidates))
    schedules = [
        u.get("schedules", candidate["id"], lock=True) for candidate in candidates
    ]
    seq = queue_sequence(u) - 1
    for s in schedules:
        owner = u.get("users", s["owner_id"], lock=True)
        if not s["enabled"]:
            continue
        if owner["status"] != "active":
            continue
        existing_times = sorted(
            row["scheduled_at"]
            for row in u.rows("schedule_occurrences", schedule_id=s["id"], live=False)
        )
        existing_index = 0
        previous_occurrence = None
        day = utc(s["updated_at"]).astimezone(tz(s["timezone"])).date()
        last = u.timestamp.astimezone(tz(s["timezone"])).date()
        # 90일 이전 실행 데이터는 만료 정책상 신규 생성하지 않는다.
        day = max(day, last - timedelta(days=90))
        while day <= last:
            if due_dates(s, day):
                when = instant(s, day)
                while (
                    existing_index < len(existing_times)
                    and existing_times[existing_index] < when
                ):
                    previous_occurrence = existing_times[existing_index]
                    existing_index += 1
                exists = (
                    existing_index < len(existing_times)
                    and existing_times[existing_index] == when
                )
                if exists:
                    previous_occurrence = when
                    existing_index += 1
                elif utc(
                    s["updated_at"]
                ) <= when <= u.timestamp and when > u.timestamp - timedelta(days=90):
                    seq += 1
                    period_start = previous_occurrence or previous(s, day)
                    period_end = when
                    rule = s["period_rule"]
                    if isinstance(rule.get("days"), int) and 0 < rule["days"] <= 90:
                        period_start = when - timedelta(days=rule["days"])
                    u.add(
                        "schedule_occurrences",
                        schedule_id=s["id"],
                        scheduled_at=when,
                        timezone=s["timezone"],
                        period_start=period_start,
                        period_end=period_end,
                        registration_order=seq,
                        status="queued",
                        schedule_version=s["schedule_version"],
                    )
                    previous_occurrence = when
                    u.bump(s["owner_id"])
            day += timedelta(days=1)
    return


def activate_occurrences(
    u: UnitOfWork,
    app: Runtime,
    activate_edit: Callable[[UnitOfWork, dict], bool],
    generate: Callable[[UnitOfWork, str, Runtime], None],
    input_recovery: Callable[[UnitOfWork, str, str, str], None],
) -> None:
    from app.modules.workflow.pc import begin_collection

    for o in sorted(
        u.rows("schedule_occurrences", status="queued"),
        key=lambda x: (x["scheduled_at"], x["registration_order"]),
    ):
        s = u.one("schedules", id=o["schedule_id"])
        if not s:
            continue
        a = s["owner_id"]
        u.get("users", a, lock=True)
        if s["schedule_version"] != o["schedule_version"]:
            histories = [
                x["change_summary"]["config"]
                for x in u.rows(
                    "settings_change_records",
                    user_id=a,
                    affected_id=s["id"],
                    kind="schedule_version",
                )
                if x["change_summary"].get("schedule_version") == o["schedule_version"]
            ]
            if not histories:
                continue
            defaults = histories[0]["defaults"]
        else:
            defaults = s["settings_ref"]
        if u.one("active_slots", owner_id=a):
            continue
        waiting = waiting_runs(u, a)
        if waiting and (waiting[0]["queue_at"], waiting[0]["queue_order"]) < (
            o["scheduled_at"],
            o["registration_order"],
        ):
            if activate_edit(u, waiting[0]):
                continue
        template = u.one(
            "report_templates", id=defaults.get("template_id"), enabled=True
        )
        if not template:
            continue
        w = u.add(
            "workflows",
            owner_id=a,
            start_key=f"occurrence:{o['id']}",
            occurrence_id=o["id"],
        )
        modes = defaults["input_modes"]
        source_ids = defaults["input_source_ids"]
        snapshot = {
            **defaults,
            "input_modes": modes,
            "source_ids": source_ids,
            "template_id": template["id"],
        }
        run = u.add(
            "workflow_runs",
            workflow_id=w["id"],
            owner_id=a,
            kind="initial",
            status="collecting",
            template_id=template["id"],
            settings_snapshot=snapshot,
            period_start=o["period_start"],
            period_end=o["period_end"],
            state_version=1,
        )
        acquire(u, a, run["id"])
        u.change(
            "schedule_occurrences",
            {"id": o["id"]},
            status="started",
            started_at=u.timestamp,
        )
        valid_sources = [
            u.one("sources", id=x, user_id=a, status="active", purpose="input")
            for x in source_ids
        ]
        if "automatic" in modes and all(valid_sources):
            begin_collection(u, run)
            u.change(
                "workflow_runs",
                {"id": run["id"]},
                input_selection_closed_at=u.timestamp,
                selection_finalized_at=None,
            )
            generate(u, run["id"], app)
        else:
            u.change(
                "workflow_runs",
                {"id": run["id"]},
                status="blocked",
                blocked_stage="input_collection",
            )
            input_recovery(u, a, w["id"], run["id"])
        u.bump(a)
    for run in sorted(
        u.rows("workflow_runs", status="waiting_slot"),
        key=lambda r: (r["queue_at"], r["queue_order"]),
    ):
        queued = queued_occurrences(u, run["owner_id"])
        if queued and (queued[0]["scheduled_at"], queued[0]["registration_order"]) < (
            run["queue_at"],
            run["queue_order"],
        ):
            continue
        activate_edit(u, run)


def complete_local_reconciliation(u: UnitOfWork, job: dict) -> None:
    require(job["status"] == "unknown")
    u.change(
        "jobs",
        {"id": job["id"]},
        status="succeeded",
        result_ref=job["target_id"],
        error_code=None,
        error_info=None,
    )
