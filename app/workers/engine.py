from datetime import timedelta as timedelta
from typing import Any

from app.bootstrap import Runtime
from app.core.exceptions import AppError, require
from app.modules.auth import lock_users_for_maintenance, withdrawing_user_ids_for_update
from app.modules.delivery import (
    authorize_approved_snapshot,
    execute_check,
    execute_store,
    prepare_send,
    recheck_send_warning,
    record_send_failure,
    record_storage_failure,
    render_send,
    send_snapshot,
)
from app.modules.document import inputs_for_run, record_input_failure
from app.modules.lifecycle import (
    backup_package_for_revision,
    ensure_package,
    execute_purge,
    owned_backup_package,
    record_backup_check,
    record_purge_failure,
)
from app.modules.lifecycle import (
    execute_prepare as backup_job,
)
from app.modules.reminder import (
    record_notification_failure,
)
from app.modules.report import AIResponse
from app.modules.settings import (
    USER_AUTHORED_SECTIONS,
    template_asset_snapshot,
    template_writing_guide,
    verify_template_assets,
)
from app.modules.workflow import (
    EXTERNAL,
    block_job_run,
    claim_job,
    fail_job,
    limits,
    live_job,
    mark_job_published,
    ready_job_ids,
    record_external_effect_start,
    record_external_receipt,
    record_send_start,
    recover_expired_jobs,
    renewal,
    reserve_dispatch_jobs,
    run_access,
    run_by_id,
    success,
)
from app.platform.database.store import UnitOfWork, run_uow_transaction
from app.platform.docx_output import DOCX_MAPPING
from app.use_cases.delivery_flow import finalize_send
from app.use_cases.review_flow import finish_outputs, output_review_inputs
from app.workers.reconciliation import reconcile_due


def dispatch_options(job: dict[str, Any]) -> dict[str, Any]:
    if job["kind"] == "transcribe":
        queue = "stt"
    elif job["kind"] == "extract_document":
        queue = "long"
    else:
        queue = "short"
    return {"queue": queue, "time_limit": limits(job)[0] + 5}


def reserve_dispatch(runtime: Runtime) -> list[str]:
    return run_uow_transaction(runtime.engine, reserve_dispatch_jobs)


def mark_published(runtime: Runtime, job_id: str) -> None:
    return run_uow_transaction(runtime.engine, lambda u: mark_job_published(u, job_id))


def claim(runtime: Runtime, job_id: str, worker: str) -> dict[str, Any] | None:
    config = getattr(runtime, "config", None)
    ai_adapter_selected = bool(getattr(config, "uses_real_ai", False))

    def claim_with_company_ai_policy(u: UnitOfWork) -> dict[str, Any] | None:
        job = claim_job(
            u,
            job_id,
            worker,
            ai_adapter_selected=ai_adapter_selected,
        )
        if not job or not job["owner_company_id"] or not job["ai_adapter_selected"]:
            return job
        budget = config.ai_company_budgets.get(job["owner_company_id"])
        if budget and budget.daily_limit_microusd and budget.monthly_limit_microusd:
            return job
        failure = fail_job(
            u,
            job,
            AppError(
                "COMPANY_AI_BUDGET_CONFIG_UNAVAILABLE",
                503,
                "회사 AI 일·월 예산 한도 설정이 필요합니다.",
                owner="operator",
                auto_retry=False,
            ),
        )
        if failure:
            update_failure_target(u, *failure)
        return None

    return run_uow_transaction(runtime.engine, claim_with_company_ai_policy)


def _authorize_ai_execution(
    u: UnitOfWork,
    job: dict[str, Any],
    *,
    external: bool,
    expected_policies: list[dict] | None = None,
) -> list[dict]:
    try:
        from app.modules.report import sensitive_guard
        from app.use_cases.classification_flow import authorize_ai_job

        if not callable(sensitive_guard.guard_sources) or not callable(
            authorize_ai_job
        ):
            raise ImportError("AI source guard is unavailable")
    except ImportError, AttributeError:
        raise AppError(
            "AI_POLICY_BLOCKED",
            403,
            "AI 처리에 필요한 공통 기밀·보호 정책을 확인할 수 없습니다.",
            owner="operator",
            auto_retry=False,
        ) from None
    actor = job.get("actor_user_id") or job["owner_id"]
    run = run_access(u, job["run_id"], actor, write=True)
    require(
        run["owner_id"] == job["owner_id"]
        and run["owner_company_id"] == job["owner_company_id"],
        "RESOURCE_NOT_FOUND",
        404,
    )
    policies = authorize_ai_job(u, job, external=external)
    if expected_policies is not None:
        require(policies == expected_policies, "CLASSIFICATION_CONFLICT", 409)
    return policies


