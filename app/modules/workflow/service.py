from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Callable, Literal, Sequence
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.contracts import digest, dto, page
from app.core.exceptions import AppError, require
from app.modules.auth import (
    authorize_company,
    company_authorization_revision,
    company_workflow_scopes,
    require_reviewer,
    require_team_member,
    service_team,
    user_by_id,
)
from app.modules.settings import (
    new_template_allowed,
    owned_source,
    public_template_schema,
    record_schedule_version,
    schedule_defaults_for_version,
    settings,
    source_for_user,
    template_by_id,
    template_if_enabled,
    time_value,
    tz,
)
from app.modules.workflow.repository import (
    AiUsageTotals,
    load_ai_usage_totals,
    load_company_ai_usage_totals,
)
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import release_related_reservations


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
        "ai": _usage_amounts(totals),
    }


def company_ai_usage(
    u: UnitOfWork, company_id: str, period_start: datetime, period_end: datetime
) -> dict:
    totals = load_company_ai_usage_totals(
        u, company_id, period_start, period_end, u.timestamp
    )
    return {
        "start_at": period_start,
        "end_at": period_end,
        "coverage": "complete",
        **_usage_amounts(totals),
    }


def _usage_amounts(totals: AiUsageTotals) -> dict[str, int]:
    return {
        "confirmed_input_tokens": totals.input_tokens,
        "confirmed_output_tokens": totals.output_tokens,
        "confirmed_cost_microusd": totals.confirmed_cost_microusd,
        "reserved_cost_microusd": totals.reserved_cost_microusd,
        "unknown_attempt_count": totals.unknown_attempt_count,
    }


def _role_mappings_for_run(template: dict, body: dict) -> list[dict]:
    mappings = body.get("role_mappings", [])
    require(isinstance(mappings, list) and len(mappings) <= 16, "INVALID_CONTENT", 422)
    if not mappings:
        return []
    input_modes = body.get("input_modes")
    require(
        isinstance(input_modes, list) and "automatic" in input_modes,
        "INVALID_CONTENT",
        422,
    )
    schema = template["schema"]
    plan = schema.get("calculation_plan") or {}
    roles = plan.get("input_roles") or schema.get("input_roles", [])
    valid_role_ids = {role["id"] for role in roles}
    requested_source_ids = body.get("source_ids")
    require(
        isinstance(requested_source_ids, list)
        and all(isinstance(source_id, str) for source_id in requested_source_ids)
        and len(requested_source_ids) == len(set(requested_source_ids)),
        "INVALID_CONTENT",
        422,
    )
    source_ids = set(requested_source_ids)
    seen_role_ids: set[str] = set()
    for mapping in mappings:
        require(isinstance(mapping, dict), "INVALID_CONTENT", 422)
        role_id = mapping.get("role_id")
        mapped_sources = mapping.get("source_ids")
        require(
            isinstance(role_id, str) and role_id in valid_role_ids,
            "INVALID_CONTENT",
            422,
        )
        require(role_id not in seen_role_ids, "INVALID_CONTENT", 422)
        require(
            isinstance(mapped_sources, list)
            and 1 <= len(mapped_sources) <= 20
            and all(isinstance(source_id, str) for source_id in mapped_sources)
            and len(mapped_sources) == len(set(mapped_sources))
            and set(mapped_sources) <= source_ids,
            "INVALID_CONTENT",
            422,
        )
        title_query = mapping.get("title_query")
        require(
            isinstance(title_query, str) and len(title_query) <= 200,
            "INVALID_CONTENT",
            422,
        )
        seen_role_ids.add(role_id)
    return mappings


def automatic_role_mappings_for_source(run: dict, source_id: str) -> list[dict]:
    """Return configured mappings without exposing the snapshot's source list."""
    return [
        {**mapping, "source_ids": list(mapping["source_ids"])}
        for mapping in run["settings_snapshot"].get("role_mappings", [])
        if source_id in mapping["source_ids"]
    ]


def _schedule_sources_are_available(
    u: UnitOfWork, actor: str, source_ids: list[str]
) -> bool:
    if (
        not isinstance(source_ids, list)
        or not source_ids
        or any(not isinstance(source_id, str) for source_id in source_ids)
        or len(source_ids) != len(set(source_ids))
    ):
        return False
    return all(
        (source := source_for_user(u, actor, source_id)) is not None
        and source["status"] == "active"
        and source["purpose"] == "input"
        for source_id in source_ids
    )


def _company_schedule_input_is_valid(
    u: UnitOfWork, actor: str, defaults: dict, template: dict
) -> bool:
    modes = defaults.get("input_modes")
    source_ids = defaults.get("input_source_ids", [])
    mappings = defaults.get("role_mappings", [])
    schema = template["schema"]
    if (
        not isinstance(source_ids, list)
        or any(not isinstance(source_id, str) for source_id in source_ids)
        or len(source_ids) != len(set(source_ids))
        or not isinstance(mappings, list)
    ):
        return False
    if schema.get("definition_format") != "flow_v2":
        return (
            modes == ["direct"]
            and not source_ids
            and not mappings
            and not defaults.get("scope_values")
        )
    plan = schema.get("calculation_plan")
    if modes == ["direct"]:
        return (
            isinstance(plan, dict)
            and plan.get("mode") in {"none", "declarative", "domain"}
            and not source_ids
            and not mappings
        )
    if (
        modes != ["automatic"]
        or not source_ids
        or not isinstance(mappings, list)
        or not mappings
    ):
        return False
    if (
        not isinstance(plan, dict)
        or plan.get("mode") not in {"declarative", "domain"}
        or not _schedule_sources_are_available(u, actor, source_ids)
    ):
        return False
    try:
        validated = _role_mappings_for_run(
            template,
            {
                "input_modes": modes,
                "source_ids": source_ids,
                "role_mappings": mappings,
            },
        )
    except AppError, KeyError, TypeError:
        return False
    mapped_source_ids = {
        source_id for mapping in validated for source_id in mapping["source_ids"]
    }
    return mapped_source_ids == set(source_ids)


