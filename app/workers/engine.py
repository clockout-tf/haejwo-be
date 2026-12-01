from datetime import timedelta as timedelta
from typing import Any, Literal

from app.bootstrap import Runtime
from app.core.exceptions import AppError, require
from app.modules.delivery.service import prepare_send, render_send, send_snapshot
from app.modules.lifecycle.deletion import execute_purge
from app.modules.lifecycle.service import execute_prepare as backup_job
from app.modules.reminder.service import tick as reminder_tick
from app.modules.workflow.jobs import (
    EXTERNAL,
    block_job_run,
    claim_job,
    fail_job,
    limits,
    live_job,
    mark_job_published,
    record_send_start,
    recover_expired_jobs,
    renewal,
    reserve_dispatch_jobs,
    success,
)
from app.modules.workflow.jobs import JOB_LIMITS as JOB_LIMITS
from app.modules.workflow.jobs import first_check as first_check
from app.modules.workflow.jobs import renew as renew
from app.modules.workflow.jobs import renew_lease as renew_lease
from app.modules.workflow.service import (
    record_external_effect_start,
    record_external_receipt,
)
from app.platform.database.store import UnitOfWork, run_db_transaction, utc
from app.use_cases.delivery_flow import finalize_send
from app.use_cases.review_flow import finish_outputs, output_review_inputs
from app.workers.reconciliation import reconcile_due


def dispatch_options(job: dict[str, Any]) -> dict[str, Any]:
    # STT and conversion never occupy the short-effect worker pool.
    queue = "long" if job["kind"] in {"transcribe", "extract_document"} else "short"
    return {"queue": queue, "time_limit": limits(job)[0] + 5}


def ai_budget_role(job_kind: str) -> Literal["review", "generation"]:
    if job_kind == "check_report":
        return "review"
    if job_kind == "generate_report":
        return "generation"
    raise ValueError("job is not an AI report operation")


def reserve_dispatch(runtime: Runtime) -> list[str]:
    return run_db_transaction(
        runtime.engine, lambda conn: reserve_dispatch_jobs(UnitOfWork(conn))
    )


def mark_published(runtime: Runtime, job_id: str) -> None:
    return run_db_transaction(
        runtime.engine, lambda conn: mark_job_published(UnitOfWork(conn), job_id)
    )


def claim(runtime: Runtime, job_id: str, worker: str) -> dict[str, Any] | None:
    return run_db_transaction(
        runtime.engine, lambda conn: claim_job(UnitOfWork(conn), job_id, worker)
    )


def update_failure_target(
    u: UnitOfWork,
    job: dict[str, Any],
    status: str,
    info: dict[str, Any],
) -> None:
    """Coordinate target-specific failure within the caller's transaction."""
    kind = job["kind"]
    if kind == "send_message":
        from app.modules.delivery.service import record_send_failure

        record_send_failure(u, job["target_id"], status, info["code"])
    elif kind == "notify":
        from app.modules.reminder.service import record_notification_failure

        record_notification_failure(u, job["target_id"], status, info["code"])
    elif kind == "store_backup":
        from app.modules.delivery.storage_jobs import record_storage_failure

        record_storage_failure(u, job["target_id"], status, info["code"])
    elif kind == "purge_data":
        from app.modules.lifecycle.deletion import record_purge_failure

        record_purge_failure(u, job["target_id"], status)
    elif status not in {"pending", "retry_wait"}:
        if job["input_ref"].get("discover"):
            block_job_run(u, job["run_id"], "input_collection")
        elif kind in {"extract_document", "collect_document"}:
            from app.modules.document.service import record_input_failure

            record_input_failure(u, job["target_id"], info)
        elif (
            kind in {"generate_report", "check_report"}
            and job["run_id"]
            and (kind == "check_report" or not job["input_ref"].get("edit_session_id"))
        ):
            if kind == "check_report" and info["code"] in {
                "AI_COST_LIMIT",
                "AI_INPUT_LIMIT",
            }:
                from app.modules.report import service as report

                report.fail_check_for_limit(u, job, info["code"])
            if not job["input_ref"].get("edit_session_id") and not job["input_ref"].get(
                "section_ids"
            ):
                block_job_run(
                    u,
                    job["run_id"],
                    "generation" if kind == "generate_report" else "check",
                )
    u.bump(job["owner_id"])