def update_failure_target(
    u: UnitOfWork,
    job: dict[str, Any],
    status: str,
    info: dict[str, Any],
) -> None:
    """Coordinate target-specific failure within the caller's transaction."""
    kind = job["kind"]
    if kind == "send_message":
        record_send_failure(u, job["target_id"], status, info["code"])
    elif kind == "notify":
        record_notification_failure(u, job["target_id"], status, info["code"])
    elif kind == "store_backup":
        record_storage_failure(u, job["target_id"], status, info["code"])
    elif kind == "purge_data":
        record_purge_failure(u, job["target_id"], status)
    elif kind == "send_support_email":
        from app.modules.support import record_failure

        record_failure(u, job["target_id"], status)
    elif status not in {"pending", "retry_wait"}:
        if job["input_ref"].get("discover"):
            block_job_run(u, job["run_id"], "input_collection")
            from app.use_cases.input_flow import assign_unique_automatic_input_roles

            assign_unique_automatic_input_roles(u, run_by_id(u, job["run_id"]))
        elif kind in {"extract_document", "collect_document"}:
            record_input_failure(u, job["target_id"], info)
            if kind == "collect_document":
                from app.use_cases.input_flow import assign_unique_automatic_input_roles

                assign_unique_automatic_input_roles(u, run_by_id(u, job["run_id"]))
        elif kind == "transcribe":
            input_item = next(
                (
                    item
                    for item in inputs_for_run(u, job["run_id"])
                    if item["recording_id"] == job["target_id"]
                ),
                None,
            )
            require(input_item is not None)
            if input_item["status"] != "excluded":
                record_input_failure(u, input_item["id"], info)
        elif (
            kind in {"generate_report", "check_report"}
            and job["run_id"]
            and (kind == "check_report" or not job["input_ref"].get("edit_session_id"))
        ):
            if kind == "check_report" and info["code"] in {
                "AI_COST_LIMIT",
                "AI_INPUT_LIMIT",
            }:
                from app.modules import report

                report.fail_check_for_limit(u, job, info["code"])
            if not job["input_ref"].get("edit_session_id") and not job["input_ref"].get(
                "section_ids"
            ):
                block_job_run(
                    u,
                    job["run_id"],
                    "generation" if kind == "generate_report" else "check",
                )
    u.bump(job.get("actor_user_id") or job["owner_id"])


