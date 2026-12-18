"""회사 AI 작업 claim의 예산 설정과 사용량 귀속을 검증한다."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.modules.workflow.service import register_job
from app.platform.database.store import UnitOfWork
from app.workers import engine as worker_engine
from tests.test_company_ai_budget import company_budget_case

__all__ = ["company_budget_case"]


def _register_company_team_job(engine, company_id, actor_id, team_id, kind):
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
            start_key=f"company-ai-worker:{uuid4()}",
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
            period_end=u.timestamp.replace(year=u.timestamp.year + 1),
            state_version=1,
            work_context=context,
        )
        job = register_job(
            u,
            kind,
            str(uuid4()),
            actor_id,
            workflow_id=workflow["id"],
            run_id=run["id"],
        )
        return job["id"]


def _load_job_and_attempt(engine, job_id):
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", job_id)
        attempt = u.one("job_attempts", job_id=job_id)
        return job, attempt


@pytest.mark.parametrize("kind", ["generate_report", "check_report"])
def test_회사_일월_예산이_설정되면_회사_AI_작업을_claim한다(company_budget_case, kind):
    engine, config, actors, company_id, _, teams = company_budget_case
    runtime = SimpleNamespace(
        engine=engine,
        config=config.model_copy(update={"ai_adapter": "openai"}),
    )
    job_id = _register_company_team_job(
        engine, company_id, actors[1], teams[actors[1]], kind
    )

    claimed = worker_engine.claim(runtime, job_id, "company-ai-test-worker")

    job, attempt = _load_job_and_attempt(engine, job_id)
    assert claimed is not None, f"{job['status']}: {job['error_code']}"
    assert claimed["ai_adapter_selected"]
    assert job["owner_company_id"] == company_id
    assert attempt["usage_company_id"] == company_id
    assert attempt["usage_actor_user_id"] == actors[1]
    assert attempt["usage_user_id"] is None
    assert attempt["usage_state"] == "not_started"
    assert attempt["effect_started_at"] is None
    assert attempt["reserved_cost_microusd"] is None


@pytest.mark.parametrize(
    "missing_limit",
    [
        "daily_limit_microusd",
        "monthly_limit_microusd",
    ],
)
def test_회사_일월_예산_중_하나가_없으면_외부호출없이_실패시킨다(
    company_budget_case, missing_limit
):
    engine, config, actors, company_id, _, teams = company_budget_case
    runtime_config = config.model_copy(update={"ai_adapter": "openai"})
    runtime_config.ai_company_budgets = {
        **runtime_config.ai_company_budgets,
        company_id: runtime_config.ai_company_budgets[company_id].model_copy(
            update={missing_limit: None}
        ),
    }
    runtime = SimpleNamespace(engine=engine, config=runtime_config)
    job_id = _register_company_team_job(
        engine,
        company_id,
        actors[1],
        teams[actors[1]],
        "generate_report",
    )

    claimed = worker_engine.claim(runtime, job_id, "company-ai-test-worker")

    assert claimed is None
    job, attempt = _load_job_and_attempt(engine, job_id)
    assert job["status"] == "blocked"
    assert job["error_code"] == "COMPANY_AI_BUDGET_CONFIG_UNAVAILABLE"
    assert job["error_info"]["resolution_owner"] == "operator"
    assert not job["error_info"]["retryable"]
    assert attempt["usage_state"] == "not_started"
    assert attempt["effect_started_at"] is None
    assert attempt["reserved_cost_microusd"] is None


def test_회사_예산이_없어도_회사_구성원의_개인_AI_작업은_개인예산으로_claim한다(
    company_budget_case,
):
    engine, config, actors, _, _, _ = company_budget_case
    runtime_config = config.model_copy(
        update={
            "ai_adapter": "openai",
            "ai_company_budgets": {},
        }
    )
    runtime = SimpleNamespace(engine=engine, config=runtime_config)
    with engine.begin() as connection:
        job = register_job(
            UnitOfWork(connection),
            "generate_report",
            str(uuid4()),
            actors[0],
        )

    claimed = worker_engine.claim(runtime, job["id"], "personal-ai-test-worker")

    assert claimed is not None
    job_row, attempt = _load_job_and_attempt(engine, job["id"])
    assert job_row["owner_company_id"] is None
    assert attempt["usage_company_id"] is None
    assert attempt["usage_user_id"] == actors[0]
    assert attempt["usage_state"] == "not_started"