def fail(runtime: Runtime, j: dict[str, Any], error: AppError) -> None:
    def commit_failure(conn):
        u = UnitOfWork(conn)
        failure = fail_job(
            u, j, error, use_test_adapters=runtime.config.use_test_adapters
        )
        if failure:
            update_failure_target(u, *failure)

    return run_db_transaction(runtime.engine, commit_failure)


def execute(
    runtime: Runtime,
    job_id: str,
    worker: str = "local-worker",
    parent: str | None = None,
) -> bool:
    from time import monotonic

    before_claim = monotonic()
    j = claim(runtime, job_id, worker)
    if not j:
        return False
    from app.platform.observability import correlate, traceparent

    stored = traceparent(j.get("traceparent"))
    parent = traceparent(parent)
    # A queue header is correlation only. It may not replace the originating
    # trace with an unrelated context; all authorization is DB-derived.
    if not stored or not parent or parent.split("-")[1] != stored.split("-")[1]:
        parent = stored
    with (
        correlate(j.get("request_id")),
        runtime.telemetry.span("job.execute", parent) as span,
    ):
        try:
            return _execute_claimed(runtime, j, before_claim)
        finally:
            runtime.telemetry.job_result(runtime, j, span, before_claim)


def _execute_claimed(runtime, j, before_claim):
    from time import monotonic

    from app.core import deadlines

    deadline = deadlines.start(limits(j)[0] - (monotonic() - before_claim))
    started = False
    try:
        if j["kind"] == "index_document":
            from app.modules.document.search import execute_index

            execute_index(runtime, j)
        elif j["kind"] == "track_document":
            from app.modules.document.tracking import execute as track_execute

            track_execute(runtime, j)
        elif j["kind"] == "notify":
            from app.modules.reminder.channel_jobs import execute_notify

            started = True
            execute_notify(runtime, j)
        elif j["kind"] == "store_backup":
            from app.modules.delivery.storage_jobs import execute_store

            started = True
            from app.modules.lifecycle.service import ensure_package

            execute_store(runtime, j, ensure_package)
        elif j["kind"] == "check_backup":
            from app.modules.delivery.storage_jobs import execute_check
            from app.modules.lifecycle.service import (
                ensure_package,
                record_backup_check,
            )

            execute_check(runtime, j, ensure_package, record_backup_check)
        elif j["kind"] == "send_message":
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                snapshot = send_snapshot(u, j)
            with renewal(runtime, j):
                mime = render_send(runtime.storage, snapshot)
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                integ, mime, members = prepare_send(
                    u, j, runtime, snapshot=snapshot, mime=mime
                )
                record_send_start(u, j["attempt_id"], members)
            started = True
            with renewal(runtime, j):
                provider = runtime.adapters.send(integ, j["target_id"], mime)
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                record_external_receipt(u, j["attempt_id"], provider)
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                result = finalize_send(u, j, runtime, provider, members)
                success(u, j, result)
        elif j["kind"] in {
            "generate_report",
            "check_report",
            "transcribe",
            "extract_document",
            "collect_document",
        }:
            from app.workers.processing import finish_call, perform_call, prepare_call

            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                prepared = prepare_call(u, j, runtime)
                if (
                    j["kind"] in {"generate_report", "check_report"}
                    and not runtime.config.use_test_adapters
                ):
                    from app.core.ai_budget import estimate_request
                    from app.modules.workflow.ai_usage import reserve

                    llm = runtime.adapters.llm
                    budget_role = ai_budget_role(j["kind"])
                    args = (
                        llm.generation_args(prepared["sources"], prepared["template"])
                        if j["kind"] == "generate_report"
                        else llm.review_args(prepared["body"], prepared["sources"])
                    )
                    reserve(
                        u,
                        j,
                        *estimate_request(runtime.config, *args, role=budget_role),
                    )
                if j["kind"] in EXTERNAL:
                    record_external_effect_start(u, j["attempt_id"])
            started = j["kind"] in EXTERNAL
            with renewal(runtime, j):
                result = perform_call(j, prepared, runtime)
            if (
                j["kind"] in {"generate_report", "check_report"}
                and not runtime.config.use_test_adapters
            ):
                from app.core.adapters import AIResponse
                from app.modules.workflow.ai_usage import record_usage

                require(isinstance(result, AIResponse), "INVALID_CONTENT", 422)
                with runtime.engine.begin() as conn:
                    u = UnitOfWork(conn)
                    live_job(u, j)
                    within_estimate = record_usage(
                        u,
                        j,
                        result.input_tokens,
                        result.output_tokens,
                        result.provider_id,
                    )
                require(within_estimate, "AI_COST_LIMIT")
                result = result.value
                require(result is not None, "INVALID_CONTENT", 422)
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                result = finish_call(u, j, runtime, prepared, result)
                success(u, j, result)
        elif j["kind"] == "purge_data":
            execute_purge(runtime, j)
        elif j["kind"] == "prepare_backup":
            backup_job(runtime, j)
        elif j["kind"] == "prepare_pdf":
            from app.modules.report.service import (
                missing_outputs,
                output_snapshot,
                render_outputs,
            )

            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                snapshot = output_snapshot(u, j)
                missing = missing_outputs(u, snapshot)
                refs = output_review_inputs(u, j)
            with renewal(runtime, j):
                from app.platform.storage.files import fetch_refs

                verified = fetch_refs(runtime.storage, refs)
                rendered = render_outputs(runtime, snapshot, missing)
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                result = finish_outputs(u, j, runtime, snapshot, rendered, verified)
                success(u, j, result)
        else:
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                "이 작업 구현 또는 연결이 준비되지 않았습니다.",
                external_result="not_started",
            )
        return True
    except AppError as exc:
        fail(runtime, j, exc)
        return False
    except Exception as exc:
        import logging

        logging.getLogger("haejwo").error(
            "job failure kind=%s exception=%s", j["kind"], type(exc).__name__
        )
        fail(
            runtime,
            j,
            AppError(
                "RESULT_UNKNOWN" if started else "INTERNAL_ERROR",
                409 if started else 500,
                external_result="unknown" if started else "not_started",
                owner="backend",
            ),
        )
        return False
    finally:
        deadlines.reset(deadline)