def fail(
    runtime: Runtime,
    j: dict[str, Any],
    error: AppError,
    *,
    internal_cause_code: str | None = None,
    internal_cause_stage: str | None = None,
    internal_cause_retryable: bool | None = None,
) -> None:
    def commit_failure(u: UnitOfWork):
        failure = fail_job(u, j, error)
        if failure:
            update_failure_target(u, *failure)
            if internal_cause_code:
                attempt = u.one("job_attempts", id=j["attempt_id"], lock=True)
                if attempt and attempt["error_info"]:
                    error_info = {
                        **attempt["error_info"],
                        "cause_code": internal_cause_code,
                        "failure_stage": internal_cause_stage,
                        "cause_retryable": internal_cause_retryable,
                    }
                    u.change(
                        "job_attempts",
                        {"id": attempt["id"]},
                        error_info=error_info,
                    )

    return run_uow_transaction(runtime.engine, commit_failure)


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
    provider_accepted = False
    transcription_result_received = False
    ai_adapter_selected = j.get("ai_adapter_selected", False)

    def on_ai_request_started() -> None:
        nonlocal started
        from app.modules.workflow.ai_usage import request_started

        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            live_job(u, j)
            _authorize_ai_execution(
                u,
                j,
                external=runtime.config.uses_real_ai,
                expected_policies=prepared["classification_policies"],
            )
            fresh = prepare_call(u, j, runtime, lock_edit=True)
            from app.core.contracts import digest

            require(digest(fresh) == digest(prepared), "CLASSIFICATION_CONFLICT", 409)
            request_started(u, j)
        started = True

    def on_transcription_request_started() -> None:
        nonlocal started
        prepare_transcription = getattr(runtime.adapters, "prepare_transcription", None)
        if callable(prepare_transcription):
            prepare_transcription()
        elif not runtime.config.use_test_adapters:
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                "음성 인식 런타임 준비 기능이 없습니다.",
                external_result="not_started",
                retryable=True,
            )
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            live_job(u, j)
            fresh = prepare_call(u, j, runtime)
            from app.core.contracts import digest

            require(digest(fresh) == digest(prepared), "INVALID_STATE", 409)
            record_external_effect_start(u, j["attempt_id"])
        started = True

    def on_transcription_result_received() -> None:
        nonlocal transcription_result_received
        transcription_result_received = True

    try:
        if j["kind"] == "classification_reassessment":
            from app.modules.classification.reevaluation import execute_reassessment

            execute_reassessment(runtime, j)
        elif j["kind"] == "index_document":
            from app.modules.document.search import execute_index

            execute_index(runtime, j)
        elif j["kind"] == "track_document":
            from app.modules.document import execute

            execute(runtime, j)
        elif j["kind"] == "notify":
            from app.modules.reminder.channel_jobs import execute_notify

            started = True
            execute_notify(runtime, j)
        elif j["kind"] == "store_backup":
            started = True
            execute_store(runtime, j, ensure_package, backup_package_for_revision)
        elif j["kind"] == "check_backup":
            execute_check(
                runtime,
                j,
                ensure_package,
                record_backup_check,
                owned_backup_package,
            )
        elif j["kind"] == "send_support_email":
            from app.modules.support import (
                email_snapshot,
                mark_accepted,
                mark_sending,
                reveal_address,
            )

            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                snapshot = email_snapshot(u, j)
            recipient = reveal_address(runtime.config, snapshot.recipient_ciphertext)
            with renewal(runtime, j):
                token = runtime.support_gmail.access_token()
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                mark_sending(u, j, snapshot)
                live_job(u, j)
                record_external_effect_start(u, j["attempt_id"])
            started = True
            with renewal(runtime, j):
                provider = runtime.support_gmail.send(token, recipient, snapshot.body)
            provider_accepted = True
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                record_external_receipt(u, j["attempt_id"], provider)
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                mark_accepted(u, snapshot.delivery_id, provider)
                success(u, j, snapshot.delivery_id)
        elif j["kind"] == "send_message":
            if (j.get("input_ref") or {}).get("test_delivery_only"):
                require(
                    runtime.config.use_test_adapters,
                    "OAUTH_SCOPE_REQUIRED",
                    403,
                )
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
                with runtime.engine.begin() as conn:
                    from app.modules.auth import active_user_by_email

                    u = UnitOfWork(conn)
                    live_job(u, j)
                    current_members = {}
                    for recipient in snapshot["recipients"]:
                        user = active_user_by_email(u, recipient["email"])
                        current_members[recipient["id"]] = user["id"] if user else None
                    require(current_members == members, "CLASSIFICATION_DENIED", 403)
                    authorize_approved_snapshot(u, j)
                    recheck_send_warning(u, j)
                provider = runtime.adapters.send(integ, j["target_id"], mime)
            provider_accepted = True
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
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
            from app.workers.processing import (
                calculate_generation,
                finish_call,
                perform_call,
                prepare_call,
            )

            verified_assets = None
            generation_template = None
            flow_generation = j["input_ref"].get("definition_format") == "flow_v2"
            if j["kind"] == "generate_report":
                with runtime.engine.begin() as conn:
                    u = UnitOfWork(conn)
                    live_job(u, j)
                    verified_assets = template_asset_snapshot(
                        u,
                        j["input_ref"].get("template_id"),
                        j["owner_id"],
                        company_id=j["owner_company_id"],
                    )
                with renewal(runtime, j):
                    originals = verify_template_assets(
                        runtime.storage, verified_assets, flow=flow_generation
                    )
                    writing_guide = (
                        ""
                        if flow_generation
                        else template_writing_guide(originals["markdown"])
                    )

            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                if (
                    j["kind"] in {"generate_report", "check_report"}
                    and ai_adapter_selected
                ):
                    _authorize_ai_execution(u, j, external=runtime.config.uses_real_ai)
                prepared = prepare_call(u, j, runtime)
                if (
                    j["kind"] in {"generate_report", "check_report"}
                    and ai_adapter_selected
                ):
                    if "classification_policies" not in prepared:
                        raise AppError(
                            "AI_POLICY_BLOCKED",
                            403,
                            "AI 처리에 필요한 기밀 정책 연결을 확인할 수 없습니다.",
                            owner="operator",
                            auto_retry=False,
                        )
            calculated = None
            generation_sources = None
            if "calculation" in prepared:
                with renewal(runtime, j):
                    calculated = calculate_generation(runtime, prepared)
            if verified_assets is not None:
                require(prepared["template_assets"] == verified_assets, "INVALID_STATE")
                definition = prepared["template_definition"]
                if flow_generation:
                    from app.modules.report.flow_generation import (
                        writer_contract,
                        writer_sources,
                    )

                    generation_sources = writer_sources(prepared["sources"], calculated)
                    generation_template = writer_contract(
                        definition,
                        generation_sources,
                        calculated.facts if calculated else None,
                    )
                else:
                    repeated_tables = definition.get(DOCX_MAPPING, {}).get(
                        "repeats", []
                    )
                    generation_template = {
                        **prepared["template"],
                        "writing_guide": writing_guide,
                        "user_authored_section_ids": definition.get(
                            USER_AUTHORED_SECTIONS, []
                        ),
                        "table_columns": [
                            {
                                "section_id": table["section_id"],
                                "table": table.get("source_table", 1),
                                "headers": table["headers"],
                            }
                            for table in repeated_tables
                            if not table.get("from_followups")
                        ],
                    }
            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                if (
                    j["kind"] in {"generate_report", "check_report"}
                    and ai_adapter_selected
                ):
                    from app.modules.workflow.ai_usage import reserve

                    _authorize_ai_execution(
                        u,
                        j,
                        external=runtime.config.uses_real_ai,
                        expected_policies=prepared["classification_policies"],
                    )
                    llm = runtime.adapters.llm
                    require(llm is not None, "AI_PROVIDER_CONFIG_UNAVAILABLE", 503)
                    estimate = (
                        llm.estimate_generation(
                            runtime.config,
                            prepared["sources"]
                            if generation_sources is None
                            else generation_sources,
                            generation_template,
                            prompt_version=prepared["snapshot"]["prompt_version"],
                        )
                        if j["kind"] == "generate_report"
                        else llm.estimate_review(
                            runtime.config, prepared["body"], prepared["sources"]
                        )
                    )
                    reserve(u, j, *estimate, config=runtime.config)
                if j["kind"] in EXTERNAL and j["kind"] not in {
                    "generate_report",
                    "check_report",
                    "transcribe",
                }:
                    record_external_effect_start(u, j["attempt_id"])
            started = j["kind"] in EXTERNAL and j["kind"] not in {
                "generate_report",
                "check_report",
            }
            with renewal(runtime, j):
                if j["kind"] in {"generate_report", "check_report"}:
                    from app.use_cases.classification_flow import authorize_ai_job

                    with runtime.engine.begin() as conn:
                        u = UnitOfWork(conn)
                        live_job(u, j)
                        current_policies = authorize_ai_job(
                            u, j, external=runtime.config.uses_real_ai
                        )
                        require(
                            current_policies == prepared["classification_policies"],
                            "CLASSIFICATION_CONFLICT",
                            409,
                        )
                result = perform_call(
                    j,
                    prepared,
                    runtime,
                    generation_template=generation_template,
                    generation_sources=generation_sources,
                    on_request_started=(
                        on_ai_request_started if ai_adapter_selected else None
                    ),
                    on_external_request_started=(
                        on_transcription_request_started
                        if j["kind"] == "transcribe"
                        else None
                    ),
                    on_external_result_received=(
                        on_transcription_result_received
                        if j["kind"] == "transcribe"
                        else None
                    ),
                )
            if j["kind"] in {"generate_report", "check_report"} and ai_adapter_selected:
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
                result = finish_call(
                    u, j, runtime, prepared, result, calculated=calculated
                )
                success(u, j, result)
        elif j["kind"] == "purge_data":
            execute_purge(runtime, j)
        elif j["kind"] == "prepare_backup":
            backup_job(runtime, j)
        elif j["kind"] in {
            "analyze_template_registration",
            "validate_template_registration",
        }:
            from app.use_cases.template_registrations import (
                execute as execute_registration,
            )

            with renewal(runtime, j):
                execute_registration(runtime, j)
        elif j["kind"] == "prepare_pdf":
            from app.modules.report import (
                missing_outputs,
                output_snapshot,
                render_outputs,
            )

            with runtime.engine.begin() as conn:
                u = UnitOfWork(conn)
                live_job(u, j)
                snapshot = output_snapshot(
                    u,
                    j,
                    runtime.config.max_report_recipients,
                    allow_local_delivery=runtime.config.use_test_adapters,
                )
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
    except AppError as error:
        failure = error
        if transcription_result_received:
            import logging

            logging.getLogger("haejwo").error(
                "transcription result persistence failed job_id=%s request_id=%s cause_code=%s failure_stage=%s cause_retryable=%s",
                j["id"],
                j.get("request_id"),
                error.info["code"],
                "transcription_persistence",
                error.info["retryable"],
            )
            failure = AppError(
                "RESULT_UNKNOWN",
                409,
                external_result="unknown",
                owner="backend",
            )
        elif provider_accepted:
            failure = AppError(
                "RESULT_UNKNOWN",
                409,
                external_result="unknown",
                owner="backend",
            )
        fail(
            runtime,
            j,
            failure,
            internal_cause_code=(
                error.info["code"] if transcription_result_received else None
            ),
            internal_cause_stage=(
                "transcription_persistence" if transcription_result_received else None
            ),
            internal_cause_retryable=(
                error.info["retryable"] if transcription_result_received else None
            ),
        )
        return False
    except Exception as exc:
        import logging

        if transcription_result_received:
            logging.getLogger("haejwo").error(
                "transcription result persistence failed job_id=%s request_id=%s cause_code=INTERNAL_ERROR failure_stage=transcription_persistence cause_retryable=false",
                j["id"],
                j.get("request_id"),
            )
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
            internal_cause_code=(
                "INTERNAL_ERROR" if transcription_result_received else None
            ),
            internal_cause_stage=(
                "transcription_persistence" if transcription_result_received else None
            ),
            internal_cause_retryable=(False if transcription_result_received else None),
        )
        return False
    finally:
        deadlines.reset(deadline)


