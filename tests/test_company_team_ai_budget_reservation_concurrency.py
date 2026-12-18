"""두 회사 팀의 예산 예약과 중복 정산을 저장소 경계에서 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

from app.modules.workflow.ai_usage import record_usage, reserve
from app.modules.workflow.service import register_job
from app.platform.database.store import UnitOfWork
from tests.test_company_ai_budget import (
    INPUT_ESTIMATE,
    OUTPUT_LIMIT,
    PRICING,
    REQUEST_COST,
    _attempt,
    _set_company_budget,
)

pytest_plugins = ("tests.test_company_ai_budget",)


def _new_running_team_job(engine, company_id, actor_id, team_id):
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        context = {"kind": "team", "org_id": team_id}
        workflow = u.add(
            "workflows",
            owner_id=None,
            owner_kind="company",
            owner_company_id=company_id,
            assignee_user_id=actor_id,
            created_by=actor_id,
            start_key=f"team-reservation:{uuid4()}",
            work_context=context,
        )
        run = u.add(
            "workflow_runs",
            workflow_id=workflow["id"],
            owner_id=None,
            owner_kind="company",
            owner_company_id=company_id,
            assignee_user_id=actor_id,
            assignment_epoch=1,
            kind="manual",
            status="running",
            settings_snapshot={},
            period_start=u.timestamp,
            period_end=u.timestamp + timedelta(days=1),
            state_version=1,
            work_context=context,
        )
        job = register_job(
            u,
            "generate_report",
            str(uuid4()),
            actor_id,
            workflow_id=workflow["id"],
            run_id=run["id"],
        )
        u.change(
            "jobs",
            {"id": job["id"]},
            status="running",
            attempt_count=1,
            lease_epoch=1,
            lease_owner="company-budget-test-worker",
            lease_until=u.timestamp + timedelta(minutes=3),
        )
        attempt = u.add(
            "job_attempts",
            job_id=job["id"],
            recovery_round=0,
            attempt_no=1,
            lease_epoch=1,
            started_at=u.timestamp,
            usage_user_id=None,
            usage_company_id=company_id,
            usage_actor_user_id=actor_id,
            usage_state="not_started",
        )
        return {
            "id": job["id"],
            "attempt_id": attempt["id"],
            "lease_epoch": 1,
            "owner_company_id": company_id,
            "actor_user_id": actor_id,
            "run_id": run["id"],
        }


def test_서로다른_회사팀의_동시예약은_회사귀속을_유지하고_정산은_멱등이다(
    company_budget_case,
):
    engine, config, actors, company_id, _, team_ids = company_budget_case
    _set_company_budget(config, company_id, REQUEST_COST * 4, REQUEST_COST * 4)
    jobs = [
        _new_running_team_job(engine, company_id, actor_id, team_ids[actor_id])
        for actor_id in actors[:2]
    ]

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        contexts = [
            u.get("workflow_runs", job["run_id"])["work_context"] for job in jobs
        ]
    assert {context["org_id"] for context in contexts} == {
        team_ids[actors[0]],
        team_ids[actors[1]],
    }
    assert all(context["kind"] == "team" for context in contexts)

    barrier = Barrier(2)

    def reserve_team_job(job):
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            barrier.wait(timeout=5)
            reserve(u, job, INPUT_ESTIMATE, OUTPUT_LIMIT, PRICING, config)
        return job["attempt_id"]

    with ThreadPoolExecutor(max_workers=2) as executor:
        reserved_attempt_ids = list(executor.map(reserve_team_job, jobs))

    assert set(reserved_attempt_ids) == {job["attempt_id"] for job in jobs}
    reserved = [_attempt(engine, job) for job in jobs]
    assert all(attempt["usage_state"] == "reserved" for attempt in reserved)
    assert all(attempt["usage_company_id"] == company_id for attempt in reserved)
    assert all(attempt["usage_user_id"] is None for attempt in reserved)
    assert [attempt["usage_actor_user_id"] for attempt in reserved] == actors[:2]
    assert sum(attempt["reserved_cost_microusd"] for attempt in reserved) == (
        REQUEST_COST * 2
    )

    result_refs = [f"synthetic-provider-result-{job['id']}" for job in jobs]
    for job, result_ref in zip(jobs, result_refs, strict=True):
        with engine.begin() as connection:
            assert record_usage(UnitOfWork(connection), job, 10, 0, result_ref)
        settled = _attempt(engine, job)
        assert settled["usage_state"] == "confirmed"
        assert settled["actual_cost_microusd"] == 100

        with engine.begin() as connection:
            assert record_usage(UnitOfWork(connection), job, 10, 0, result_ref)
        duplicate = _attempt(engine, job)
        assert duplicate["actual_cost_microusd"] == settled["actual_cost_microusd"]
        assert duplicate["provider_result_ref"] == settled["provider_result_ref"]

    final_attempts = [_attempt(engine, job) for job in jobs]
    assert all(attempt["usage_state"] == "confirmed" for attempt in final_attempts)
    assert sum(attempt["actual_cost_microusd"] for attempt in final_attempts) == 200
    assert all(attempt["usage_company_id"] == company_id for attempt in final_attempts)
    assert all(attempt["usage_user_id"] is None for attempt in final_attempts)
