"""정책·감사·파생물 보류·재평가 Job의 원자성을 확인한다."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.auth.service import csrf, issue_session
from app.modules.classification import (
    authorize_resource_access,
    effective_policy,
    request_policy_change,
)
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from tests.api_contract_checks import assert_error

pytest_plugins = ("tests.test_personal_classification_changes",)


def _use_document(runtime, seeded, document_id):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        version = u.add(
            "document_versions",
            owner_id=seeded["owner_id"],
            document_id=document_id,
            version_no=1,
            parent_version_id=None,
            source_version_ref=None,
            file_ref_id=None,
            extraction_version="test",
            extracted_text="가상 근거",
            extraction_metadata={},
            source_modified_at=None,
        )
        u.change("documents", {"id": document_id}, latest_version_id=version["id"])
        u.change(
            "report_revisions",
            {"id": seeded["revision_id"]},
            source_refs=[
                {
                    "kind": "document",
                    "version_id": version["id"],
                    "locator": "본문",
                    "extraction_version": "test",
                }
            ],
        )


def test_원본_상향과_파생물_보류가_원자적이며_실제_재평가_작업으로_해제된다(
    classification_http,
):
    client, seeded, document_id, _, _ = classification_http
    runtime = client.app.state.runtime
    _use_document(runtime, seeded, document_id)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        request_policy_change(
            u,
            seeded["owner_id"],
            "document",
            document_id,
            {
                "target_classification": "L3",
                "expected_policy_version": 1,
                "reason": "가상 정책 강화",
            },
        )
        job = u.one("jobs", kind="classification_reassessment", target_id=document_id)
        assert job is not None
        policy = effective_policy(u, "report", seeded["report_id"])
        assert policy.classification == "L3"
        assert policy.reassessment_state == "pending"
        with pytest.raises(AppError):
            authorize_resource_access(
                u, seeded["owner_id"], "report", seeded["report_id"], "read"
            )
    assert execute(runtime, job["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        policy = authorize_resource_access(
            u, seeded["owner_id"], "report", seeded["report_id"], "read"
        )
        assert policy.reassessment_state == "ready"
        assert policy.classification == "L3"
        assert u.get("jobs", job["id"])["status"] == "succeeded"


def test_오래된_재평가_작업은_최신_정책의_보류를_해제하지_않는다(classification_http):
    client, seeded, document_id, _, _ = classification_http
    runtime = client.app.state.runtime
    _use_document(runtime, seeded, document_id)
    change = {
        "target_classification": "L3",
        "reason": "가상 정책 강화",
        "owner_confirmation": True,
    }

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        first = request_policy_change(
            u,
            seeded["owner_id"],
            "document",
            document_id,
            {**change, "expected_policy_version": 1},
            change_mode_checker=lambda: "owner_confirmation",
        )
        first_job = next(
            job
            for job in u.rows(
                "jobs", kind="classification_reassessment", target_id=document_id
            )
            if job["input_ref"].get("policy_version") == first["policy_version"]
        )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        second = request_policy_change(
            u,
            seeded["owner_id"],
            "document",
            document_id,
            {**change, "expected_policy_version": first["policy_version"]},
            change_mode_checker=lambda: "owner_confirmation",
        )
        second_job = next(
            job
            for job in u.rows(
                "jobs", kind="classification_reassessment", target_id=document_id
            )
            if job["input_ref"].get("policy_version") == second["policy_version"]
        )
        assert second["policy_version"] > first["policy_version"]

    assert execute(runtime, first_job["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            effective_policy(u, "report", seeded["report_id"]).reassessment_state
            == "pending"
        )
        assert u.get("jobs", first_job["id"])["status"] == "succeeded"

    assert execute(runtime, second_job["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            authorize_resource_access(
                u, seeded["owner_id"], "report", seeded["report_id"], "read"
            ).reassessment_state
            == "ready"
        )


def test_감사_저장_실패시_정책과_요청과_재평가_등록이_모두_롤백된다(
    classification_http, monkeypatch
):
    client, seeded, document_id, _, _ = classification_http
    runtime = client.app.state.runtime
    from app.modules.classification import changes

    def fail_audit(*args, **kwargs):
        raise RuntimeError("가상 감사 저장 실패")

    monkeypatch.setattr(changes, "audit_policy", fail_audit)
    with pytest.raises(RuntimeError):
        with runtime.engine.begin() as connection:
            request_policy_change(
                UnitOfWork(connection),
                seeded["owner_id"],
                "document",
                document_id,
                {
                    "target_classification": "L3",
                    "expected_policy_version": 1,
                    "reason": "가상 정책 강화",
                },
            )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert effective_policy(u, "document", document_id).classification == "L1"
        assert not u.rows("classification_requests", resource_id=document_id)
        assert not u.rows(
            "jobs", kind="classification_reassessment", target_id=document_id
        )


def _reviewer_session(client, reviewer):
    runtime = client.app.state.runtime
    with runtime.engine.begin() as connection:
        token = issue_session(UnitOfWork(connection), reviewer)
    client.cookies.set("haejwo_session", token)
    return {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, token),
        "Idempotency-Key": str(uuid4()),
    }


@pytest.mark.parametrize("scenario", ["valid", "revoked", "reassigned", "wrong_actor"])
def test_공유개인보고서의_기존독립배정을_재검사하고_새열람권한을_만들지않는다(
    personal_scope_case, scenario
):
    client, seeded, _, headers = personal_scope_case
    runtime = client.app.state.runtime
    report_id = seeded["report_id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "review_assignments",
            workflow_id=seeded["workflow_id"],
            reviewer_id=seeded["reviewer_id"],
            assigned_by=seeded["owner_id"],
            assigned_at=u.timestamp,
        )
        grant = u.add(
            "resource_grants",
            resource_kind="report",
            resource_id=report_id,
            user_id=seeded["reviewer_id"],
            role="reader",
            scope={},
            valid_until=u.timestamp + timedelta(days=1),
        )
        if scenario in {"wrong_actor", "reassigned"}:
            outsider = u.add(
                "users",
                google_sub=f"fixture-outsider-{uuid4()}",
                email=f"fixture-{uuid4()}@example.test",
                display_name="가상 미지정 사용자",
                status="active",
                state_version=0,
            )
            u.add(
                "resource_grants",
                resource_kind="report",
                resource_id=report_id,
                user_id=outsider["id"],
                role="reader",
                scope={},
                valid_until=u.timestamp + timedelta(days=1),
            )
        grants_before = u.rows("resource_grants")
    url = f"/api/v1/reports/{report_id}/classification"
    body = {"target_classification": "L3", "expected_policy_version": 1}
    preview = client.post(
        url + "/preview", json=body, headers=headers(idempotent=False)
    )
    assert preview.json()["data"]["change_mode"] == "independent_review"
    response = client.post(
        url + "/requests", json={**body, "reason": "가상 보호 강화"}, headers=headers()
    )
    assert response.status_code == 201, response.text
    result = response.json()["data"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.one("jobs", kind="classification_reassessment", target_id=report_id)
    assert execute(runtime, job["id"])
    if scenario == "revoked":
        with runtime.engine.begin() as connection:
            UnitOfWork(connection).change(
                "resource_grants",
                {"id": grant["id"]},
                revoked_at=UnitOfWork(connection).timestamp,
            )
    if scenario == "reassigned":
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.change(
                "review_assignments",
                {"workflow_id": seeded["workflow_id"]},
                reviewer_id=outsider["id"],
                assigned_at=u.timestamp,
            )
    decision_actor = (
        outsider["id"] if scenario == "wrong_actor" else seeded["reviewer_id"]
    )
    reviewer_headers = _reviewer_session(client, decision_actor)
    decision = client.post(
        f"/api/v1/classification-requests/{result['id']}/decision",
        json={
            "decision": "approve",
            "reason": "가상 독립 판정",
            "expected_policy_version": result["policy_version"],
        },
        headers=reviewer_headers,
    )
    if scenario != "valid":
        assert_error(decision, 403, "CLASSIFICATION_DENIED")
        if scenario == "reassigned":
            new_decision = client.post(
                f"/api/v1/classification-requests/{result['id']}/decision",
                json={
                    "decision": "approve",
                    "reason": "가상 재배정 후 판정",
                    "expected_policy_version": result["policy_version"],
                },
                headers=_reviewer_session(client, outsider["id"]),
            )
            assert_error(new_decision, 403, "CLASSIFICATION_DENIED")
    else:
        assert decision.status_code == 200, decision.text
        assert decision.json()["data"]["status"] == "approved"
        approved_version = decision.json()["data"]["policy_version"]
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            reassessments = u.rows(
                "jobs", kind="classification_reassessment", target_id=report_id
            )
            latest_job = next(
                item
                for item in reassessments
                if item["input_ref"].get("policy_version") == approved_version
            )

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert (
                effective_policy(u, "report", report_id).reassessment_state == "pending"
            )
            for actor in (seeded["owner_id"], seeded["reviewer_id"]):
                with pytest.raises(AppError):
                    authorize_resource_access(u, actor, "report", report_id, "read")

        # 독립 승인자 명의로 등록된 최신 작업도 소유자 권한을 가장하지 않고 완료한다.
        assert execute(runtime, latest_job["id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            owner_policy = authorize_resource_access(
                u, seeded["owner_id"], "report", report_id, "read"
            )
            reviewer_policy = authorize_resource_access(
                u, seeded["reviewer_id"], "report", report_id, "read"
            )
            assert owner_policy.reassessment_state == "ready"
            assert reviewer_policy.reassessment_state == "ready"
            assert u.rows("resource_grants") == grants_before