def _authorize_company_work_context(
    u: UnitOfWork,
    row: dict,
    company_id: str,
    actor: str,
    write: bool,
) -> None:
    if not write:
        return
    context = row.get("work_context")
    if not context:
        return
    team_id = context.get("org_id") if context["kind"] in {"team", "company"} else None
    if not team_id:
        return
    team = service_team(u, team_id)
    require(team["company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
    require_team_member(u, team_id, actor, company_id=company_id)


if TYPE_CHECKING:
    from app.bootstrap import Runtime


def acquire(
    u: UnitOfWork, actor: str, run_id: str, *, new_manual_workflow: bool = False
) -> None:
    user_by_id(u, actor, lock=True)
    if not new_manual_workflow:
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
    if company_id := row.get("owner_company_id"):
        _, member = authorize_company(u, company_id, actor, write=write)
        _authorize_company_work_context(u, row, company_id, actor, write)
        if write:
            row = u.get("workflows", workflow_id)
            require(row["assignee_user_id"] == actor, "RESOURCE_NOT_FOUND", 404)
        else:
            require(
                member["is_admin"] or row["assignee_user_id"] == actor,
                "RESOURCE_NOT_FOUND",
                404,
            )
        return row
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
    row = u.get("workflow_runs", run_id)
    if company_id := row.get("owner_company_id"):
        _, member = authorize_company(u, company_id, actor, write=write)
        _authorize_company_work_context(u, row, company_id, actor, write)
        if write:
            row = u.get("workflow_runs", run_id, lock=True)
            require(row["assignee_user_id"] == actor, "RESOURCE_NOT_FOUND", 404)
        else:
            require(
                member["is_admin"] or row["assignee_user_id"] == actor,
                "RESOURCE_NOT_FOUND",
                404,
            )
        return row
    if write:
        row = u.get("workflow_runs", run_id, lock=True)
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


def active_run_for_owner(
    u: UnitOfWork, actor: str, *, workflow_id: str | None = None
) -> dict | None:
    """사용자의 활성 슬롯과 연결된 실행을 반환한다."""
    slot = active_slot_for_owner(u, actor, workflow_id=workflow_id)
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


def reopen_input_role_selection(u: UnitOfWork, run: dict) -> None:
    """역할 연결을 바꾸고 입력 선택의 확정만 다시 열어 둔다."""
    changes = {
        "input_selection_closed_at": None,
        "selection_finalized_at": None,
        "state_version": run["state_version"] + 1,
    }
    if run["status"] == "blocked" and run["blocked_stage"] == "input_collection":
        changes.update(status="collecting", blocked_stage=None)
    u.change("workflow_runs", {"id": run["id"]}, **changes)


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
    u.bump(run.get("assignee_user_id") or run["owner_id"])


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
    attempt_ref = u.get("job_attempts", attempt_id)
    job = u.one("jobs", id=attempt_ref["job_id"], lock=True)
    attempt = u.one("job_attempts", id=attempt_id, lock=True)
    receipt_was_missing = not attempt["provider_result_ref"]
    u.change("job_attempts", {"id": attempt_id}, provider_result_ref=provider_ref)
    if (
        not job
        or job["status"] != "unknown"
        or job["lease_epoch"] != attempt["lease_epoch"]
        or job["next_reconcile_at"] is not None
        or not receipt_was_missing
    ):
        return
    u.change(
        "jobs",
        {"id": job["id"]},
        next_reconcile_at=u.timestamp,
        reconcile_count=0,
    )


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


def pause_company_assignee_runs(
    u: UnitOfWork, company_id: str, actor: str, *, org_id: str | None = None
) -> list[str]:
    paused = []
    for run in u.rows(
        "workflow_runs", owner_company_id=company_id, assignee_user_id=actor, lock=True
    ):
        if org_id is not None and (run["work_context"] or {}).get("org_id") != org_id:
            continue
        if run["status"] in {"approved", "ended", "finalized"}:
            continue
        already_handoff_blocked = (
            run["status"] == "blocked"
            and run["blocked_stage"] == "assignee_unavailable"
        )
        has_slot = active_slot_for_run(u, actor, run["id"]) is not None
        if already_handoff_blocked or run["status"] == "waiting_slot":
            resume_status = run["resume_status"]
            resume_blocked_stage = run["resume_blocked_stage"]
            resume_slot_held = run["resume_slot_held"]
        else:
            resume_status = run["status"]
            resume_blocked_stage = run["blocked_stage"]
            resume_slot_held = has_slot
        u.change(
            "workflow_runs",
            {"id": run["id"]},
            status="blocked",
            blocked_stage="assignee_unavailable",
            state_version=run["state_version"] + 1,
            assignment_epoch=run["assignment_epoch"] + 1,
            resume_status=resume_status,
            resume_blocked_stage=resume_blocked_stage,
            resume_slot_held=resume_slot_held,
        )
        release_run_slot(u, run["id"])
        for job in u.rows("jobs", run_id=run["id"], lock=True):
            invalidate_job(u, job)
        paused.append(run["id"])
    return paused


def workflows_for_company_member(u: UnitOfWork, actor: str) -> list[dict]:
    return [
        row
        for company_id, is_admin in company_workflow_scopes(u, actor).items()
        for row in u.rows(
            "workflows",
            owner_company_id=company_id,
            **({} if is_admin else {"assignee_user_id": actor}),
        )
    ]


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


def actor_scope(u: UnitOfWork, row: dict) -> dict | None:
    context = row.get("work_context")
    if context is None:
        return None
    company_id = row.get("owner_company_id")
    if company_id:
        owner = {"kind": "company", "company_id": company_id}
        parent = u.get("workflows", row["workflow_id"]) if "workflow_id" in row else row
        return {
            "owner": owner,
            "context": context,
            "assignee_user_id": row["assignee_user_id"],
            "created_by": parent["created_by"],
            "authz_revision": company_authorization_revision(u, company_id),
        }
    return {
        "owner": {"kind": "user", "user_id": row["owner_id"]},
        "context": context,
        "assignee_user_id": row["owner_id"],
        "created_by": row["owner_id"],
        "authz_revision": 0,
    }


def run_dto(
    u: UnitOfWork,
    row: dict,
    *,
    input_ready: bool,
    calculation_input_roles: list[dict] | None = None,
    role_mappings: list[dict] | None = None,
) -> dict:
    return dto(
        "Run",
        row,
        slot_held=bool(u.one("active_slots", run_id=row["id"])),
        input_modes=row["settings_snapshot"].get("input_modes") or ["direct"],
        actor_scope=actor_scope(u, row),
        input_ready=input_ready,
        calculation_input_roles=calculation_input_roles,
        role_mappings=role_mappings,
    )


def page_active_runs(u: UnitOfWork, rows: list[dict]) -> dict[str, str]:
    import sqlalchemy as sa

    owners = {r["id"]: r.get("assignee_user_id") or r["owner_id"] for r in rows}
    if not owners:
        return {}
    slots = u.table("active_slots")
    runs = u.table("workflow_runs")
    query = (
        sa.select(runs.c.workflow_id, slots.c.owner_id, slots.c.run_id)
        .join_from(slots, runs, runs.c.id == slots.c.run_id)
        .where(runs.c.workflow_id.in_(owners.keys()))
        .order_by(slots.c.acquired_at.desc(), slots.c.run_id.desc())
    )
    result = {}
    for workflow_id, owner_id, run_id in u.connection.execute(query):
        if owner_id and owners[workflow_id] == owner_id:
            result.setdefault(workflow_id, run_id)
    return result


def workflow_dto(
    u: UnitOfWork,
    row: dict,
    *,
    latest_report_id: str | None = None,
    page_runs: dict[str, str] | None = None,
) -> dict:
    if page_runs is not None:
        run_id = page_runs.get(row["id"])
    else:
        actor = row.get("assignee_user_id") or row["owner_id"]
        slot = active_slot_for_owner(u, actor, workflow_id=row["id"]) if actor else None
        run_id = slot["run_id"] if slot else None
    return dto(
        "Workflow",
        row,
        active_run_id=run_id,
        latest_report_id=latest_report_id,
        actor_scope=actor_scope(u, row),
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
    registration_company_id: str | None = None,
) -> dict:
    owner = {"owner_id": actor}
    run = u.one("workflow_runs", id=run_id) if run_id else None
    if registration_company_id:
        from app.modules.workflow.jobs import COMPANY_REGISTRATION_JOBS

        require(run_id is None and kind in COMPANY_REGISTRATION_JOBS)
        company, _ = authorize_company(
            u, registration_company_id, actor, admin=True, write=True
        )
        owner = {
            "owner_kind": "company",
            "owner_company_id": registration_company_id,
            "actor_user_id": actor,
            "authz_revision": company["authz_revision"],
        }
    elif run and run["owner_company_id"]:
        company_id = run["owner_company_id"]
        company_backup = kind == "prepare_backup"
        company_input_collection = (
            kind in {"collect_document", "pc_command"}
            and bool((input_ref or {}).get("automatic_input_collection"))
            and run["assignee_user_id"] == actor
        )
        require(
            company_backup
            or company_input_collection
            or (
                kind
                in {
                    "generate_report",
                    "check_report",
                    "prepare_pdf",
                    "check_backup",
                    "extract_document",
                    "transcribe",
                    "send_message",
                    "store_backup",
                }
                and run["assignee_user_id"] == actor
            )
        )
        company, _ = authorize_company(
            u, company_id, actor, admin=company_backup, write=True
        )
        owner = {
            "owner_kind": "company",
            "owner_company_id": company_id,
            "actor_user_id": actor,
            "authz_revision": company["authz_revision"],
            "assignment_epoch": run["assignment_epoch"],
        }
        scope = (
            f"company-{company['authz_revision']}"
            if company_backup
            else f"assignee-{run['assignment_epoch']}"
        )
        effect_key = effect_key or f"{kind}:{target_id}:{scope}"
    key = effect_key or f"{kind}:{target_id}"
    row = u.one("jobs", effect_key=key, live=False)
    if row:
        return row
    from app.platform.observability import job_context

    return u.add(
        "jobs",
        **job_context(),
        **owner,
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
    row = u.get("jobs", job_id)
    if row["owner_company_id"]:
        if row["run_id"] is None:
            authorize_company(u, row["owner_company_id"], owner_id, admin=True)
        else:
            run = run_access(u, row["run_id"], owner_id)
            require(
                run["owner_company_id"] == row["owner_company_id"],
                "RESOURCE_NOT_FOUND",
                404,
            )
        require(not lock, "JOB_NOT_RETRYABLE")
        return row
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


def is_company_pc_output(job: dict) -> bool:
    ref = job.get("input_ref") or {}
    # 기존에 승인된 저장 작업은 이전 표시를 유지한다.
    return bool(ref.get("company_pc_output") or ref.get("test_pc_delivery_only"))


def company_pc_jobs(u: UnitOfWork, actor: str, company_id: str | None) -> list[dict]:
    scope = {"owner_company_id": company_id} if company_id else {}
    return [
        row
        for row in u.rows("jobs", actor_user_id=actor, kind="store_backup", **scope)
        if row["owner_company_id"] and is_company_pc_output(row)
    ]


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


def template_has_run(u: UnitOfWork, template_id: str) -> bool:
    return u.one("workflow_runs", template_id=template_id, live=False) is not None


def existing_workflow(u: UnitOfWork, workflow_id: str) -> dict | None:
    return u.one("workflows", id=workflow_id, live=False)


def active_slot_for_owner(
    u: UnitOfWork, owner_id: str, *, workflow_id: str | None = None
) -> dict | None:
    """단일 실행 응답은 가장 최근 슬롯을, 개별 업무는 해당 업무의 슬롯만 반환한다."""
    import sqlalchemy as sa

    slots = u.table("active_slots")
    query = sa.select(slots).where(slots.c.owner_id == owner_id)
    if workflow_id is not None:
        runs = u.table("workflow_runs")
        query = query.join(runs, runs.c.id == slots.c.run_id).where(
            runs.c.workflow_id == workflow_id
        )
    row = (
        u.connection.execute(
            query.order_by(slots.c.acquired_at.desc(), slots.c.run_id.desc()).limit(1)
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


def active_slot_for_run(u: UnitOfWork, owner_id: str, run_id: str) -> dict | None:
    """사용자와 실행에 연결된 활성 슬롯을 조회한다."""
    return u.one("active_slots", owner_id=owner_id, run_id=run_id)


def workflows_for_owner(u: UnitOfWork, owner_id: str) -> list[dict]:
    return u.rows("workflows", owner_id=owner_id)


def runs_for_workflow(u: UnitOfWork, workflow_id: str) -> list[dict]:
    return sorted(
        u.rows("workflow_runs", workflow_id=workflow_id),
        key=lambda row: (row["created_at"], row["id"]),
        reverse=True,
    )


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
    if template["schema"].get("definition_format") == "flow_v2":
        snapshot["definition_format"] = "flow_v2"
        snapshot["scope_values"] = r["scope_values"] or {}
    run_id = r["id"]
    actor = r["assignee_user_id"] or r["owner_id"]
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
        actor,
        workflow_id=r["workflow_id"],
        run_id=run_id,
        input_ref=snapshot,
    )
    u.bump(actor)


def waiting_runs(u: UnitOfWork, owner: str) -> list[dict]:
    rows = u.rows("workflow_runs", owner_id=owner, status="waiting_slot")
    rows.extend(u.rows("workflow_runs", assignee_user_id=owner, status="waiting_slot"))
    return sorted(rows, key=lambda r: (r["queue_at"], r["queue_order"]))


def _occurrence_defaults(
    u: UnitOfWork, schedule: dict, occurrence: dict
) -> dict | None:
    if occurrence["template_override_missing"]:
        return None
    if schedule["owner_company_id"] is not None:
        defaults = occurrence["settings_snapshot"]
    elif (
        occurrence["template_override_id"] is not None
        and occurrence["settings_snapshot"]
    ):
        defaults = occurrence["settings_snapshot"]
    elif schedule["schedule_version"] == occurrence["schedule_version"]:
        defaults = schedule["settings_ref"]
    else:
        defaults = schedule_defaults_for_version(
            u, schedule["owner_id"], schedule["id"], occurrence["schedule_version"]
        )
    if defaults is not None and occurrence["template_override_id"] is not None:
        return {**defaults, "template_id": occurrence["template_override_id"]}
    return defaults


def _schedule_template_snapshot(
    u: UnitOfWork, defaults: dict, actor_id: str, company_id: str
) -> dict:
    template = template_if_enabled(
        u,
        defaults.get("template_id"),
        actor_id,
        company_id=company_id,
        enforce_catalog=True,
    )
    if (
        not template
        or template["owner_id"] is not None
        or template["schema"].get("definition_format") != "flow_v2"
    ):
        return {}
    return {
        "template_version": template["version"],
        "template_digest": digest(public_template_schema(template["schema"])),
    }


def _schedule_template_matches(defaults: dict, template: dict) -> bool:
    version = defaults.get("template_version")
    template_digest = defaults.get("template_digest")
    if version is None and template_digest is None:
        return template["schema"].get("definition_format") != "flow_v2"
    if version is None or template_digest is None:
        return False
    return version == template["version"] and template_digest == digest(
        public_template_schema(template["schema"])
    )


def eligible_queued_occurrences(
    u: UnitOfWork,
    owner: str,
    *,
    include_company: bool = False,
    enforce_catalog: bool = True,
) -> list[dict]:
    """실행할 수 없는 회차는 보존하되 다른 슬롯 사용을 막지 않는다."""
    rows = u.rows("schedules", owner_id=owner, enabled=True)
    if include_company:
        rows += u.rows("schedules", assignee_user_id=owner, enabled=True)
    schedules = {row["id"]: row for row in rows}
    version_defaults = {}
    available_templates = {}
    eligible = []
    for occurrence in u.rows("schedule_occurrences", status="queued"):
        schedule = schedules.get(occurrence["schedule_id"])
        if not schedule:
            continue
        if schedule["owner_company_id"] and not _active_company_schedule(
            u, schedule, owner
        ):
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
        company_id = schedule["owner_company_id"]
        template_key = (template_id, company_id)
        if template_key not in available_templates:
            available_templates[template_key] = template_if_enabled(
                u,
                template_id,
                owner,
                company_id=company_id,
                enforce_catalog=enforce_catalog,
            )
        template = available_templates[template_key]
        if (
            template
            and _schedule_template_matches(defaults, template)
            and (
                not company_id
                or _company_schedule_input_is_valid(u, owner, defaults, template)
            )
        ):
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


def run_for_backup_restore(
    u: UnitOfWork, source: dict, actor: str, expires_at: datetime
) -> dict:
    if source["status"] == "editing":
        require(active_slot_for_run(u, actor, source["id"]), "ACTIVE_SLOT_BUSY")
        return source
    require(source["status"] in {"approved", "finalized", "ended", "blocked"})
    company_id = source["owner_company_id"]
    owner = (
        {
            "owner_kind": "company",
            "owner_company_id": company_id,
            "assignee_user_id": actor,
        }
        if company_id
        else {"owner_id": actor}
    )
    return u.add(
        "workflow_runs",
        **owner,
        workflow_id=source["workflow_id"],
        kind="restore",
        status="ended",
        template_id=source["template_id"],
        settings_snapshot={
            "input_modes": ["direct"],
            "source_ids": [],
            "template_id": source["template_id"],
        },
        period_start=source["period_start"],
        period_end=source["period_end"],
        work_context=source["work_context"],
        completion_policy=source["completion_policy"],
        scope_values=source["scope_values"],
        assignment_epoch=1 if company_id else None,
        expires_at=expires_at,
        state_version=1,
    )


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
        work_context=old["work_context"],
        completion_policy=old["completion_policy"],
        scope_values=old["scope_values"],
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
    *,
    validate_scope: Callable[[dict, dict, datetime, datetime], None] | None = None,
) -> dict:
    context = b.get("work_context")
    policy = b.get("completion_policy")
    user_by_id(u, a, lock=True)
    owner: dict = {"owner_id": a}
    if context is not None and context["kind"] == "team":
        team = service_team(u, context["org_id"])
        if team["company_id"]:
            company_id = team["company_id"]
            authorize_company(u, company_id, a, write=True)
            require_team_member(u, context["org_id"], a, company_id=company_id)
            owner = {
                "owner_id": None,
                "owner_kind": "company",
                "owner_company_id": company_id,
                "assignee_user_id": a,
            }
        else:
            require_team_member(u, context["org_id"], a)
        require(policy != "private_finalize")
    if context is not None and context["kind"] == "company":
        company_id = context["company_id"]
        authorize_company(u, company_id, a, write=True)
        require(policy != "private_finalize")
        if org_id := context["org_id"]:
            require_team_member(u, org_id, a, company_id=company_id)
        owner = {
            "owner_id": None,
            "owner_kind": "company",
            "owner_company_id": company_id,
            "assignee_user_id": a,
        }
    elif owner.get("owner_kind") != "company" and (
        context is not None or policy is not None
    ):
        owner["owner_kind"] = "user"
    require(
        not waiting_runs(u, a)
        and not eligible_queued_occurrences(
            u,
            a,
            include_company=True,
            enforce_catalog=True,
        ),
        "ACTIVE_SLOT_BUSY",
    )
    company_id = owner.get("owner_company_id")
    template = template_if_enabled(
        u,
        b["template_id"],
        a,
        company_id=company_id,
        enforce_catalog=True,
        require_latest_public_version=True,
    )
    require(template is not None, "RESOURCE_NOT_FOUND", 404)
    if owner.get("owner_kind") == "company":
        require(template["owner_id"] is None, "RESOURCE_NOT_FOUND", 404)
    is_flow = template["schema"].get("definition_format") == "flow_v2"
    if is_flow:
        if company_id:
            calculation_plan = template["schema"].get("calculation_plan")
            require(
                isinstance(calculation_plan, dict)
                and calculation_plan.get("mode") in {"none", "declarative", "domain"},
                "INVALID_CONTENT",
                422,
            )
            require(
                set(b["input_modes"]) <= {"automatic", "direct", "recording"}
                and (("automatic" in b["input_modes"]) == bool(b["source_ids"])),
                "INVALID_CONTENT",
                422,
            )
            calculation_mode = calculation_plan["mode"]
            require(
                template["owner_company_id"] in {None, company_id}
                and calculation_mode in {"none", "declarative", "domain"}
                and policy in {None, "independent_review"}
            )
        else:
            require(b["input_modes"] == ["direct"] and not b["source_ids"])
            require(
                context in (None, {"kind": "personal"})
                and policy in {"private_finalize", "independent_review"}
            )
    elif company_id:
        require(
            bool(b["input_modes"])
            and set(b["input_modes"]) <= {"direct", "recording"}
            and not b["source_ids"],
            "INVALID_CONTENT",
            422,
        )
    for sid in b["source_ids"]:
        source = owned_source(u, a, sid)
        require(
            source["purpose"] == "input" and source["status"] == "active",
            "INVALID_STATE",
        )
    role_mappings = _role_mappings_for_run(template, b)
    start_at = (
        time_value(b["period_start"])
        if b.get("period_start")
        else u.timestamp - timedelta(days=7)
    )
    end_at = time_value(b["period_end"]) if b.get("period_end") else u.timestamp
    require(start_at < end_at, "VALIDATION_ERROR", 422)
    if is_flow:
        require(validate_scope is not None)
        validate_scope(
            template["schema"], b.get("scope_values") or {}, start_at, end_at
        )
    else:
        require(not b.get("scope_values"), "INVALID_CONTENT", 422)
    current_context = (context or {"kind": "personal"}) if context or policy else None
    w = u.add(
        "workflows",
        start_key=app.command_key,
        work_context=current_context,
        created_by=a if current_context else None,
        **owner,
    )
    preferences = settings(u, a)
    snapshot = {
        **preferences["defaults"],
        "input_modes": b["input_modes"],
        "source_ids": b["source_ids"],
        "role_mappings": role_mappings,
        "template_id": b["template_id"],
        "timezone": preferences["timezone"],
    }
    if is_flow or policy == "private_finalize" or owner.get("owner_kind") == "company":
        snapshot["output_source_ids"] = []
        snapshot["recipients"] = []
    if "title_query" in b:
        snapshot["title_query"] = b["title_query"].strip()
    r = u.add(
        "workflow_runs",
        workflow_id=w["id"],
        kind="initial",
        status="collecting",
        **owner,
        template_id=b["template_id"],
        settings_snapshot=snapshot,
        work_context=current_context,
        assignment_epoch=1 if current_context else None,
        completion_policy=(policy or "independent_review")
        if context or policy
        else None,
        scope_values=b.get("scope_values"),
        period_start=start_at,
        period_end=end_at,
        deadline_at=time_value(b["deadline_at"]) if b.get("deadline_at") else None,
        state_version=1,
    )
    acquire(u, a, r["id"], new_manual_workflow=True)
    if "automatic" in b["input_modes"]:
        from app.modules.workflow.pc import begin_collection

        begin_collection(u, r)
    return {"workflow": w, "run": r}


def end_run(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    user_by_id(u, a, lock=True)
    r = run_access(u, p["run_id"], a, True)
    require(r["status"] not in {"approved", "ended", "finalized"})
    jobs = run_jobs(u, r["id"], lock=True)
    require(
        r["status"] not in {"generating", "checking"}
        and not any(
            job["kind"] in {"transcribe", "generate_report", "check_report"}
            and job["status"] in {"pending", "running"}
            for job in jobs
        ),
        "INVALID_STATE",
        409,
        "전사 또는 보고서 처리가 끝난 후 업무를 종료하세요.",
    )
    if r["owner_company_id"]:
        u.change(
            "workflow_runs",
            {"id": r["id"]},
            status="ended",
            state_version=r["state_version"] + 1,
            assignment_epoch=r["assignment_epoch"] + 1,
        )
        release(u, a, r["id"])
        for job in jobs:
            invalidate_job(u, job)
        release_related_reservations(u, "run_id", r["id"])
        return run_by_id(u, r["id"])
    u.change("workflow_runs", {"id": r["id"]}, status="ended")
    release(u, a, r["id"])
    for j in jobs:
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
    row = owned_job(u, p["job_id"], a)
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
        if j["kind"] == "generate_report" and run["template_id"]:
            template = template_by_id(u, run["template_id"], a)
            require(
                new_template_allowed(template, enforce_catalog=True),
                "JOB_NOT_RETRYABLE",
            )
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
        **(
            {"assignee_user_id": r["assignee_user_id"]}
            if r.get("owner_company_id")
            else {}
        ),
        "config": {
            "frequency": r["frequency"],
            "timezone": r["timezone"],
            "period_rule": r["period_rule"],
            "enabled": r["enabled"],
            "defaults": r["settings_ref"],
            **r["local_rule"],
        },
    }


def schedule_values(
    u: UnitOfWork,
    owner_id: str,
    b: dict,
    *,
    enforce_catalog: bool = True,
) -> dict:
    tz(b["timezone"])
    days = b["period_rule"].get("days")
    require(
        "days" not in b["period_rule"] or (type(days) is int and 1 <= days <= 90),
        "VALIDATION_ERROR",
        422,
    )
    if reviewer := b["defaults"].get("reviewer_id"):
        context = b["defaults"].get("work_context") or {}
        require_reviewer(u, owner_id, reviewer, context.get("company_id"))
    from datetime import time

    require(b["frequency"] != "weekly" or "weekday" in b, "VALIDATION_ERROR", 422)
    require(b["frequency"] != "monthly" or "month_day" in b, "VALIDATION_ERROR", 422)
    template_id = b["defaults"].get("template_id")
    context = b["defaults"].get("work_context") or {}
    company_id = context.get("company_id") if context.get("kind") == "company" else None
    require(
        not template_id
        or template_if_enabled(
            u,
            template_id,
            owner_id,
            company_id=company_id,
            enforce_catalog=enforce_catalog,
        )
        is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )
    if template_id and b["defaults"].get("role_mappings"):
        template = template_if_enabled(
            u,
            template_id,
            owner_id,
            company_id=company_id,
            enforce_catalog=enforce_catalog,
        )
        _role_mappings_for_run(
            template,
            {
                "input_modes": b["defaults"]["input_modes"],
                "source_ids": b["defaults"].get("input_source_ids", []),
                "role_mappings": b["defaults"]["role_mappings"],
            },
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
    if row["owner_company_id"] is not None:
        return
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
    owner = {"owner_id": a}
    defaults = b["defaults"]
    context = defaults.get("work_context") or {}
    if context.get("kind") == "company":
        company_id = context["company_id"]
        _validate_company_schedule(u, a, defaults, app)
        owner = {
            "owner_kind": "company",
            "owner_company_id": company_id,
            "assignee_user_id": a,
        }
    else:
        require(
            not (
                defaults.keys() & {"work_context", "completion_policy", "scope_values"}
            )
        )
    values = schedule_values(
        u,
        a,
        b,
        enforce_catalog=True,
    )
    row = u.add("schedules", schedule_version=1, **owner, **values)
    save_schedule_version(u, row)
    return schedule_dto(row)


def _validate_company_schedule(
    u: UnitOfWork, actor: str, defaults: dict, app: Runtime
) -> None:
    context = defaults["work_context"]
    company_id = context["company_id"]
    authorize_company(u, company_id, actor, write=True)
    if org_id := context.get("org_id"):
        require_team_member(u, org_id, actor, company_id=company_id)
    require(
        not any(defaults.get(key) for key in ("output_source_ids", "recipients"))
        and defaults.get("completion_policy") in {None, "independent_review"}
    )
    template = template_if_enabled(
        u,
        defaults.get("template_id"),
        actor,
        company_id=company_id,
        enforce_catalog=True,
    )
    require(
        template
        and template["owner_id"] is None
        and template["owner_company_id"] in {None, company_id},
        "RESOURCE_NOT_FOUND",
        404,
    )
    is_flow = template["schema"].get("definition_format") == "flow_v2"
    require(is_flow or not defaults.get("scope_values"))
    if not is_flow:
        require(
            defaults.get("input_modes") == ["direct"]
            and not defaults.get("input_source_ids")
            and not defaults.get("role_mappings")
        )
        return

    plan = template["schema"].get("calculation_plan")
    require(isinstance(plan, dict), "VALIDATION_ERROR", 422)
    require(
        plan.get("mode") in {"none", "declarative", "domain"}, "VALIDATION_ERROR", 422
    )
    require(_company_schedule_input_is_valid(u, actor, defaults, template))
    if defaults.get("input_modes") == ["automatic"]:
        from app.modules.settings import require_active_company_pc_input_designation

        for source_id in defaults["input_source_ids"]:
            source = owned_source(u, actor, source_id)
            if source["kind"] == "pc":
                require_active_company_pc_input_designation(
                    u, actor, company_id, source_id
                )
    scope_values = defaults.get("scope_values") or {}
    period_start, period_end = _schedule_scope_bounds(
        template, scope_values, u.timestamp
    )
    _validate_flow_schedule_scope(template, scope_values, period_start, period_end)


def _schedule_scope_bounds(
    template: dict, scope_values: dict, reference: datetime
) -> tuple[datetime, datetime]:
    """Resolve the calendar period required by a domain template."""
    schema = template["schema"]
    plan = schema.get("calculation_plan") or {}
    zone = ZoneInfo("Asia/Seoul")
    from app.modules.report.flow_body import validate_inline

    if plan.get("mode") == "domain":
        validate_inline(schema["scope_schema"], scope_values)
    if plan.get("mode") == "domain" and "month" in scope_values:
        try:
            first = date.fromisoformat(scope_values["month"] + "-01")
        except ValueError, TypeError:
            raise AppError("INVALID_CONTENT", 422) from None
        following = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        return datetime.combine(first, time(), zone), datetime.combine(
            following, time(), zone
        )
    if plan.get("mode") == "domain" and "report_date" in scope_values:
        try:
            day = date.fromisoformat(scope_values["report_date"])
        except ValueError, TypeError:
            raise AppError("INVALID_CONTENT", 422) from None
        if schema.get("template_key") == "D04-03":
            return datetime(day.year, 1, 1, tzinfo=zone), datetime.combine(
                day, time(8), zone
            )
        monday = day - timedelta(days=day.weekday())
        return datetime.combine(
            monday - timedelta(days=7), time(), zone
        ), datetime.combine(monday, time(), zone)
    return reference - timedelta(days=7), reference


def _occurrence_domain_scope(
    template: dict, values: dict, scheduled_at: datetime
) -> tuple[dict, datetime, datetime] | None:
    """Resolve calendar scope afresh for each scheduled occurrence."""
    plan = template["schema"].get("calculation_plan") or {}
    if plan.get("mode") != "domain":
        return None
    local = scheduled_at.astimezone(ZoneInfo("Asia/Seoul"))
    resolved = dict(values)
    if "month" in resolved:
        previous_month = local.date().replace(day=1) - timedelta(days=1)
        resolved["month"] = previous_month.strftime("%Y-%m")
    elif "report_date" in resolved:
        resolved["report_date"] = local.date().isoformat()
    else:
        return None
    start, end = _schedule_scope_bounds(template, resolved, scheduled_at)
    return resolved, start, end


def _validate_flow_schedule_scope(
    template: dict, scope_values: dict, period_start: datetime, period_end: datetime
) -> None:
    from app.modules.report.domain_calculations import validate_scope

    definition = template["schema"]
    plan = definition.get("calculation_plan")
    require(
        isinstance(plan, dict)
        and plan.get("mode") in {"none", "declarative", "domain"},
        "INVALID_CONTENT",
        422,
    )
    validate_scope(definition, scope_values, period_start, period_end)


def schedule_access(
    u: UnitOfWork,
    schedule_id: str,
    actor: str,
    *,
    allow_company: bool,
    write: bool = False,
) -> dict:
    row = u.get("schedules", schedule_id)
    if not (company_id := row["owner_company_id"]):
        return u.owner("schedules", schedule_id, actor, lock=write)
    require(allow_company, "RESOURCE_NOT_FOUND", 404)
    _, member = authorize_company(u, company_id, actor, write=write)
    row = u.get("schedules", schedule_id, lock=write)
    require(
        row["assignee_user_id"] == actor or (not write and member["is_admin"]),
        "RESOURCE_NOT_FOUND",
        404,
    )
    return row


def pause_company_schedule(u: UnitOfWork, schedule: dict) -> None:
    u.change(
        "schedules",
        {"id": schedule["id"]},
        enabled=False,
        schedule_version=schedule["schedule_version"] + 1,
    )
    for occurrence in u.rows(
        "schedule_occurrences", schedule_id=schedule["id"], lock=True
    ):
        if occurrence["status"] in {"scheduled", "queued"}:
            u.change(
                "schedule_occurrences", {"id": occurrence["id"]}, status="cancelled"
            )


def pause_company_assignee_schedules(
    u: UnitOfWork, company_id: str, actor: str, *, org_id: str | None = None
) -> None:
    for schedule in u.rows(
        "schedules", owner_company_id=company_id, assignee_user_id=actor, lock=True
    ):
        context = schedule["settings_ref"]["work_context"]
        if org_id is None or context.get("org_id") == org_id:
            pause_company_schedule(u, schedule)


def company_schedule(
    u: UnitOfWork, company_id: str, schedule_id: str, *, lock: bool = False
) -> dict:
    row = u.one("schedules", id=schedule_id, owner_company_id=company_id, lock=lock)
    require(row is not None, "RESOURCE_NOT_FOUND", 404)
    return row


def company_schedule_summary(row: dict) -> dict:
    return dto(
        "CompanyScheduleSummary",
        row,
        schedule_id=row["id"],
        status="active" if row["enabled"] else "paused",
    )


def reassign_company_schedule(u: UnitOfWork, schedule: dict, new_assignee: str) -> dict:
    pause_company_schedule(u, schedule)
    u.change(
        "schedules",
        {"id": schedule["id"]},
        assignee_user_id=new_assignee,
        settings_ref={
            **schedule["settings_ref"],
            "input_modes": ["direct"],
            "input_source_ids": [],
            "role_mappings": [],
            "output_source_ids": [],
            "recipients": [],
        },
    )
    return company_schedule_summary(u.get("schedules", schedule["id"]))


def _replace_occurrence_template(
    u: UnitOfWork, schedule: dict, occurrence: dict, defaults: dict
) -> None:
    actor = _schedule_actor(schedule)
    company_id = schedule["owner_company_id"]
    template = template_if_enabled(
        u, defaults["template_id"], actor, company_id=company_id, enforce_catalog=True
    )
    require(template is not None, "RESOURCE_NOT_FOUND", 404)
    prior_defaults = _occurrence_defaults(u, schedule, occurrence)
    snapshot = dict(
        occurrence["settings_snapshot"] or prior_defaults or schedule["settings_ref"]
    )
    if schedule["owner_company_id"] is not None:
        for key in (
            "template_version",
            "template_digest",
            "scope_values",
            "role_mappings",
            "input_modes",
            "input_source_ids",
            "title_query",
        ):
            snapshot.pop(key, None)
            if key in defaults:
                snapshot[key] = defaults[key]
    else:
        snapshot.pop("template_version", None)
        snapshot.pop("template_digest", None)
    snapshot["template_id"] = template["id"]
    changes = {}
    if template["schema"].get("definition_format") == "flow_v2":
        snapshot.update(_schedule_template_snapshot(u, defaults, actor, company_id))
        resolved = _occurrence_domain_scope(
            template, snapshot.get("scope_values") or {}, occurrence["scheduled_at"]
        )
        if resolved:
            scope, start, end = resolved
            snapshot["scope_values"] = scope
            changes.update(period_start=start, period_end=end)
    u.change(
        "schedule_occurrences",
        {"id": occurrence["id"]},
        template_override_id=template["id"],
        template_override_missing=False,
        settings_snapshot=snapshot,
        **changes,
    )


def update_schedule(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    allow_company = True
    schedule_access(u, p["schedule_id"], a, allow_company=allow_company)
    user_by_id(u, a, lock=True)
    r = schedule_access(u, p["schedule_id"], a, allow_company=allow_company, write=True)
    require(
        r["schedule_version"] == b["expected_schedule_version"],
        "SCHEDULE_VERSION_CONFLICT",
    )
    defaults = b["config"]["defaults"]
    if r["owner_company_id"] is not None:
        require(defaults.get("work_context") == r["settings_ref"]["work_context"])
        _validate_company_schedule(u, a, defaults, app)
    else:
        require(
            not (
                defaults.keys() & {"work_context", "completion_policy", "scope_values"}
            )
        )
    values = schedule_values(
        u,
        a,
        b["config"],
        enforce_catalog=True,
    )
    selected_template = defaults.get("template_id")
    if b.get("apply_template_to_pending", False):
        require(bool(selected_template), "VALIDATION_ERROR", 422)
    save_schedule_version(u, r)
    register_occurrences(
        u, owner_id=a, schedule_id=r["id"] if r["owner_company_id"] else None
    )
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
                if r["owner_company_id"]:
                    _replace_occurrence_template(u, r, occurrence, defaults)
                    continue
                # 개인 일정도 flow_v2 양식의 고정 버전 정보를 회차에 저장해야
                # 재선택 안내와 자동 실행 적격성 검사가 같은 양식을 확인한다.
                _replace_occurrence_template(
                    u,
                    {**r, "owner_company_id": None},
                    occurrence,
                    defaults,
                )
    row = u.get("schedules", r["id"])
    save_schedule_version(u, row)
    return schedule_dto(row)


def list_schedules(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    rows = u.rows("schedules", owner_id=a)
    rows += [
        row
        for company_id, is_admin in company_workflow_scopes(u, a).items()
        for row in u.rows(
            "schedules",
            owner_company_id=company_id,
            **({} if is_admin else {"assignee_user_id": a}),
        )
    ]
    return page([schedule_dto(row) for row in rows], q)


def occurrence_dto(u: UnitOfWork, r: dict, *, enforce_catalog: bool = True) -> dict:
    w = u.one("workflows", occurrence_id=r["id"])
    needs_template = False
    if r["status"] in {"scheduled", "queued"}:
        schedule = u.one("schedules", id=r["schedule_id"])
        defaults = _occurrence_defaults(u, schedule, r) if schedule else None
        template = (
            template_if_enabled(
                u,
                defaults.get("template_id"),
                schedule["assignee_user_id"] or schedule["owner_id"],
                company_id=schedule["owner_company_id"],
                enforce_catalog=enforce_catalog,
            )
            if defaults
            else None
        )
        needs_template = not (
            defaults and template and _schedule_template_matches(defaults, template)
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
    schedule_access(u, p["schedule_id"], a, allow_company=True)
    return page(
        [
            occurrence_dto(
                u,
                r,
                enforce_catalog=True,
            )
            for r in u.rows("schedule_occurrences", schedule_id=p["schedule_id"])
        ],
        q,
    )


def cancel_occurrence(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    r = u.get("schedule_occurrences", p["occurrence_id"])
    schedule_access(u, r["schedule_id"], a, allow_company=True, write=True)
    r = u.get("schedule_occurrences", r["id"], lock=True)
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


def _active_company_schedule(
    u: UnitOfWork, schedule: dict, actor: str, *, lock: bool = False
) -> bool:
    if not schedule["enabled"] or not actor:
        return False
    company_id = schedule["owner_company_id"]
    try:
        company, _ = authorize_company(u, company_id, actor, write=lock)
        if company["status"] != "active":
            return False
        if org_id := schedule["settings_ref"]["work_context"].get("org_id"):
            require_team_member(u, org_id, actor, company_id=company_id)
    except AppError as error:
        if error.status not in {404, 409}:
            raise
        return False
    return True


def register_occurrences(
    u: UnitOfWork,
    *,
    owner_id: str | None = None,
    schedule_id: str | None = None,
) -> None:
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

    filters = (
        {"id": schedule_id}
        if schedule_id
        else {"owner_id": owner_id}
        if owner_id
        else {}
    )
    candidates = u.rows("schedules", enabled=True, **filters)
    u.lock_users(*(_schedule_actor(candidate) for candidate in candidates))
    schedules = []
    for candidate in sorted(
        candidates, key=lambda row: (row["owner_company_id"] or "", row["id"])
    ):
        actor = _schedule_actor(candidate)
        if not actor or user_by_id(u, actor)["status"] != "active":
            continue
        if candidate["owner_company_id"] and not _active_company_schedule(
            u, candidate, actor, lock=True
        ):
            continue
        current = u.one("schedules", id=candidate["id"], lock=True)
        if current and current["enabled"] and _schedule_actor(current) == actor:
            schedules.append(current)
    seq = queue_sequence(u) - 1
    for s in schedules:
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
                    snapshot = s["settings_ref"]
                    if s["owner_company_id"]:
                        template = template_if_enabled(
                            u,
                            snapshot.get("template_id"),
                            _schedule_actor(s),
                            company_id=s["owner_company_id"],
                            enforce_catalog=True,
                        )
                        if (
                            template
                            and template["schema"].get("definition_format") == "flow_v2"
                        ):
                            resolved = _occurrence_domain_scope(
                                template, snapshot.get("scope_values") or {}, when
                            )
                            if resolved:
                                values, period_start, period_end = resolved
                                snapshot = {**snapshot, "scope_values": values}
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
                        settings_snapshot=(
                            {
                                **snapshot,
                                **_schedule_template_snapshot(
                                    u,
                                    s["settings_ref"],
                                    _schedule_actor(s),
                                    s["owner_company_id"],
                                ),
                            }
                            if s["owner_company_id"]
                            else None
                        ),
                    )
                    previous_occurrence = when
                    u.bump(_schedule_actor(s))
            day += timedelta(days=1)
    return


def _schedule_actor(schedule: dict) -> str | None:
    return schedule["assignee_user_id"] or schedule["owner_id"]


def activate_occurrences(
    u: UnitOfWork,
    app: Runtime,
    activate_edit: Callable[[UnitOfWork, dict], bool],
    generate: Callable[[UnitOfWork, str, Runtime], None],
    input_recovery: Callable[[UnitOfWork, str, str, str], None],
) -> None:
    from app.modules.workflow.pc import begin_collection

    enforce_catalog = True

    for o in sorted(
        u.rows("schedule_occurrences", status="queued"),
        key=lambda x: (x["scheduled_at"], x["registration_order"]),
    ):
        s = u.one("schedules", id=o["schedule_id"])
        if not s:
            continue
        a = _schedule_actor(s)
        if not a or user_by_id(u, a, lock=True)["status"] != "active":
            continue
        company_id = s["owner_company_id"]
        if company_id and not _active_company_schedule(u, s, a, lock=True):
            continue
        s = u.one("schedules", id=o["schedule_id"], lock=True)
        o = u.one("schedule_occurrences", id=o["id"], lock=True)
        if (
            not s
            or not s["enabled"]
            or not o
            or o["status"] != "queued"
            or _schedule_actor(s) != a
        ):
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
        template = template_if_enabled(
            u,
            defaults.get("template_id"),
            a,
            company_id=company_id,
            enforce_catalog=enforce_catalog,
        )
        if not template:
            continue
        is_flow = template["schema"].get("definition_format") == "flow_v2"
        scope = {"owner_id": a}
        if company_id:
            if (
                template["owner_id"]
                or template["owner_company_id"] not in {None, company_id}
                or not _schedule_template_matches(defaults, template)
            ):
                continue
            if not _company_schedule_input_is_valid(u, a, defaults, template):
                continue
            scope = {
                "owner_kind": "company",
                "owner_company_id": company_id,
                "assignee_user_id": a,
                "work_context": defaults["work_context"],
            }
        if is_flow:
            try:
                _validate_flow_schedule_scope(
                    template,
                    defaults.get("scope_values") or {},
                    o["period_start"],
                    o["period_end"],
                )
            except AppError as error:
                if error.status == 422:
                    continue
                raise
        w = u.add(
            "workflows",
            start_key=f"occurrence:{o['id']}",
            occurrence_id=o["id"],
            created_by=a if company_id else None,
            **scope,
        )
        modes = defaults["input_modes"]
        source_ids = defaults["input_source_ids"]
        snapshot = {
            **defaults,
            "input_modes": modes,
            "source_ids": source_ids,
            "template_id": template["id"],
            "timezone": o["timezone"],
        }
        if is_flow:
            snapshot["scope_values"] = defaults.get("scope_values") or {}
        run = u.add(
            "workflow_runs",
            workflow_id=w["id"],
            kind="initial",
            status="collecting",
            template_id=template["id"],
            settings_snapshot=snapshot,
            period_start=o["period_start"],
            period_end=o["period_end"],
            state_version=1,
            assignment_epoch=1 if company_id else None,
            completion_policy="independent_review" if company_id else None,
            **({"scope_values": defaults.get("scope_values") or {}} if is_flow else {}),
            **scope,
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
        if company_id and "automatic" in modes and all(valid_sources):
            try:
                with u.connection.begin_nested():
                    begin_collection(u, run)
                    u.change(
                        "workflow_runs",
                        {"id": run["id"]},
                        input_selection_closed_at=u.timestamp,
                    )
            except AppError:
                block_collection(u, run)
        elif company_id:
            u.change(
                "workflow_runs",
                {"id": run["id"]},
                status="blocked",
                blocked_stage="input_collection",
            )
            input_recovery(u, a, w["id"], run["id"])
        elif "automatic" in modes and all(valid_sources):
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
        actor = run["assignee_user_id"] or run["owner_id"]
        if not actor:
            continue
        queued = eligible_queued_occurrences(
            u,
            actor,
            include_company=True,
            enforce_catalog=enforce_catalog,
        )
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


def resource_run_ids(
    u: UnitOfWork,
    resource_kind: Literal["document", "transcript"],
    version_ids: Sequence[str],
) -> tuple[str, ...] | None:
    """Find runs whose immutable generation snapshot references these versions.

    ``None`` means a stored snapshot could not be parsed safely.
    """
    if isinstance(version_ids, str) or any(
        not isinstance(version_id, str) for version_id in version_ids
    ):
        return None
    if resource_kind not in {"document", "transcript"}:
        raise ValueError("확인할 수 없는 고정 입력 종류입니다.")
    wanted = set(version_ids)
    if not wanted:
        return ()
    run_ids = set()
    for run in u.rows("workflow_runs", live=False):
        snapshot = run.get("generation_input_snapshot")
        if snapshot is None:
            continue
        if not isinstance(snapshot, dict) or not isinstance(
            snapshot.get("inputs"), list
        ):
            return None
        for frozen_input in snapshot["inputs"]:
            if not isinstance(frozen_input, dict):
                return None
            if frozen_input.get("kind") not in {"document", "transcript"}:
                return None
            version_id = frozen_input.get("version_id")
            if not isinstance(version_id, str):
                return None
            if frozen_input["kind"] == resource_kind and version_id in wanted:
                run_ids.add(run["id"])
    return tuple(sorted(run_ids))


def all_personal_runs(u: UnitOfWork, run_ids: Sequence[str], owner_id: str) -> bool:
    """Require every referenced run to declare the same personal owner."""
    if not run_ids or any(not isinstance(run_id, str) for run_id in run_ids):
        return False
    ids = set(run_ids)
    try:
        if any(str(UUID(identity)) != identity for identity in ids):
            return False
    except ValueError:
        return False
    runs = u.personal_run_contexts(ids)
    if len(runs) != len(ids):
        return False
    for run in runs:
        context = run["work_context"]
        if (
            run["owner_id"] != owner_id
            or run["owner_company_id"] is not None
            or not isinstance(context, dict)
            or context.get("kind") != "personal"
            or context.get("org_id") is not None
            or context.get("company_id") is not None
            or run["workflow_owner"] != owner_id
            or run["workflow_company"] is not None
            or run["workflow_context"] != context
        ):
            return False
    return True
