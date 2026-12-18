"""회사 AI 등록과 필수 공통 정책의 미연결 차단을 검증한다."""

import json
from pathlib import Path
from uuid import uuid4

from app.core.config import CompanyAIBudget
from app.modules.settings.templates import register_template
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork
from app.platform.openai_report import OpenAIReportAdapter
from app.workers.engine import execute
from tests.test_company_workflows import (
    _create,
    _set_company_member,
    company_case,
)

__all__ = ["company_case"]


def _production_config(runtime, company_id: str):
    return runtime.config.model_copy(
        update={
            "use_test_adapters": False,
            "ai_adapter": "openai",
            "openai_api_key": "local-no-network-test-adapter",
            "ai_context_limit": 100_000,
            "review_ai_context_limit": 100_000,
            "ai_input_price_microusd_per_million": 1_000,
            "ai_output_price_microusd_per_million": 1_000,
            "ai_daily_cost_limit_microusd": 300_000,
            "ai_monthly_cost_limit_microusd": 300_000,
            "ai_company_budgets": {
                company_id: CompanyAIBudget(
                    daily_limit_microusd=300_000,
                    monthly_limit_microusd=300_000,
                )
            },
        }
    )


def _register_generation(runtime, template, run_id: str, actor_id: str) -> dict:
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", run_id)
        u.change("workflow_runs", {"id": run_id}, status="generating")
        run = u.get("workflow_runs", run_id)
        workflow.register_frozen_generation(u, run, [], template, [], runtime)
        job = u.one("jobs", run_id=run_id, kind="generate_report")
        assert job is not None
        assert job["actor_user_id"] == actor_id
        return job


def _start_company_generation(request, ids, runtime):
    company = _create(request, ids["alice"], f"회사 등록 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    native = Path(__file__).parents[1] / "docs" / "approved_report_templates"
    definition = json.loads(
        (native / "definitions" / "weekly_report.json").read_bytes()
    )
    with runtime.engine.begin() as connection:
        template = register_template(
            UnitOfWork(connection),
            definition["template_key"],
            definition["version"],
            definition["schema"],
            markdown_data=(native / "01_weekly_report.md").read_bytes(),
            docx_data=(native / "01_weekly_report.docx").read_bytes(),
            storage=runtime.storage,
        )
    started = request(
        "bob",
        "POST",
        "/workflows",
        json={
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["direct"],
        },
    )
    assert started.status_code == 201, started.text
    return company, template, started.json()["data"]["run"]["id"]


def test_회사_실제_AI_설정은_생성_작업을_대기열에_등록한다(company_case):
    request, ids, runtime = company_case
    company, template, run_id = _start_company_generation(request, ids, runtime)
    runtime.config = _production_config(runtime, company["id"])

    job = _register_generation(runtime, template, run_id, ids["bob"])

    assert job["status"] == "pending"
    assert job["owner_company_id"] == company["id"]
    with runtime.engine.begin() as connection:
        assert UnitOfWork(connection).one("job_attempts", job_id=job["id"]) is None


def test_공통_정책_모듈을_가져올_수_없으면_예약과_AI_호출을_차단한다(
    company_case, monkeypatch
):
    request, ids, runtime = company_case
    company, template, run_id = _start_company_generation(request, ids, runtime)
    runtime.config = _production_config(runtime, company["id"])
    job = _register_generation(runtime, template, run_id, ids["bob"])

    class ProviderSpy(OpenAIReportAdapter):
        def __init__(self, active_config):
            super().__init__(active_config)
            self.calls = 0

        def _call(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("missing shared policy must block before provider")

    provider = ProviderSpy(runtime.config)
    runtime.adapters.llm = provider
    from app.use_cases import classification_flow
    from app.workers import processing

    with monkeypatch.context() as scoped_patch:
        scoped_patch.setattr(classification_flow, "authorize_ai_job", None)
        scoped_patch.setattr(processing, "authorize_ai_job", None)
        assert not execute(runtime, job["id"])
    assert provider.calls == 0
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("jobs", job["id"])
        attempts = u.rows("job_attempts", job_id=job["id"])
    assert failed["error_code"] == "AI_POLICY_BLOCKED"
    assert all(
        attempt["usage_state"] not in {"reserved", "confirmed", "unknown"}
        and attempt["reserved_cost_microusd"] is None
        and attempt["actual_cost_microusd"] is None
        for attempt in attempts
    )