def due(runtime: Runtime) -> list[str]:
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        return [
            j["id"]
            for j in u.rows("jobs")
            if j["status"] in {"pending", "retry_wait"}
            and (not j["next_attempt_at"] or utc(j["next_attempt_at"]) <= u.timestamp)
        ]


def recover(runtime: Runtime) -> None:
    from app.modules.lifecycle.team_purge import process_due as process_due_team_purges

    process_due_team_purges(runtime)

    def maintain(conn):
        u = UnitOfWork(conn)
        # A single bounded internal sweep can touch many owners. Lock users
        # in ID order before jobs, reports, references or state bumps.
        u.lock_users(*(row["id"] for row in u.rows("users", live=False)))
        for failure in recover_expired_jobs(
            u, use_test_adapters=runtime.config.use_test_adapters
        ):
            update_failure_target(u, *failure)
        from app.modules.lifecycle.maintenance import expire_temporary
        from app.modules.lifecycle.purge import expire_due, withdraw

        for user in u.rows("users", status="withdrawing", lock=True):
            withdraw(u, runtime, user["id"])
        expire_temporary(u, runtime)
        expire_due(u, runtime)
        from app.use_cases.workflow_flow import schedule_tick

        schedule_tick(u, runtime)
        from app.modules.document.tracking import tick as tracking_tick

        tracking_tick(u)
        reminder_tick(u)
        from app.modules.document.search import queue_pending

        queue_pending(u)

    run_db_transaction(runtime.engine, maintain)
    from app.modules.lifecycle.purge import purge_pending_blobs

    purge_pending_blobs(runtime)
    from app.platform.storage.files import purge_staged_objects, queue_orphan_objects

    queue_orphan_objects(runtime)
    purge_staged_objects(runtime)
    from app.modules.document.search import remove_stale

    remove_stale(runtime)
    from app.modules.auth.revocation import process_due

    process_due(runtime)
    reconcile_due(runtime)
