from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Callable

from app.core.contracts import digest, dto, page
from app.core.exceptions import AppError, require
from app.modules.auth import user_by_id
from app.modules.settings import (
    owned_source,
    public_template_schema,
    record_schedule_version,
    schedule_defaults_for_version,
    settings,
    source_for_user,
    template_if_enabled,
    time_value,
    tz,
)
from app.modules.workflow.repository import load_ai_usage_totals
from app.platform.database.store import UnitOfWork


def service_ai_usage(
    u: UnitOfWork,
    user_id: str,
    period_start: datetime,
    period_end: datetime,
    as_of: datetime,
) -> dict:
    """서비스 운영 화면에 공개할 개인 AI 사용량을 집계한다."""
    totals = load_ai_usage_totals(u, user_id, period_start, period_end, as_of)
    return {
        "coverage": "partial" if totals.unattributed_attempt_count else "complete",
        "ai": {
            "confirmed_input_tokens": totals.input_tokens,
            "confirmed_output_tokens": totals.output_tokens,
            "confirmed_cost_microusd": totals.confirmed_cost_microusd,
            "reserved_cost_microusd": totals.reserved_cost_microusd,
            "unknown_attempt_count": totals.unknown_attempt_count,
        },
    }


if TYPE_CHECKING:
    from app.bootstrap import Runtime


def acquire(u: UnitOfWork, actor: str, run_id: str) -> None:
    user_by_id(u, actor, lock=True)
    require(not u.one("active_slots", owner_id=actor), "ACTIVE_SLOT_BUSY")
    u.add("active_slots", owner_id=actor, run_id=run_id, acquired_at=u.timestamp)


def release(u: UnitOfWork, actor: str, run_id: str) -> None:
    user_by_id(u, actor, lock=True)
    u.remove("active_slots", owner_id=actor, run_id=run_id)


def access(
    u: UnitOfWork,
    workflow_id: str,
    actor: str,
    write: bool = False,
    *,
    reviewer_assigned: bool = False,
) -> dict:
    row = u.get("workflows", workflow_id)
    require(
        user_by_id(u, row["owner_id"])["status"] == "active",
        "RESOURCE_NOT_FOUND",
        404,
    )
    if row["owner_id"] != actor:
        require(
            not write and reviewer_assigned,
            "RESOURCE_NOT_FOUND",
            404,
        )
    return row


def run_access(
    u: UnitOfWork,
    run_id: str,
    actor: str,
    write: bool = False,
    *,
    reviewer_assigned: bool = False,
) -> dict:
    row = u.get("workflow_runs", run_id, lock=write)
    if row["owner_id"] != actor:
        access(
            u,
            row["workflow_id"],
            actor,
            write,
            reviewer_assigned=reviewer_assigned,
        )
    require(
        user_by_id(u, row["owner_id"])["status"] == "active",
        "RESOURCE_NOT_FOUND",
        404,
    )
    return row


def backup_restore_context(u: UnitOfWork, workflow_id: str) -> dict | None:
    """백업 복원이 접근할 workflow를 기존 잠금 규칙으로 읽는다."""
    return u.one("workflows", id=workflow_id, lock=True, live=False)


def active_run_for_owner(u: UnitOfWork, actor: str) -> dict | None:
    """사용자의 활성 슬롯과 연결된 실행을 반환한다."""
    slot = u.one("active_slots", owner_id=actor)
    if not slot:
        return None
    return u.get("workflow_runs", slot["run_id"])


def run_period(u: UnitOfWork, run_id: str) -> tuple[datetime, datetime] | None:
    """보고서 보관에 필요한 실행 기간을 반환한다."""
    run = u.one("workflow_runs", id=run_id)
    if run is None:
        return None
    return run["period_start"], run["period_end"]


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


def run_dto(u: UnitOfWork, row: dict, *, input_ready: bool) -> dict:
    return dto(
        "Run",
        row,
        slot_held=bool(u.one("active_slots", run_id=row["id"])),
        input_modes=row["settings_snapshot"].get("input_modes", ["direct"]),
        input_ready=input_ready,
    )


