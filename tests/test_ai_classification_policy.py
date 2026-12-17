"""Worker가 외부 AI 호출 전에 실제 정책을 다시 확인한다."""

import pytest

from app.core.exceptions import AppError
from app.modules.classification import initialize_policy, request_policy_change
from app.platform.database.store import UnitOfWork
from app.use_cases.classification_flow import authorize_ai_job

pytest_plugins = (
    "tests.test_classification_service",
    "tests.test_issue25_ai_pipeline",
)


@pytest.mark.parametrize("grade", [None, "L2", "L3"])
def test_미확정과_L2증빙누락과_L3는_외부AI호출을_거부한다(
    classification_case, monkeypatch, grade
):
    engine, identities, document_id = classification_case
    from app.modules import document, workflow

    monkeypatch.setattr(
        workflow,
        "run_by_id",
        lambda *_: {
            "generation_input_snapshot": {
                "inputs": [{"kind": "document", "version_id": "fixture-version"}]
            }
        },
    )
    monkeypatch.setattr(
        document, "version_by_id", lambda *_: {"document_id": document_id}
    )
    job = {
        "kind": "generate_report",
        "run_id": "fixture-run",
        "owner_id": identities["author"],
    }
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize_policy(u, "document", document_id, grade, identities["author"])
        with pytest.raises(AppError) as error:
            authorize_ai_job(u, job, external=True)
        assert error.value.info["code"] == "AI_POLICY_BLOCKED"
        assert error.value.status == 403
        assert not error.value.info["retryable"]
        assert not error.value.auto_retry


def test_큐등록후_등급상향은_이전정책을_재사용하지_않는다(
    classification_case, monkeypatch
):
    engine, identities, document_id = classification_case
    from app.modules import document, workflow

    monkeypatch.setattr(
        workflow,
        "run_by_id",
        lambda *_: {
            "generation_input_snapshot": {
                "inputs": [{"kind": "document", "version_id": "fixture-version"}]
            }
        },
    )
    monkeypatch.setattr(
        document, "version_by_id", lambda *_: {"document_id": document_id}
    )
    job = {
        "kind": "generate_report",
        "run_id": "fixture-run",
        "owner_id": identities["author"],
    }
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize_policy(u, "document", document_id, "L1", identities["author"])
        before = authorize_ai_job(u, job, external=True)
        assert before[0]["classification"] == "L1"
        request_policy_change(
            u,
            identities["author"],
            "document",
            document_id,
            {
                "target_classification": "L3",
                "expected_policy_version": 1,
                "reason": "가상 정책 강화",
            },
        )
        with pytest.raises(AppError):
            authorize_ai_job(u, job, external=True)


def test_큐등록후_등급이_상향된_AI작업은_실행시_공급자를_호출하지_않는다(ai_case):
    from app.workers.engine import execute

    runtime, (run_id, owner_id) = ai_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.one("jobs", run_id=run_id, kind="generate_report")
        item = u.one("input_items", run_id=run_id, status="valid")
        version = u.get("document_versions", item["document_version_id"])
        request_policy_change(
            u,
            owner_id,
            "document",
            version["document_id"],
            {
                "target_classification": "L3",
                "expected_policy_version": 1,
                "reason": "가상 작업 대기 중 등급 상향",
            },
        )

    assert execute(runtime, job["id"]) is False
    assert runtime.adapters.llm.calls == []

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed_job = u.get("jobs", job["id"])
        attempt = u.one("job_attempts", job_id=job["id"])
        run = u.get("workflow_runs", run_id)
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


def test_내부_AI실행중_정책이바뀌면_결과를확정하지않는다(ai_case, monkeypatch):
    from app.workers import processing
    from app.workers.engine import execute

    runtime, (run_id, owner_id) = ai_case
    runtime.config.use_test_adapters = True
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.one("jobs", run_id=run_id, kind="generate_report")
        item = u.one("input_items", run_id=run_id, status="valid")
        version = u.get("document_versions", item["document_version_id"])

    perform_call = processing.perform_call

    def change_policy_during_call(*args, **kwargs):
        result = perform_call(*args, **kwargs)
        with runtime.engine.begin() as connection:
            request_policy_change(
                UnitOfWork(connection),
                owner_id,
                "document",
                version["document_id"],
                {
                    "target_classification": "L3",
                    "expected_policy_version": 1,
                    "reason": "가상 AI 실행 중 정책 변경",
                },
            )
        return result

    monkeypatch.setattr(processing, "perform_call", change_policy_during_call)

    assert runtime.config.uses_real_ai is False
    assert execute(runtime, job["id"]) is False
    assert len(runtime.adapters.llm.calls) == 1

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed_job = u.get("jobs", job["id"])
        assert failed_job["status"] != "succeeded"
        assert failed_job["error_code"] == "INVALID_STATE"
        assert not u.rows("report_revisions", run_id=run_id)


def test_실제AI응답후_정책이바뀌면_비용정산후_결과를확정하지않는다(
    mixed_ai_case, monkeypatch
):
    from app.workers import processing
    from app.workers.engine import execute

    runtime, (run_id, owner_id) = mixed_ai_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.one("jobs", run_id=run_id, kind="generate_report")
        item = u.one("input_items", run_id=run_id, status="valid")
        version = u.get("document_versions", item["document_version_id"])

    perform_call = processing.perform_call

    def change_policy_during_call(*args, **kwargs):
        result = perform_call(*args, **kwargs)
        with runtime.engine.begin() as connection:
            request_policy_change(
                UnitOfWork(connection),
                owner_id,
                "document",
                version["document_id"],
                {
                    "target_classification": "L3",
                    "expected_policy_version": 1,
                    "reason": "가상 공급자 응답 중 정책 변경",
                },
            )
        return result

    monkeypatch.setattr(processing, "perform_call", change_policy_during_call)

    assert runtime.config.uses_real_ai is True
    assert execute(runtime, job["id"]) is False
    assert len(runtime.adapters.llm.calls) == 1

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed_job = u.get("jobs", job["id"])
        attempt = u.one("job_attempts", job_id=job["id"])
        assert failed_job["status"] != "succeeded"
        assert failed_job["error_code"] == "AI_POLICY_BLOCKED"
        assert attempt["usage_state"] == "confirmed"
        assert attempt["reserved_cost_microusd"] > 0
        assert attempt["actual_cost_microusd"] > 0
        assert not u.rows("report_revisions", run_id=run_id)
