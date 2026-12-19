"""Run termination, retry and scheduling compose owner transitions."""

from datetime import datetime

from app.bootstrap import Runtime
from app.core.contracts import page
from app.core.exceptions import AppError, require
from app.modules import (
    auth,
    delivery,
    document,
    reminder,
    report,
    review,
    settings,
    workflow,
)
from app.modules.document import reauthorized
from app.modules.report.domain_calculations import validate_scope
from app.platform.database.store import UnitOfWork
from app.use_cases import company_flow
from app.use_cases.input_flow import run_dto, try_generation


def _validate_workflow_scope(
    definition: dict, values: dict, period_start: datetime, period_end: datetime
) -> None:
    if definition.get("definition_format") == "flow_v2":
        definition = {
            **definition,
            "calculation_plan": definition.get("calculation_plan") or {"mode": "none"},
        }
    validate_scope(definition, values, period_start, period_end)


def end_run(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    auth.user_by_id(u, a, lock=True)
    workflow.run_access(u, p["run_id"], a, True)
    transcribing_jobs = [
        job
        for job in workflow.run_jobs(u, p["run_id"], lock=True)
        if job["kind"] == "transcribe" and job["status"] == "running"
    ]
    ended = workflow.end_run(u, a, b, p, q, app)
    run_id = p["run_id"]
    for job in transcribing_jobs:
        item = next(
            (
                item
                for item in document.inputs_for_run(u, run_id)
                if item["recording_id"] == job["target_id"]
            ),
            None,
        )
        if item and item["status"] == "acquiring":
            terminal_job = workflow.job_by_id(u, job["id"])
            document.fail_input(
                u,
                item["id"],
                "RESULT_UNKNOWN"
                if terminal_job["status"] == "unknown"
                else "INVALID_STATE",
            )
    for revision_id in report.run_revision_ids(u, run_id):
        for review_id in review.close_pending_reviews(
            u, status="cancelled", revision_id=revision_id
        ):
            reminder.close_request(u, "review", review_id)
    report.cancel_run_edits(u, run_id)
    reminder.close_request(u, "input_recovery", run_id)
    return run_dto(u, ended)


def start_workflow(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    created = workflow.start(
        u, a, b, p, q, app, validate_scope=_validate_workflow_scope
    )
    w, run = created["workflow"], created["run"]
    return {
        "workflow": workflow.workflow_dto(u, w),
        "run": run_dto(u, run, actor=a),
    }


def get_workflow(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    row = authorized_read(u, p["workflow_id"], a)
    latest = report.report_for_workflow(u, row["id"])
    return workflow.workflow_dto(
        u, row, latest_report_id=latest["id"] if latest else None
    )


def list_workflows(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    rows = workflow.workflows_for_owner(u, a)
    rows.extend(workflow.workflows_for_company_member(u, a))
    rows.extend(
        workflow.workflow_by_id(u, assignment["workflow_id"])
        for assignment in review.assignments_for_reviewer(u, a)
    )
    return page(
        [
            workflow.workflow_dto(
                u,
                row,
                latest_report_id=(report.report_for_workflow(u, row["id"]) or {}).get(
                    "id"
                ),
            )
            for row in rows
        ],
        q,
    )


def authorized_read(u: UnitOfWork, workflow_id: str, actor: str) -> dict:
    row = workflow.workflow_by_id(u, workflow_id)
    reviewer_assigned = row["owner_id"] != actor and review.can_review_workflow(
        u, workflow_id, actor
    )
    return workflow.access(u, workflow_id, actor, reviewer_assigned=reviewer_assigned)


def get_run(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    run = workflow.run_by_id(u, p["run_id"])
    owner = authorized_read(u, run["workflow_id"], a)["owner_id"]
    return run_dto(
        u,
        workflow.run_access(
            u,
            p["run_id"],
            a,
            reviewer_assigned=owner != a,
        ),
        actor=a,
    )


def list_runs(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    authorized_read(u, p["workflow_id"], a)
    return page(
        [
            run_dto(u, row, actor=a)
            for row in workflow.runs_for_workflow(u, p["workflow_id"])
        ],
        q,
    )


def list_jobs(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    run = workflow.run_by_id(u, p["run_id"])
    reviewer_assigned = run["owner_id"] != a and review.can_review_workflow(
        u, run["workflow_id"], a
    )
    return workflow.list_jobs(u, a, b, p, q, app, reviewer_assigned=reviewer_assigned)


def _legacy_storage_preflight(u: UnitOfWork, job: dict) -> bool:
    task = (
        delivery.storage_task_if_exists(u, job["target_id"])
        if job["kind"] == "store_backup" and job["status"] == "failed"
        else None
    )
    return bool(
        task
        and task["status"] == "failed"
        and task["error_code"] == "INTEGRATION_UNAVAILABLE"
        and not delivery.storage_items_for_task(u, task["id"], live=False)
    )


def get_job(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    job = workflow.owned_job(u, p["job_id"], a)
    return workflow.get_job(
        u,
        a,
        b,
        p,
        q,
        app,
        legacy_storage_preflight=_legacy_storage_preflight(u, job),
    )


def retry_job(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    job = workflow.owned_job(u, p["job_id"], a, lock=True)
    legacy_storage_preflight = _legacy_storage_preflight(u, job)
    if job["kind"] == "transcribe":
        from app.modules.transcription import recording_access, recording_by_id

        recording = recording_by_id(u, job["target_id"], lock=True)
        require(recording is not None, "JOB_NOT_RETRYABLE")
        recording = recording_access(u, job["target_id"], a, write=True, lock=True)
        run = workflow.run_access(u, recording["run_id"], a, write=True)
        require(
            recording["status"] == "ready"
            and run["status"] in {"collecting", "blocked"}
            and run["generation_input_snapshot"] is None,
            "JOB_NOT_RETRYABLE",
        )
        require(
            not any(
                other["id"] != job["id"]
                and other["status"] in {"pending", "retry_wait", "running"}
                for other in workflow.target_jobs(
                    u, job["target_id"], kind="transcribe"
                )
            ),
            "JOB_NOT_RETRYABLE",
        )
    recording_inputs = (
        [
            item
            for item in document.inputs_for_run(u, job["run_id"])
            if item["recording_id"] == job["target_id"]
        ]
        if job["kind"] == "transcribe" and job["run_id"]
        else []
    )
    require(
        not any(item["status"] == "excluded" for item in recording_inputs),
        "JOB_NOT_RETRYABLE",
    )
    recording_input_ids = [
        item["id"] for item in recording_inputs if item["status"] == "failed"
    ]
    result, input_id = workflow.retry_job(
        u,
        a,
        b,
        p,
        q,
        app,
        scope_reauthorized=reauthorized(u, job),
        legacy_storage_preflight=legacy_storage_preflight,
    )
    if input_id:
        document.retry_failed_input(u, input_id)
    for recording_input_id in recording_input_ids:
        document.retry_failed_input(u, recording_input_id)
    return result


def activate_waiting_edit(u: UnitOfWork, run: dict, app: Runtime) -> bool:
    if run.get("owner_company_id"):
        return company_flow.activate_waiting_run(u, run, app)
    edit_id = workflow.activate_waiting_edit(u, run, report.waiting_edit_for_run)
    if edit_id:
        report.activate_waiting_session(u, edit_id)
        return True
    return False


def input_recovery(u: UnitOfWork, owner: str, workflow_id: str, run_id: str) -> None:
    reminder.create_request(u, owner, workflow_id, "input_recovery", run_id)


def schedule_tick(u: UnitOfWork, app: Runtime) -> None:
    workflow.register_occurrences(u)
    workflow.activate_occurrences(
        u,
        app,
        lambda unit, run: activate_waiting_edit(unit, run, app),
        try_generation,
        input_recovery,
    )


def reconcile_unknown(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    j = workflow.owned_job(u, p["job_id"], a, lock=True)
    require(j["status"] == "unknown", "INVALID_STATE")
    if j["kind"] == "store_backup" and b["resolution"] == "request_reconciliation":
        task = delivery.storage_task_by_id(u, j["target_id"])
        source = settings.owned_source(u, a, task["source_id"])
        if source["kind"] == "pc":
            from app.modules.delivery import queue_pc_reconciliation

            queue_pc_reconciliation(u, j)
            return workflow.job_dto(workflow.job_by_id(u, j["id"]))
    # 사용자 선언으로 접수/미접수를 확정할 수 없다. 테스트 제공자는 로컬 파일의 존재로만 접수를 확인한다.
    if (
        app.config.use_test_adapters
        and j["kind"] == "send_message"
        and b["resolution"] == "request_reconciliation"
    ):
        from app.use_cases.delivery_flow import finalize_send

        path = app.adapters.root / f"{j['target_id']}.eml"
        attempt = workflow.job_attempt_for_lease(u, j["id"], j["lease_epoch"])
        if (
            path.is_file()
            and attempt
            and attempt["recipient_membership_snapshot"] is not None
        ):
            finalize_send(
                u,
                j,
                app,
                "test-accepted-" + j["target_id"],
                attempt["recipient_membership_snapshot"],
            )
            workflow.complete_local_reconciliation(u, j)
            return workflow.job_dto(workflow.job_by_id(u, j["id"]))
    # 사용자 진술은 성공 증거가 아니다. Worker가 기존 접수 ID/해시만 대조한다.
    if b["resolution"] == "request_reconciliation":
        from app.modules.workflow import RECONCILE_DELAYS as DELAYS
        from app.workers.reconciliation import prepare

        require(
            j["reconcile_count"] < len(DELAYS),
            "RESULT_UNKNOWN",
            409,
            "대조 횟수 상한에 도달했습니다.",
        )
        if prepare(u, j, app) is not None:
            from app.modules.workflow import schedule_reconciliation

            schedule_reconciliation(u, j["id"], u.timestamp)
            return workflow.job_dto(workflow.job_by_id(u, j["id"]))
    raise AppError(
        "RESULT_UNKNOWN",
        409,
        "검증 가능한 제공자 근거가 없어 결과 불명확 상태를 유지합니다.",
    )


OPERATIONS = {
    "getJob": get_job,
    "startWorkflow": start_workflow,
    "getWorkflow": get_workflow,
    "listWorkflows": list_workflows,
    "getRun": get_run,
    "listRuns": list_runs,
    "listRunJobs": list_jobs,
    "endRun": end_run,
    "retryJob": retry_job,
    "reconcileUnknown": reconcile_unknown,
}
