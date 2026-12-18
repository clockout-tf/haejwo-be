"""서로 다른 회사 소속 팀의 AI 실행권 직렬화를 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

from app.modules.workflow.ai_usage import reserve
from app.modules.workflow.jobs import claim_job
from app.modules.workflow.service import register_job
from app.platform.database.store import UnitOfWork
from tests.test_company_ai_budget import INPUT_ESTIMATE, OUTPUT_LIMIT, PRICING

pytest_plugins = ("tests.test_company_ai_budget",)


def _create_pending_team_job(engine, company_id: str, actor_id: str, team_id: str):
    with engine.begin() as connection:
        unit = UnitOfWork(connection)
        context = {"kind": "team", "org_id": team_id}
        workflow = unit.add(
            "workflows",
            owner_id=None,
            owner_kind="company",
            owner_company_id=company_id,
            assignee_user_id=actor_id,
            created_by=actor_id,
            start_key=f"company-team-budget:{uuid4()}",
            work_context=context,
        )
        run = unit.add(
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
            period_start=unit.timestamp,
            period_end=unit.timestamp + timedelta(days=1),
            state_version=1,
            work_context=context,
        )
        job = register_job(
            unit,
            "generate_report",
            str(uuid4()),
            actor_id,
            run_id=run["id"],
            workflow_id=workflow["id"],
        )
        return {
            "id": job["id"],
            "run_id": run["id"],
            "team_id": team_id,
            "actor_id": actor_id,
        }


def test_서로다른_팀의_AI_실행권은_회사단위로_직렬화된다(company_budget_case):
    engine, config, actors, company_id, _, team_ids = company_budget_case
    pending_jobs = [
        _create_pending_team_job(engine, company_id, actor_id, team_ids[actor_id])
        for actor_id in actors[:2]
    ]
    with engine.begin() as connection:
        unit = UnitOfWork(connection)
        team_contexts = [
            unit.get("workflow_runs", job["run_id"])["work_context"]
            for job in pending_jobs
        ]
    assert [context["org_id"] for context in team_contexts] == [
        pending_jobs[0]["team_id"],
        pending_jobs[1]["team_id"],
    ]
    assert all(context["kind"] == "team" for context in team_contexts)

    barrier = Barrier(2)

    def claim_concurrently(job):
        with engine.begin() as connection:
            unit = UnitOfWork(connection)
            barrier.wait(timeout=5)
            return claim_job(
                unit,
                job["id"],
                "company-team-budget-test",
                ai_adapter_selected=True,
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(claim_concurrently, pending_jobs))

    claimed = [(job, claim) for job, claim in zip(pending_jobs, claims) if claim]
    unclaimed = [(job, claim) for job, claim in zip(pending_jobs, claims) if not claim]
    assert len(claimed) == 1
    assert len(unclaimed) == 1

    winning_job, claim = claimed[0]
    with engine.begin() as connection:
        reserve(
            UnitOfWork(connection),
            claim,
            INPUT_ESTIMATE,
            OUTPUT_LIMIT,
            PRICING,
            config,
        )
    with engine.begin() as connection:
        unit = UnitOfWork(connection)
        winning_attempt = unit.get("job_attempts", claim["attempt_id"])
        losing_job = unit.get("jobs", unclaimed[0][0]["id"])
        losing_attempts = unit.rows("job_attempts", job_id=losing_job["id"])
    assert winning_job["actor_id"] == claim["actor_user_id"]
    assert winning_attempt["usage_state"] == "reserved"
    assert winning_attempt["usage_company_id"] == company_id
    assert winning_attempt["usage_user_id"] is None
    assert losing_job["status"] == "pending"
    assert losing_attempts == []
