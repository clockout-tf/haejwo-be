"""독립 개인 사용자의 계산형 보고서 생명주기와 개인 예산 귀속을 검증한다."""

import json

from app.modules.report import AIResponse
from app.platform.database.store import UnitOfWork
from app.platform.openai_report import OpenAIReportAdapter
from tests.test_company_team_personal_ai_lifecycle import (
    _complete_report_lifecycle,
    _prepare_run,
    _register_public_template,
)

pytest_plugins = ["tests.test_company_workflows"]


class PersonalCalculationAdapter:
    """Schema-valid response adapter that never opens a network connection."""

    def __init__(self):
        self.call_roles: list[str] = []

    def _call(
        self,
        model,
        payload,
        schema,
        instruction,
        *,
        budget_role="generation",
        on_request_started=None,
    ):
        self.call_roles.append(budget_role)
        if on_request_started:
            on_request_started()
        if budget_role == "review":
            value = {"findings": []}
        else:
            contract = payload["template"]
            authored_schema = contract["authored_schema"]
            properties = authored_schema["properties"]
            field_ids = list(
                dict.fromkeys([*authored_schema.get("required", []), "analysis"])
            )
            evidence_key = next(iter(contract["evidence"]))

            def value_for(field_id):
                field_type = properties[field_id]["type"]
                if field_type == "string":
                    return "개인 계산 보고서 초안"
                if field_type == "integer":
                    return 1
                if field_type == "object":
                    return {"order": [], "rows": {}}
                raise AssertionError(f"unexpected authored field type: {field_type}")

            value = {
                "values": [
                    {
                        "field_id": field_id,
                        "value_json": json.dumps(
                            value_for(field_id), ensure_ascii=False
                        ),
                        "evidence_keys": [evidence_key],
                    }
                    for field_id in field_ids
                ]
            }
        return AIResponse(value, 100, 20, f"personal-stub-{len(self.call_roles)}")


def _configure_personal_stub(runtime):
    runtime.config = runtime.config.model_copy(
        update={
            "ai_adapter": "openai",
            "openai_api_key": "stub-only-no-network",
            "ai_company_budgets": {},
            "ai_daily_cost_limit_microusd": 1_000_000,
            "ai_monthly_cost_limit_microusd": 10_000_000,
            "ai_context_limit": 100_000,
            "review_ai_context_limit": 100_000,
            "ai_input_price_microusd_per_million": 1_000,
            "ai_output_price_microusd_per_million": 1_000,
            "review_ai_input_price_microusd_per_million": 1_000,
            "review_ai_output_price_microusd_per_million": 1_000,
        }
    )
    adapter = PersonalCalculationAdapter()
    runtime.adapters.llm = OpenAIReportAdapter(runtime.config)
    runtime.adapters.llm._call = adapter._call
    return adapter


def test_독립개인_계산보고서는_개인예산에만_귀속된다(company_case):
    request, ids, runtime = company_case
    actor = "charlie"
    actor_id = ids[actor]

    with runtime.engine.begin() as connection:
        template, scope = _register_public_template(
            UnitOfWork(connection), runtime, actor_id
        )

    run_id = _prepare_run(
        request,
        actor,
        None,
        template["id"],
        scope,
        "personal",
        None,
    )
    adapter = _configure_personal_stub(runtime)
    revision = _complete_report_lifecycle(request, runtime, actor, run_id, adapter)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", run_id)
        work = u.get("workflows", run["workflow_id"])
        run_jobs = u.rows("jobs", run_id=run_id)
        job_ids = {job["id"] for job in run_jobs}
        attempts = [
            attempt
            for attempt in u.rows("job_attempts", access_state="active")
            if attempt["job_id"] in job_ids and attempt["usage_state"] == "confirmed"
        ]
        end = u.timestamp.isoformat()

    assert run["owner_id"] == actor_id
    assert run["owner_company_id"] is None
    assert run["work_context"] == {"kind": "personal"}
    assert work["owner_id"] == actor_id
    assert work["owner_company_id"] is None
    assert len(attempts) == 3
    assert all(attempt["usage_user_id"] == actor_id for attempt in attempts)
    assert all(attempt["usage_company_id"] is None for attempt in attempts)
    assert all(attempt["usage_actor_user_id"] is None for attempt in attempts)
    assert all(attempt["actual_cost_microusd"] > 0 for attempt in attempts)

    personal_usage = request(
        "operator",
        "GET",
        f"/ops/users/{actor_id}/ai-usage",
        params={
            "period_start": min(a["started_at"] for a in attempts).isoformat(),
            "period_end": end,
        },
    )
    assert personal_usage.status_code == 200, personal_usage.text
    assert personal_usage.json()["data"]["ai"]["confirmed_cost_microusd"] == sum(
        attempt["actual_cost_microusd"] for attempt in attempts
    )
    assert adapter.call_roles == ["generation", "review", "review"]
    assert revision["report_id"]
