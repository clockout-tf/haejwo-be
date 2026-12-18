"""기밀 자료 행이 없는 기존 입력의 외부 AI 차단 회귀."""

from app.modules.classification import effective_policy
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute

pytest_plugins = ("tests.test_issue25_ai_pipeline",)


def test_기밀정책이_없는_대기작업은_외부AI와_비용예약을_차단한다(ai_case):
    runtime, (run_id, _owner_id) = ai_case
    assert runtime.config.uses_real_ai

    with runtime.engine.begin() as connection:
        uow = UnitOfWork(connection)
        job = uow.one("jobs", run_id=run_id, kind="generate_report")
        item = uow.one("input_items", run_id=run_id, status="valid")
        version = uow.get("document_versions", item["document_version_id"])
        document_id = version["document_id"]
        uow.remove(
            "classification_policies",
            resource_type="document",
            resource_id=document_id,
        )
        default_policy = effective_policy(uow, "document", document_id)

    assert default_policy.classification == "L2"
    assert default_policy.confirmation_state == "unconfirmed"
    assert execute(runtime, job["id"]) is False
    assert runtime.adapters.llm.calls == []

    with runtime.engine.begin() as connection:
        uow = UnitOfWork(connection)
        failed_job = uow.get("jobs", job["id"])
        attempt = uow.one("job_attempts", job_id=job["id"])
        run = uow.get("workflow_runs", run_id)
        assert failed_job["status"] == "blocked"
        assert failed_job["error_code"] == "AI_POLICY_BLOCKED"
        assert failed_job["error_info"]["retryable"] is False
        assert failed_job["next_attempt_at"] is None
        assert attempt["usage_state"] == "not_started"
        assert attempt["reserved_cost_microusd"] in (None, 0)
        assert attempt["actual_cost_microusd"] is None
        assert run["blocked_stage"] == "generation"

    assert execute(runtime, job["id"]) is False
    assert runtime.adapters.llm.calls == []
