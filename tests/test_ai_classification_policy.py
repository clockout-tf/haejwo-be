"""Worker가 외부 AI 호출 전에 실제 정책을 다시 확인한다."""

import pytest

from app.core.exceptions import AppError
from app.modules.classification import initialize_policy, request_policy_change
from app.platform.database.store import UnitOfWork
from app.use_cases.classification_flow import authorize_ai_job

pytest_plugins = ("tests.test_classification_service",)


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