def due(runtime: Runtime) -> list[str]:
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        return ready_job_ids(u)


def recover(runtime: Runtime) -> None:
    from app.modules.lifecycle.company_purge import (
        process_due as process_due_company_purges,
    )
    from app.modules.lifecycle.team_purge import process_due as process_due_team_purges

    process_due_team_purges(runtime)
    process_due_company_purges(runtime)

    def maintain(u: UnitOfWork):
        # A single bounded internal sweep can touch many owners. Lock users
        # in ID order before jobs, reports, references or state bumps.
        lock_users_for_maintenance(u)
        from app.modules.classification.expiration import expire_requests

        expire_requests(u)
        for failure in recover_expired_jobs(u):
            update_failure_target(u, *failure)
        from app.modules.lifecycle.maintenance import expire_temporary
        from app.modules.lifecycle.purge import expire_due, withdraw

        for user_id in withdrawing_user_ids_for_update(u):
            withdraw(u, runtime, user_id)
        expire_temporary(u, runtime)
        expire_due(u, runtime)
        from app.use_cases.reminder_flow import tick as reminder_tick
        from app.use_cases.workflow_flow import schedule_tick

        schedule_tick(u, runtime)
        from app.modules.document import tick as tracking_tick

        tracking_tick(u)
        reminder_tick(u)
        from app.modules.document.search import queue_pending

        queue_pending(u)

    run_uow_transaction(runtime.engine, maintain)
    from app.modules.lifecycle.purge import purge_pending_blobs

    purge_pending_blobs(runtime)
    from app.platform.storage.files import purge_staged_objects, queue_orphan_objects

    queue_orphan_objects(runtime)
    purge_staged_objects(runtime)
    from app.modules.document.search import remove_stale

    remove_stale(runtime)
    from app.modules.auth import process_due

    process_due(runtime)
    reconcile_due(runtime)