def workflow_dto(
    u: UnitOfWork, row: dict, *, latest_report_id: str | None = None
) -> dict:
    slot = u.one("active_slots", owner_id=row["owner_id"])
    active = u.one("workflow_runs", id=slot["run_id"]) if slot else None
    run_id = active["id"] if active and active["workflow_id"] == row["id"] else None
    return dto(
        "Workflow",
        row,
        active_run_id=run_id,
        latest_report_id=latest_report_id,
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


def invalidate_user_jobs(u: UnitOfWork, owner_id: str) -> None:
    """계정 접근 차단 시 해당 사용자 소유 Job의 실행권을 무효화한다."""
    for job in u.rows("jobs", owner_id=owner_id, lock=True):
        invalidate_job(u, job)


def job_by_id(u: UnitOfWork, job_id: str, *, lock: bool = False) -> dict | None:
    return u.get("jobs", job_id, lock=lock)


def owned_job(u: UnitOfWork, job_id: str, owner_id: str, *, lock: bool = False) -> dict:
    """소유 작업을 확인하고 필요하면 기존 실행권 잠금을 획득한다."""
    return u.owner("jobs", job_id, owner_id, lock=lock)


def job_attempt_for_lease(u: UnitOfWork, job_id: str, lease_epoch: int) -> dict | None:
    """작업의 지정된 실행권에 연결된 시도를 조회한다."""
    return u.one("job_attempts", job_id=job_id, lease_epoch=lease_epoch)


def pc_commands_for_owner(u: UnitOfWork, owner_id: str) -> list[dict]:
    return u.rows("pc_commands", owner_id=owner_id)


def owned_pc_command(u: UnitOfWork, command_id: str, owner_id: str) -> dict:
    """사용자 소유 PC 명령을 반환한다."""
    return u.owner("pc_commands", command_id, owner_id)


def pc_commands_for_job(
    u: UnitOfWork,
    job_id: str,
    *,
    action: str | None = None,
    status: str | None = None,
    command_key: str | None = None,
    live: bool = True,
) -> list[dict]:
    """Job에 연결된 PC 명령을 조건별로 반환한다."""
    filters = {"job_id": job_id}
    if action is not None:
        filters["action"] = action
    if status is not None:
        filters["status"] = status
    if command_key is not None:
        filters["command_key"] = command_key
    return u.rows("pc_commands", live=live, **filters)


def update_job_input_ref(u: UnitOfWork, job: dict, values: dict) -> None:
    u.change("jobs", {"id": job["id"]}, input_ref={**job["input_ref"], **values})


def set_job_error_info(u: UnitOfWork, job_id: str, info: dict) -> None:
    u.change("jobs", {"id": job_id}, error_info=info)


def mark_tracking_reauthorized(u: UnitOfWork, job: dict) -> None:
    update_job_input_ref(
        u,
        job,
        {"tracking_reauthorized_epoch": job["lease_epoch"]},
    )


def target_jobs(
    u: UnitOfWork,
    target_id: str,
    *,
    live: bool = False,
    lock: bool = False,
    kind: str | None = None,
    status: str | None = None,
    error_code: str | None = None,
    owner_id: str | None = None,
) -> list[dict]:
    """업무 대상에 연결된 Job을 workflow 소유 데이터에서 조회한다."""
    filters = {"target_id": target_id}
    if kind is not None:
        filters["kind"] = kind
    if status is not None:
        filters["status"] = status
    if error_code is not None:
        filters["error_code"] = error_code
    if owner_id is not None:
        filters["owner_id"] = owner_id
    return u.rows("jobs", live=live, lock=lock, **filters)


def job_attempts_for_jobs(
    u: UnitOfWork, job_ids: set[str], *, live: bool = True
) -> list[dict]:
    """선택된 실행의 시도 기록을 반환한다."""
    if not job_ids:
        return []
    return [
        attempt
        for job_id in job_ids
        for attempt in u.rows("job_attempts", job_id=job_id, live=live)
    ]


def run_jobs(u: UnitOfWork, run_id: str, *, lock: bool = False) -> list[dict]:
    """실행에 속한 Job을 workflow 소유 데이터에서 조회한다."""
    return u.rows("jobs", run_id=run_id, lock=lock)


def run_by_id(u: UnitOfWork, run_id: str, *, lock: bool = False) -> dict:
    """실행 상태를 workflow 모듈에서 조회한다."""
    return u.get("workflow_runs", run_id, lock=lock)


def owned_run(u: UnitOfWork, run_id: str, owner_id: str, *, lock: bool = False) -> dict:
    """소유 실행을 확인하고 필요하면 잠근다."""
    return u.owner("workflow_runs", run_id, owner_id, lock=lock)


def run_if_exists(u: UnitOfWork, run_id: str) -> dict | None:
    return u.one("workflow_runs", id=run_id)


def workflow_by_id(u: UnitOfWork, workflow_id: str) -> dict:
    """업무 흐름 원본 행을 조회한다."""
    return u.get("workflows", workflow_id)


def active_slot_for_owner(u: UnitOfWork, owner_id: str) -> dict | None:
    """사용자의 활성 업무 슬롯을 조회한다."""
    return u.one("active_slots", owner_id=owner_id)


def active_slot_for_run(u: UnitOfWork, owner_id: str, run_id: str) -> dict | None:
    """사용자와 실행에 연결된 활성 슬롯을 조회한다."""
    return u.one("active_slots", owner_id=owner_id, run_id=run_id)


def workflows_for_owner(u: UnitOfWork, owner_id: str) -> list[dict]:
    return u.rows("workflows", owner_id=owner_id)


def runs_for_workflow(u: UnitOfWork, workflow_id: str) -> list[dict]:
    return u.rows("workflow_runs", workflow_id=workflow_id)


def register_frozen_generation(
    u: UnitOfWork,
    r: dict,
    inputs: list[dict],
    template: dict,
    frozen_inputs: list[dict],
    app: Runtime,
) -> None:
    from app.core.generation_prompt import CURRENT_GENERATION_PROMPT_VERSION

    snapshot = {
        "input_ids": [i["id"] for i in inputs],
        "inputs": frozen_inputs,
        "template_id": template["id"],
        "template_version": template["version"],
        "template_digest": digest(public_template_schema(template["schema"])),
        "generation_model": app.config.generation_model,
        "review_model": app.config.review_model,
        "prompt_version": CURRENT_GENERATION_PROMPT_VERSION,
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


def _occurrence_defaults(
    u: UnitOfWork, schedule: dict, occurrence: dict
) -> dict | None:
    if occurrence["template_override_missing"]:
        return None
    if schedule["schedule_version"] == occurrence["schedule_version"]:
        defaults = schedule["settings_ref"]
    else:
        defaults = schedule_defaults_for_version(
            u, schedule["owner_id"], schedule["id"], occurrence["schedule_version"]
        )
    if defaults is not None and occurrence["template_override_id"] is not None:
        return {**defaults, "template_id": occurrence["template_override_id"]}
    return defaults


def eligible_queued_occurrences(u: UnitOfWork, owner: str) -> list[dict]:
    """실행할 수 없는 회차는 보존하되 다른 슬롯 사용을 막지 않는다."""
    schedules = {s["id"]: s for s in u.rows("schedules", owner_id=owner)}
    version_defaults = {}
    available_templates = {}
    eligible = []
    for occurrence in u.rows("schedule_occurrences", status="queued"):
        schedule = schedules.get(occurrence["schedule_id"])
        if not schedule:
            continue
        version = (
            schedule["id"],
            occurrence["schedule_version"],
            occurrence["template_override_id"],
            occurrence["template_override_missing"],
        )
        if version not in version_defaults:
            version_defaults[version] = _occurrence_defaults(u, schedule, occurrence)
        defaults = version_defaults[version]
        if defaults is None:
            continue
        template_id = defaults.get("template_id")
        if template_id not in available_templates:
            available_templates[template_id] = (
                template_if_enabled(u, template_id, owner) is not None
            )
        if available_templates[template_id]:
            eligible.append(occurrence)
    return sorted(eligible, key=lambda o: (o["scheduled_at"], o["registration_order"]))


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
            not waiting_runs(u, actor) and not eligible_queued_occurrences(u, actor),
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
    user_by_id(u, owner, lock=True)
    waiting = bool(
        u.one("active_slots", owner_id=owner)
        or waiting_runs(u, owner)
        or eligible_queued_occurrences(u, owner)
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


def activate_waiting_edit(
    u: UnitOfWork,
    run: dict,
    waiting_edit_for_run: Callable[[UnitOfWork, str], dict | None],
) -> str | bool:
    user_by_id(u, run["owner_id"], lock=True)
    if u.one("active_slots", owner_id=run["owner_id"]):
        return False
    edit = waiting_edit_for_run(u, run["id"])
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
    user_by_id(u, a, lock=True)
    require(not u.one("active_slots", owner_id=a), "ACTIVE_SLOT_BUSY")
    require(
        not waiting_runs(u, a) and not eligible_queued_occurrences(u, a),
        "ACTIVE_SLOT_BUSY",
    )
    template = template_if_enabled(u, b["template_id"], a)
    require(template is not None, "RESOURCE_NOT_FOUND", 404)
    for sid in b["source_ids"]:
        source = owned_source(u, a, sid)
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
    return {"workflow": w, "run": r}


def end_run(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    user_by_id(u, a, lock=True)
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
    return u.get("workflow_runs", r["id"])


def job_dto(row: dict, *, legacy_backup_retryable: bool = False) -> dict:
    error_code = row["error_code"]
    error = row["error_info"]
    if legacy_backup_retryable and error:
        error = {**error, "retryable": True}
    if row["status"] == "unknown":
        error_code = error_code or (error or {}).get("code") or "RESULT_UNKNOWN"
        if not error or error.get("code") != error_code:
            error = {
                **(
                    error
                    or AppError(
                        error_code,
                        409,
                        "외부 결과가 불명확합니다.",
                        stage="storage",
                        external_result="unknown",
                    ).info
                ),
                "code": error_code,
            }
            if not error.get("message"):
                error["message"] = "외부 결과가 불명확합니다."
    return dto("Job", row, error_code=error_code, error=error)


def get_job(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    legacy_storage_preflight: bool = False,
) -> dict:
    row = u.owner("jobs", p["job_id"], a)
    return job_dto(
        row,
        legacy_backup_retryable=_legacy_backup_retryable(
            u,
            row,
            legacy_storage_preflight=legacy_storage_preflight,
        ),
    )


def _legacy_backup_retryable(
    u: UnitOfWork,
    job: dict,
    *,
    legacy_storage_preflight: bool,
) -> bool:
    """확인된 저장 미시작 과거 오류만 재시도 가능하다고 판정한다."""
    if not (
        legacy_storage_preflight
        and job["kind"] == "store_backup"
        and job["status"] == "failed"
        and job["error_code"] == "INTEGRATION_UNAVAILABLE"
        and job["error_info"]
        and job["error_info"].get("retryable") is False
        and job["error_info"].get("external_result") == "not_applicable"
        and job["error_info"].get("message")
        == "별도 백업 서명 KMS 키 ARN을 설정하세요."
    ):
        return False

    attempts = u.rows("job_attempts", job_id=job["id"], live=False)
    return (
        bool(attempts)
        and any(attempt["lease_epoch"] == job["lease_epoch"] for attempt in attempts)
        and all(
            attempt["effect_started_at"] is None
            and not attempt["provider_result_ref"]
            and attempt["outcome"] == "failed"
            for attempt in attempts
        )
        and not pc_commands_for_job(u, job["id"], action="write", live=False)
    )


def list_jobs(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assigned: bool = False,
) -> dict:
    run_access(u, p["run_id"], a, reviewer_assigned=reviewer_assigned)
    return page([job_dto(r) for r in u.rows("jobs", run_id=p["run_id"])], q)


def retry_job(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    scope_reauthorized: bool = False,
    legacy_storage_preflight: bool = False,
) -> tuple[dict, str | None]:
    j = u.owner("jobs", p["job_id"], a, lock=True)
    explicit_limit_retry = j["kind"] in {"generate_report", "check_report"} and j[
        "error_code"
    ] in {"AI_COST_LIMIT", "AI_INPUT_LIMIT"}
    legacy_backup_retry = _legacy_backup_retryable(
        u,
        j,
        legacy_storage_preflight=legacy_storage_preflight,
    )
    require(
        j["status"] in {"failed", "blocked"}
        and j["error_info"]
        and (
            j["error_info"].get("retryable")
            or scope_reauthorized
            or explicit_limit_retry
            or legacy_backup_retry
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


def schedule_values(u: UnitOfWork, owner_id: str, b: dict) -> dict:
    tz(b["timezone"])
    from datetime import time

    require(b["frequency"] != "weekly" or "weekday" in b, "VALIDATION_ERROR", 422)
    require(b["frequency"] != "monthly" or "month_day" in b, "VALIDATION_ERROR", 422)
    template_id = b["defaults"].get("template_id")
    require(
        not template_id or template_if_enabled(u, template_id, owner_id) is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )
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
    row = u.add("schedules", owner_id=a, schedule_version=1, **schedule_values(u, a, b))
    save_schedule_version(u, row)
    return schedule_dto(row)


def update_schedule(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    u.owner("schedules", p["schedule_id"], a)
    user_by_id(u, a, lock=True)
    r = u.owner("schedules", p["schedule_id"], a, lock=True)
    require(
        r["schedule_version"] == b["expected_schedule_version"],
        "SCHEDULE_VERSION_CONFLICT",
    )
    values = schedule_values(u, a, b["config"])
    selected_template = b["config"]["defaults"].get("template_id")
    if b.get("apply_template_to_pending", False):
        require(bool(selected_template), "VALIDATION_ERROR", 422)
    save_schedule_version(u, r)
    register_occurrences(u, owner_id=a)
    u.change(
        "schedules",
        {"id": r["id"]},
        schedule_version=r["schedule_version"] + 1,
        **values,
    )
    if b.get("apply_template_to_pending", False):
        for occurrence in u.rows(
            "schedule_occurrences", schedule_id=r["id"], lock=True
        ):
            if occurrence["status"] in {"scheduled", "queued"}:
                u.change(
                    "schedule_occurrences",
                    {"id": occurrence["id"]},
                    template_override_id=selected_template,
                    template_override_missing=False,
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
    needs_template = False
    if r["status"] in {"scheduled", "queued"}:
        schedule = u.one("schedules", id=r["schedule_id"])
        defaults = _occurrence_defaults(u, schedule, r) if schedule else None
        needs_template = not (
            defaults
            and template_if_enabled(
                u, defaults.get("template_id"), schedule["owner_id"]
            )
        )
    return dto(
        "Occurrence",
        r,
        workflow_id=w["id"] if w else None,
        template_action_required=needs_template,
    )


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
    "createSchedule": create_schedule,
    "updateSchedule": update_schedule,
    "listSchedules": list_schedules,
    "listOccurrences": list_occurrences,
    "cancelOccurrence": cancel_occurrence,
}


def schedule_occurrences_for_schedule(
    u: UnitOfWork, schedule_id: str, *, live: bool = False
) -> list[dict]:
    """예약 삭제 범위 계산을 위한 연결 회차를 반환한다."""
    return u.rows("schedule_occurrences", schedule_id=schedule_id, live=live)


def invalidate_template_overrides(u: UnitOfWork, template_id: str) -> None:
    """삭제될 양식의 대기 회차가 이전 양식으로 되돌아가지 않도록 표시한다."""
    for occurrence in u.rows(
        "schedule_occurrences", template_override_id=template_id, live=False, lock=True
    ):
        if occurrence["status"] in {"scheduled", "queued"}:
            u.change(
                "schedule_occurrences",
                {"id": occurrence["id"]},
                template_override_missing=True,
            )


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
        owner = user_by_id(u, s["owner_id"], lock=True)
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
        user_by_id(u, a, lock=True)
        s = u.one("schedules", id=o["schedule_id"], lock=True)
        o = u.one("schedule_occurrences", id=o["id"], lock=True)
        if not s or not o or o["status"] != "queued":
            continue
        defaults = _occurrence_defaults(u, s, o)
        if defaults is None:
            continue
        if u.one("active_slots", owner_id=a):
            continue
        waiting = waiting_runs(u, a)
        if waiting and (waiting[0]["queue_at"], waiting[0]["queue_order"]) < (
            o["scheduled_at"],
            o["registration_order"],
        ):
            if activate_edit(u, waiting[0]):
                continue
        template = template_if_enabled(u, defaults.get("template_id"), a)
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
        valid_sources = [source_for_user(u, a, x) for x in source_ids]
        valid_sources = [
            source
            if source and source["status"] == "active" and source["purpose"] == "input"
            else None
            for source in valid_sources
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
        queued = eligible_queued_occurrences(u, run["owner_id"])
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
