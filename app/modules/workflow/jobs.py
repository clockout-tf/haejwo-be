"""Job lease, dispatch and result state transitions owned by workflow."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from random import uniform
from threading import Event, Thread
from typing import TYPE_CHECKING, Generator

from app.core.exceptions import AppError, require
from app.modules.auth import (
    active_company_authorization_matches,
    is_active_user,
    user_by_id,
    user_if_exists,
)
from app.platform.database.store import UnitOfWork, utc

if TYPE_CHECKING:
    from app.bootstrap import Runtime

EXTERNAL = {
    "send_message",
    "send_support_email",
    "generate_report",
    "check_report",
    "store_backup",
    "notify",
}
COMPANY_REGISTRATION_JOBS = {
    "analyze_template_registration",
    "validate_template_registration",
}
# (시도 최대 시간, 실행권, 갱신 간격) — 상태 전이 6.3
JOB_LIMITS = {
    **{k: (60, 60, 15) for k in ("notify", "validate_evidence", "index_document")},
    **{kind: (90, 120, 30) for kind in ("send_message", "send_support_email")},
    **{
        k: (300, 180, 45)
        for k in (
            "collect_document",
            "track_document",
            "store_backup",
            "check_backup",
            "pc_command",
            "discover_drive",
        )
    },
    **{
        k: (600, 180, 45) for k in ("extract_document", "prepare_pdf", "prepare_backup")
    },
    **{k: (210, 180, 45) for k in ("generate_report", "check_report")},
    "transcribe": (9000, 180, 45),
    "purge_data": (150, 120, 30),
}


def limits(job: dict) -> tuple[int, int, int]:
    return JOB_LIMITS.get(job["kind"], (300, 180, 45))


RECONCILE_DELAYS = (30, 120, 600)


def first_check(kind: str, now: datetime) -> datetime | None:
    return (
        now + timedelta(seconds=RECONCILE_DELAYS[0])
        if kind in {"send_message", "send_support_email", "store_backup", "notify"}
        else None
    )


def job_actor(job: dict) -> str | None:
    return job.get("actor_user_id") or job["owner_id"]


def _valid_company_assignment(u: UnitOfWork, job: dict, *, lock: bool) -> bool:
    company_id = job.get("owner_company_id")
    if company_id is None:
        return True
    actor = job_actor(job)
    company_backup = job["kind"] == "prepare_backup"
    company_registration = job["kind"] in COMPANY_REGISTRATION_JOBS
    if not active_company_authorization_matches(
        u,
        company_id,
        actor,
        job["authz_revision"],
        lock=lock,
        admin=company_backup or company_registration,
    ):
        return False
    if company_registration:
        return job["run_id"] is None
    run = u.one("workflow_runs", id=job["run_id"], owner_company_id=company_id)
    return bool(
        run
        and (company_backup or run["assignee_user_id"] == actor)
        and run["assignment_epoch"] == job["assignment_epoch"]
    )


def renew_lease(u: UnitOfWork, j: dict) -> bool:
    row = u.one("jobs", id=j["id"], lock=True)
    # 행 잠금 대기 시간은 기존 lease·attempt 기한 확인에 포함해야 한다.
    u.timestamp = u.clock()
    if (
        not row
        or row["status"] != "running"
        or row["lease_epoch"] != j["lease_epoch"]
        or row["lease_owner"] != j["lease_owner"]
        or row["lease_until"] <= u.timestamp
    ):
        return False
    att = u.one("job_attempts", id=j["attempt_id"])
    if not att or att["started_at"] + timedelta(seconds=limits(row)[0]) <= u.timestamp:
        return False
    if not is_active_user(u, job_actor(row)) or not _valid_company_assignment(
        u, row, lock=False
    ):
        return False
    u.change(
        "jobs",
        {"id": row["id"]},
        lease_until=u.timestamp + timedelta(seconds=limits(row)[1]),
    )
    return True


def ready_job_ids(u: UnitOfWork) -> list[str]:
    """실행 가능한 대기 작업의 식별자를 조회한다."""
    return [
        job["id"]
        for job in u.rows("jobs")
        if job["status"] in {"pending", "retry_wait"}
        and (not job["next_attempt_at"] or utc(job["next_attempt_at"]) <= u.timestamp)
    ]


def due_reconciliation_ids(u: UnitOfWork) -> list[str]:
    """결과 대조 예정 시각이 도래한 불명확 작업을 조회한다."""
    return [
        job["id"]
        for job in u.rows("jobs", status="unknown")
        if job["next_reconcile_at"] and job["next_reconcile_at"] <= u.timestamp
    ]


def lock_unknown_job(u: UnitOfWork, job_id: str) -> dict | None:
    """작업이 불명확 상태에 있을 때만 대조에 필요한 행 잠금을 획득한다."""
    return u.one("jobs", id=job_id, status="unknown", lock=True)


def reserve_dispatch_jobs(u: UnitOfWork) -> list[str]:
    """Bound each queue batch; first take one oldest job per owner."""
    import logging

    import sqlalchemy as sa

    from app.core.exceptions import AppError
    from app.modules.delivery import resume_warning_blocked, warning_blocked_job_ready

    jobs = u.table("jobs")
    warning_candidates = (
        sa.select(jobs)
        .where(
            jobs.c.status == "blocked",
            jobs.c.error_code == "SENSITIVE_WARNING_ACK_REQUIRED",
            jobs.c.expires_at > u.timestamp,
            sa.or_(
                jobs.c.next_dispatch_at.is_(None),
                jobs.c.next_dispatch_at <= u.timestamp,
            ),
        )
        .order_by(
            sa.func.coalesce(jobs.c.next_dispatch_at, jobs.c.created_at),
            jobs.c.created_at,
            jobs.c.id,
        )
        .limit(32)
        .with_for_update(skip_locked=True)
    )
    for row in u.connection.execute(warning_candidates).mappings():
        job = dict(row)
        for column in ("created_at", "expires_at", "next_dispatch_at"):
            if job[column] is not None:
                job[column] = utc(job[column])
        try:
            ready = warning_blocked_job_ready(u, job)
            resumed = ready and resume_warning_blocked(u, job)
        except AppError as error:
            # A broken detector must defer only this blocked item, not roll back
            # reservations for unrelated due jobs in the same poll.
            logging.getLogger("haejwo").warning(
                "warning_job_resume_deferred job_id=%s error_code=%s",
                job["id"],
                error.info["code"],
            )
            resumed = False
        if resumed:
            u.change(
                "jobs",
                {"id": job["id"]},
                status="pending",
                error_code=None,
                error_info=None,
                next_attempt_at=None,
                next_dispatch_at=None,
                dispatch_until=None,
                unknown_since=None,
                next_reconcile_at=None,
                reconcile_count=0,
            )
        else:
            u.change(
                "jobs",
                {"id": job["id"]},
                next_dispatch_at=u.timestamp + timedelta(seconds=15),
            )

    table = jobs
    due = sa.and_(
        table.c.status.in_(["pending", "retry_wait"]),
        table.c.access_state == "active",
        table.c.expires_at > u.timestamp,
        *(
            sa.or_(table.c[key].is_(None), table.c[key] <= u.timestamp)
            for key in ("next_attempt_at", "next_dispatch_at", "dispatch_until")
        ),
    )
    ids = []
    for long in (False, True):
        queue = table.c.kind.in_(["transcribe", "extract_document"])
        ranked = (
            sa.select(
                table.c.id,
                table.c.created_at,
                sa.func.row_number()
                .over(
                    partition_by=(table.c.owner_company_id, table.c.owner_id),
                    order_by=(table.c.created_at, table.c.id),
                )
                .label("turn"),
            )
            .where(due, queue if long else ~queue)
            .subquery()
        )
        candidates = (
            sa.select(ranked.c.id)
            .order_by(ranked.c.turn, ranked.c.created_at, ranked.c.id)
            .limit(32)
        )
        rows = (
            u.connection.execute(
                sa.select(table.c.id)
                .where(table.c.id.in_(candidates), due)
                .order_by(table.c.id)
                .with_for_update(skip_locked=True)
            )
            .scalars()
            .all()
        )
        for job_id in rows:
            u.change(
                "jobs",
                {"id": job_id},
                dispatch_until=u.timestamp + timedelta(seconds=15),
            )
        ids.extend(rows)
    return ids


def mark_job_published(u: UnitOfWork, job_id: str) -> None:
    row = u.one("jobs", id=job_id, lock=True)
    if row:
        u.change(
            "jobs",
            {"id": job_id},
            last_published_at=u.timestamp,
            next_dispatch_at=u.timestamp + timedelta(seconds=30),
            dispatch_until=None,
        )


def _blocks_ai_job(u: UnitOfWork, current: dict, other: dict) -> bool:
    """종료한 별도 업무의 불명확 결과는 보존하되 새 업무 실행은 허용한다."""
    if other["status"] == "running":
        return True
    if (
        not current["run_id"]
        or not other["run_id"]
        or current["run_id"] == other["run_id"]
        or not current["workflow_id"]
        or not other["workflow_id"]
        or current["workflow_id"] == other["workflow_id"]
    ):
        return True
    previous_run = u.one(
        "workflow_runs", id=other["run_id"], owner_id=current["owner_id"]
    )
    if (
        previous_run is None
        or previous_run["status"] != "ended"
        or previous_run["workflow_id"] != other["workflow_id"]
    ):
        return True
    if current["kind"] == "check_report":
        if not other["unknown_since"]:
            return True
        for generation in u.rows(
            "jobs", run_id=current["run_id"], kind="generate_report", status="succeeded"
        ):
            attempt = u.one(
                "job_attempts",
                job_id=generation["id"],
                lease_epoch=generation["lease_epoch"],
            )
            if (
                attempt
                and attempt["outcome"] == "succeeded"
                and utc(attempt["started_at"]) >= utc(other["unknown_since"])
            ):
                return False
        return True
    return False


def claim_job(
    u: UnitOfWork,
    job_id: str,
    worker: str,
    *,
    ai_adapter_selected: bool = False,
) -> dict | None:
    j = u.one("jobs", id=job_id)
    if not j:
        return None
    owner_id = job_actor(j)
    owner = user_if_exists(u, owner_id, lock=True)
    assignment = _valid_company_assignment(u, j, lock=True)
    j = u.one("jobs", id=job_id, lock=True)
    # 사용자나 작업 잠금을 기다린 시간은 실행권의 시작 시각이 아니다.
    u.timestamp = u.clock()
    if not j or job_actor(j) != owner_id:
        return None
    owner = user_if_exists(u, owner_id) if owner else None
    j = u.one("jobs", id=job_id)
    if (
        not j
        or j["status"] not in {"pending", "retry_wait"}
        or (j["next_attempt_at"] and utc(j["next_attempt_at"]) > u.timestamp)
    ):
        return None
    if not owner or owner["status"] != "active":
        return None
    if not assignment:
        u.change(
            "jobs",
            {"id": j["id"]},
            status="cancelled",
            next_dispatch_at=None,
            next_attempt_at=None,
            dispatch_until=None,
        )
        block_job_run(u, j["run_id"], "company_permission_changed")
        u.bump(owner_id)
        return None
    if j["kind"] in {"generate_report", "check_report"} and any(
        x["id"] != job_id
        and x["kind"] in {"generate_report", "check_report"}
        and x["status"] in {"running", "unknown"}
        and _blocks_ai_job(u, j, x)
        for x in u.rows(
            "jobs", owner_id=j["owner_id"], owner_company_id=j["owner_company_id"]
        )
    ):
        return None
    epoch = j["lease_epoch"] + 1
    attempt = j["attempt_count"] + 1
    if attempt > 3:
        return None
    u.change(
        "jobs",
        {"id": job_id},
        status="running",
        lease_owner=worker,
        lease_epoch=epoch,
        lease_until=u.timestamp + timedelta(seconds=limits(j)[1]),
        attempt_count=attempt,
        dispatch_until=None,
    )
    att = u.add(
        "job_attempts",
        job_id=job_id,
        recovery_round=j["recovery_round"],
        attempt_no=attempt,
        lease_epoch=epoch,
        started_at=u.timestamp,
        usage_user_id=j["owner_id"]
        if j["kind"] in {"generate_report", "check_report"}
        else None,
        usage_company_id=j["owner_company_id"],
        usage_actor_user_id=owner_id if j["owner_company_id"] else None,
        usage_state="not_started"
        if ai_adapter_selected and j["kind"] in {"generate_report", "check_report"}
        else None,
    )
    return {
        **u.get("jobs", job_id),
        "attempt_id": att["id"],
        "ai_adapter_selected": bool(
            ai_adapter_selected and j["kind"] in {"generate_report", "check_report"}
        ),
    }


def live_job(u: UnitOfWork, j: dict) -> dict:
    owner = user_by_id(u, job_actor(j), lock=True)
    require(_valid_company_assignment(u, j, lock=True))
    row = u.get("jobs", j["id"], lock=True)
    require(job_actor(row) == owner["id"] and owner["status"] == "active")
    require(
        row["status"] == "running"
        and row["lease_epoch"] == j["lease_epoch"]
        and row["lease_owner"] == j["lease_owner"]
        and utc(row["lease_until"]) > u.clock()
    )
    attempt = u.get("job_attempts", j["attempt_id"])
    require(
        attempt["started_at"] + timedelta(seconds=limits(row)[0]) > u.clock(),
        "JOB_TIMEOUT",
        504,
    )
    return row


def success(u: UnitOfWork, j: dict, result: dict | list | str | None) -> None:
    live_job(u, j)
    u.change(
        "jobs",
        {"id": j["id"]},
        status="succeeded",
        result_ref=result,
        lease_owner=None,
        lease_until=None,
        error_code=None,
        error_info=None,
    )
    u.change(
        "job_attempts",
        {"id": j["attempt_id"]},
        finished_at=u.timestamp,
        outcome="succeeded",
    )
    u.bump(job_actor(j))


def fail_job(u: UnitOfWork, j: dict, error: AppError) -> tuple[dict, str, dict] | None:
    u.lock_users(job_actor(j))
    row = u.one("jobs", id=j["id"], lock=True)
    if not row or row["status"] != "running" or row["lease_epoch"] != j["lease_epoch"]:
        return
    info = error.info
    unknown = info["external_result"] == "unknown"
    retry = (
        info["retryable"]
        and error.auto_retry
        and not unknown
        and row["attempt_count"] < 3
    )
    status = (
        "unknown"
        if unknown
        else "retry_wait"
        if retry
        else "blocked"
        if info["code"]
        in {
            "OAUTH_SCOPE_REQUIRED",
            "AI_PROVIDER_CONFIG_UNAVAILABLE",
            "AI_COST_LIMIT",
            "AI_INPUT_LIMIT",
            "AI_POLICY_BLOCKED",
            "COMPANY_AI_BUDGET_CONFIG_UNAVAILABLE",
            "COMPANY_AI_BUDGET_EXCEEDED",
            "SENSITIVE_WARNING_ACK_REQUIRED",
        }
        else "failed"
    )
    delay = max(
        uniform(5, 6) if row["attempt_count"] == 1 else uniform(15, 18),
        getattr(error, "retry_after_seconds", 0) or 0,
    )
    u.change(
        "jobs",
        {"id": row["id"]},
        status=status,
        lease_owner=None,
        lease_until=None,
        error_code=info["code"],
        error_info=info,
        next_attempt_at=u.timestamp + timedelta(seconds=delay) if retry else None,
        next_dispatch_at=u.timestamp + timedelta(seconds=delay) if retry else None,
        unknown_since=u.timestamp if unknown else None,
        next_reconcile_at=first_check(row["kind"], u.timestamp) if unknown else None,
        reconcile_count=0,
    )
    u.change(
        "job_attempts",
        {"id": j["attempt_id"]},
        finished_at=u.timestamp,
        outcome="unknown" if unknown else "failed",
        error_code=info["code"],
        error_info=info,
    )
    if row["kind"] in {"generate_report", "check_report"}:
        from app.modules.workflow.ai_usage import failed_usage

        failed_usage(u, j["attempt_id"])
    return row, status, info


def recover_expired_jobs(u: UnitOfWork) -> list[tuple[dict, str, dict]]:
    failures = []
    # Lock the captured owners before locking their jobs. New claims are
    # processed on the next sweep instead of acquiring an unexpected owner.
    candidates = u.rows("jobs", status="running")
    u.lock_users(*(job_actor(j) for j in candidates))
    for candidate in sorted(candidates, key=lambda row: row["id"]):
        j = u.one("jobs", id=candidate["id"], status="running", lock=True)
        if not j or job_actor(j) != job_actor(candidate):
            continue
        attempt = u.one("job_attempts", job_id=j["id"], lease_epoch=j["lease_epoch"])
        lease_live = j["lease_until"] and utc(j["lease_until"]) > u.timestamp
        within_deadline = (
            attempt
            and attempt["started_at"] + timedelta(seconds=limits(j)[0]) > u.timestamp
        )
        if lease_live and within_deadline:
            continue
        unknown = bool(attempt and attempt["effect_started_at"])
        status = (
            "unknown" if unknown else "pending" if j["attempt_count"] < 3 else "failed"
        )
        err = AppError(
            "RESULT_UNKNOWN" if unknown else "JOB_TIMEOUT",
            409 if unknown else 504,
            external_result="unknown" if unknown else "not_started",
            retryable=not unknown,
            owner="backend",
        ).info
        u.change(
            "jobs",
            {"id": j["id"]},
            status=status,
            lease_owner=None,
            lease_until=None,
            next_attempt_at=u.timestamp if status == "pending" else None,
            next_dispatch_at=u.timestamp if status == "pending" else None,
            unknown_since=u.timestamp if unknown else None,
            next_reconcile_at=first_check(j["kind"], u.timestamp) if unknown else None,
            reconcile_count=0,
            error_code=err["code"],
            error_info=err,
        )
        if attempt:
            u.change(
                "job_attempts",
                {"id": attempt["id"]},
                finished_at=u.timestamp,
                outcome="unknown" if unknown else "failed",
                error_code=err["code"],
                error_info=err,
            )
            if j["kind"] in {"generate_report", "check_report"}:
                from app.modules.workflow.ai_usage import failed_usage

                failed_usage(u, attempt["id"])
        failures.append((j, status, err))
    return failures


def record_send_start(u: UnitOfWork, attempt_id: str, members: dict) -> None:
    u.change(
        "job_attempts",
        {"id": attempt_id},
        effect_started_at=u.timestamp,
        recipient_membership_snapshot=members,
    )


def block_job_run(u: UnitOfWork, run_id: str, stage: str) -> None:
    require(
        stage
        in {"input_collection", "generation", "check", "company_permission_changed"}
    )
    run = u.one("workflow_runs", id=run_id, lock=True)
    if run and run["status"] not in {"ended", "approved", "finalized"}:
        u.change("workflow_runs", {"id": run_id}, status="blocked", blocked_stage=stage)


def schedule_reconciliation(
    u: UnitOfWork, job_id: str, next_at: datetime | None, *, count: int | None = None
) -> None:
    values = {"next_reconcile_at": next_at}
    if count is not None:
        require(0 <= count <= len(RECONCILE_DELAYS))
        values["reconcile_count"] = count
    u.change("jobs", {"id": job_id}, **values)


def _finish_reconciled_attempt(u: UnitOfWork, job: dict) -> None:
    attempt = u.one("job_attempts", job_id=job["id"], lease_epoch=job["lease_epoch"])
    require(attempt is not None)
    u.change(
        "job_attempts",
        {"id": attempt["id"]},
        outcome="succeeded",
        error_code=None,
        error_info=None,
        finished_at=u.timestamp,
    )
    u.bump(job["owner_id"])


def resume_reconciled_job(u: UnitOfWork, job: dict, status: str) -> None:
    require(status in {"pending", "failed"})
    can_continue = status == "pending"
    error = (
        None
        if can_continue
        else AppError(
            "JOB_TIMEOUT",
            504,
            stage="storage",
            retryable=True,
            external_result="confirmed_failure",
        ).info
    )
    u.change(
        "jobs",
        {"id": job["id"]},
        status=status,
        next_reconcile_at=None,
        next_attempt_at=u.timestamp if can_continue else None,
        next_dispatch_at=u.timestamp if can_continue else None,
        error_code=error["code"] if error else None,
        error_info=error,
        unknown_since=None,
        lease_owner=None,
        lease_until=None,
    )
    _finish_reconciled_attempt(u, job)


def record_reconciled_job(u: UnitOfWork, job: dict) -> None:
    u.change(
        "jobs",
        {"id": job["id"]},
        status="succeeded",
        result_ref=job["target_id"],
        next_reconcile_at=None,
        error_code=None,
        error_info=None,
    )
    _finish_reconciled_attempt(u, job)


def renew(runtime: Runtime, j: dict) -> bool:
    with runtime.engine.begin() as conn:
        return renew_lease(UnitOfWork(conn), j)


@contextmanager
def renewal(runtime: Runtime, j: dict) -> Generator[None, None, None]:
    stop = Event()

    def heartbeat():
        while not stop.wait(limits(j)[2]):
            try:
                if not renew(runtime, j):
                    return
            except Exception:
                # Failed lease renewal is checked again before storing results.
                return

    thread = Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)


def remove_membership_identity(u: UnitOfWork, actor: str) -> None:
    """Retain the delivery-time record without a withdrawn account ID."""
    for attempt in u.rows("job_attempts", live=False):
        members = attempt["recipient_membership_snapshot"]
        if isinstance(members, dict) and actor in members.values():
            u.change(
                "job_attempts",
                {"id": attempt["id"]},
                recipient_membership_snapshot={
                    key: None if value == actor else value
                    for key, value in members.items()
                },
            )
