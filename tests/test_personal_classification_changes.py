"""개인 전용 서버 판정과 본인 확인을 독립 승인·완료에서 분리한다."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.auth.service import csrf, issue_session
from app.modules.classification import effective_policy, request_policy_change
from app.platform.database.store import UnitOfWork
from app.use_cases.classification_flow import (
    can_read_classification_resource,
    classification_change_mode,
    is_personal_only_resource,
)
from tests.api_contract_checks import assert_error, assert_success
from tests.test_classification_api import classification_http

__all__ = ["classification_http"]


@pytest.fixture
def personal_scope_case(classification_http):
    client, seeded, document_id, source_id, headers = classification_http
    runtime = client.app.state.runtime
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        context = {"kind": "personal", "org_id": None, "company_id": None}
        u.change(
            "documents",
            {"id": document_id},
            owner_id=seeded["owner_id"],
            owner_company_id=None,
            owner_kind="user",
        )
        for table, identity in (
            ("documents", document_id),
            ("workflows", seeded["workflow_id"]),
            ("workflow_runs", seeded["run_id"]),
            ("reports", seeded["report_id"]),
        ):
            u.change(table, {"id": identity}, work_context=context)
        u.remove("review_assignments", workflow_id=seeded["workflow_id"])
        version = u.add(
            "document_versions",
            document_id=document_id,
            owner_id=seeded["owner_id"],
            owner_kind="user",
            version_no=1,
            extraction_version="fixture-v1",
            extracted_text="가상 개인 자료",
        )
        u.change("documents", {"id": document_id}, latest_version_id=version["id"])
        u.add(
            "input_items",
            run_id=seeded["run_id"],
            input_key="personal-policy-fixture",
            source_kind="direct",
            client_filename="personal-policy.txt",
            document_version_id=version["id"],
            status="valid",
        )
        u.change(
            "classification_policies",
            {"resource_type": "document", "resource_id": document_id},
            classification="L3",
        )
    return client, seeded, document_id, headers


def _change(u, seeded, document_id, *, owner_confirmation=True):
    return request_policy_change(
        u,
        seeded["owner_id"],
        "document",
        document_id,
        {
            "target_classification": "L1",
            "expected_policy_version": 1,
            "reason": "가상 개인 자료의 본인 확인",
            "owner_confirmation": owner_confirmation,
        },
        change_mode_checker=lambda: (
            "owner_confirmation"
            if is_personal_only_resource(u, seeded["owner_id"], "document", document_id)
            else "independent_review"
        ),
    )


def test_개인전용_본인확인은_제삼자없이_즉시적용하고_완료와발송을_만들지않는다(
    personal_scope_case,
):
    client, seeded, document_id, _ = personal_scope_case
    with client.app.state.runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        before = u.get("report_revisions", seeded["revision_id"])
        run_before = u.get("workflow_runs", seeded["run_id"])
        result = _change(u, seeded, document_id)
        stored = u.get("classification_requests", result["id"])
        assert result["status"] == "owner_confirmed"
        assert result["effective_classification"] == "L1"
        assert result["decision_due_at"] is None
        assert result["effective_at"] == u.timestamp
        assert stored["decided_by"] is None
        assert stored["decided_at"] == u.timestamp
        assert u.one(
            "classification_audit_events",
            request_id=result["id"],
            event_type="owner_confirmed",
            actor_user_id=seeded["owner_id"],
        )
        assert len(u.rows("jobs", kind="classification_reassessment")) == 1
        assert u.get("report_revisions", seeded["revision_id"]) == before
        assert u.get("workflow_runs", seeded["run_id"]) == run_before
        assert u.one("active_slots", run_id=seeded["run_id"])
        assert not u.rows("approvals")
        assert not u.rows("personal_finalizations")
        assert not u.rows("delivery_messages")
        assert not u.rows("jobs", kind="send_mail")


def test_팀가입자는_명시개인맥락을_유지한다(personal_scope_case):
    client, seeded, document_id, _ = personal_scope_case
    with client.app.state.runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        team = u.add("organizations", name="가상 독립 팀")
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=seeded["owner_id"],
            is_admin=False,
            active=True,
        )
        assert _change(u, seeded, document_id)["status"] == "owner_confirmed"


def test_기존자료는_보존된_연결실행으로_판정하고_근거없으면_전용으로보지않는다(
    personal_scope_case,
):
    client, seeded, document_id, _ = personal_scope_case
    with client.app.state.runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("documents", {"id": document_id}, work_context=None)
        assert is_personal_only_resource(u, seeded["owner_id"], "document", document_id)
        u.remove("input_items", run_id=seeded["run_id"])
        assert not is_personal_only_resource(
            u, seeded["owner_id"], "document", document_id
        )


def test_같은실행의_타인입력은_개인전용_본인확인을_막는다(personal_scope_case):
    client, seeded, document_id, _ = personal_scope_case
    with client.app.state.runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        other = u.add(
            "documents",
            owner_id=seeded["reviewer_id"],
            title="가상 타인 자료",
            tracked=False,
            work_context={"kind": "personal"},
        )
        version = u.add(
            "document_versions",
            document_id=other["id"],
            owner_id=seeded["reviewer_id"],
            owner_kind="user",
            version_no=1,
            extraction_version="fixture-v1",
        )
        u.add(
            "input_items",
            run_id=seeded["run_id"],
            input_key="mixed-owner-fixture",
            source_kind="direct",
            client_filename="other.txt",
            document_version_id=version["id"],
            status="valid",
        )
        assert (
            _change(u, seeded, document_id, owner_confirmation=False)["status"]
            == "pending"
        )


@pytest.mark.parametrize("context", [None, {"kind": "team", "org_id": str(uuid4())}])
def test_맥락불명과_팀맥락은_본인확인경로에서_제외한다(personal_scope_case, context):
    client, seeded, document_id, _ = personal_scope_case
    with client.app.state.runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("workflow_runs", {"id": seeded["run_id"]}, work_context=context)
        result = _change(u, seeded, document_id, owner_confirmation=False)
        assert result["status"] == "pending"
        assert effective_policy(u, "document", document_id).classification == "L3"


@pytest.mark.parametrize("kind", ["document", "report", "workflow_run"])
def test_현재타인공유가_추가되면_하향을_보류한다(personal_scope_case, kind):
    client, seeded, document_id, _ = personal_scope_case
    with client.app.state.runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert is_personal_only_resource(u, seeded["owner_id"], "document", document_id)
        target = {
            "document": document_id,
            "report": seeded["report_id"],
            "workflow_run": seeded["run_id"],
        }[kind]
        u.add(
            "resource_grants",
            resource_kind=kind,
            resource_id=target,
            user_id=seeded["reviewer_id"],
            role="reader",
            scope={},
            valid_until=u.timestamp + timedelta(days=1),
        )
        result = _change(u, seeded, document_id, owner_confirmation=False)
        assert result["status"] == "pending"
        assert effective_policy(u, "document", document_id).classification == "L3"


def test_현재_독립검토자_배정은_공유이며_지정으로_원본열람권이_생기지않는다(
    personal_scope_case,
):
    client, seeded, document_id, _ = personal_scope_case
    with client.app.state.runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "review_assignments",
            workflow_id=seeded["workflow_id"],
            reviewer_id=seeded["reviewer_id"],
            assigned_by=seeded["owner_id"],
            assigned_at=u.timestamp,
        )
        grants_before = u.rows("resource_grants")
        assert (
            _change(u, seeded, document_id, owner_confirmation=False)["status"]
            == "pending"
        )
        assert u.rows("resource_grants") == grants_before


def test_본인확인도_단독열람_제한은_해제하지못한다(personal_scope_case):
    client, seeded, document_id, _ = personal_scope_case
    with client.app.state.runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "classification_policies",
            {"resource_type": "document", "resource_id": document_id},
            owner_only_read=True,
            sole_viewer_user_id=seeded["owner_id"],
        )
        with pytest.raises(AppError) as error:
            request_policy_change(
                u,
                seeded["owner_id"],
                "document",
                document_id,
                {
                    "target_classification": "L1",
                    "owner_only_read": False,
                    "sole_viewer_user_id": None,
                    "expected_policy_version": 1,
                    "reason": "가상 제한 해제 시도",
                    "owner_confirmation": True,
                },
                change_mode_checker=lambda: (
                    "owner_confirmation"
                    if is_personal_only_resource(
                        u, seeded["owner_id"], "document", document_id
                    )
                    else "unavailable"
                ),
            )
        assert error.value.status == 403
        assert effective_policy(u, "document", document_id).owner_only_read


def test_HTTP_미리보기와_명시본인확인_멱등성_오래된버전을_함께검증한다(
    personal_scope_case,
):
    client, _, document_id, headers = personal_scope_case
    route = "/documents/{document_id}/classification"
    url = f"/api/v1/documents/{document_id}/classification"
    body = {"target_classification": "L1", "expected_policy_version": 1}
    preview = assert_success(
        route + "/preview",
        "post",
        client.post(url + "/preview", json=body, headers=headers(idempotent=False)),
    )
    assert preview["change_mode"] == "owner_confirmation"
    assert preview["decision_due_at"] is None
    request = {**body, "reason": "가상 개인 자료 확인"}
    missing = client.post(url + "/requests", json=request, headers=headers())
    assert_error(missing, 422, "VALIDATION_ERROR")
    key = str(uuid4())
    request["owner_confirmation"] = True
    result = assert_success(
        route + "/requests",
        "post",
        client.post(url + "/requests", json=request, headers=headers(key)),
        201,
    )
    assert result["status"] == "owner_confirmed"
    again = assert_success(
        route + "/requests",
        "post",
        client.post(url + "/requests", json=request, headers=headers(key)),
        201,
    )
    assert again["id"] == result["id"]
    stale = client.post(url + "/requests", json=request, headers=headers())
    assert_error(stale, 409, "CLASSIFICATION_CONFLICT")


def test_미리보기후_타인공유가_생기면_본인확인을_재판정하여_거부한다(
    personal_scope_case,
):
    client, seeded, document_id, headers = personal_scope_case
    url = f"/api/v1/documents/{document_id}/classification"
    body = {"target_classification": "L1", "expected_policy_version": 1}
    preview = client.post(
        url + "/preview", json=body, headers=headers(idempotent=False)
    )
    assert preview.json()["data"]["change_mode"] == "owner_confirmation"
    with client.app.state.runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "resource_grants",
            resource_kind="document",
            resource_id=document_id,
            user_id=seeded["reviewer_id"],
            role="reader",
            scope={},
            valid_until=u.timestamp + timedelta(days=1),
        )
    denied = client.post(
        url + "/requests",
        json={**body, "reason": "가상 확인", "owner_confirmation": True},
        headers=headers(),
    )
    assert_error(denied, 403, "CLASSIFICATION_DENIED")
    with client.app.state.runtime.engine.begin() as connection:
        assert (
            effective_policy(
                UnitOfWork(connection), "document", document_id
            ).classification
            == "L3"
        )


def test_맥락과_고정승인자가_없는_자료는_unavailable로_변경을_거부한다(
    personal_scope_case,
):
    client, seeded, document_id, headers = personal_scope_case
    with client.app.state.runtime.engine.begin() as connection:
        UnitOfWork(connection).change(
            "workflow_runs", {"id": seeded["run_id"]}, work_context=None
        )
    url = f"/api/v1/documents/{document_id}/classification"
    body = {"target_classification": "L1", "expected_policy_version": 1}
    preview = client.post(
        url + "/preview", json=body, headers=headers(idempotent=False)
    )
    assert preview.json()["data"]["change_mode"] == "unavailable"
    denied = client.post(
        url + "/requests", json={**body, "reason": "가상 변경 시도"}, headers=headers()
    )
    assert_error(denied, 403, "CLASSIFICATION_DENIED")


def test_공유개인보고서_정책요청은_재평가를_등록하고_기존열람권한을_유지한다(
    personal_scope_case,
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
        u.add(
            "resource_grants",
            resource_kind="report",
            resource_id=report_id,
            user_id=seeded["reviewer_id"],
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
        request = u.get("classification_requests", result["id"])
        job = u.one("jobs", kind="classification_reassessment", target_id=report_id)
        grants_after = u.rows("resource_grants")
    assert result["status"] == request["status"] == "pending"
    assert job["kind"] == "classification_reassessment"
    assert job["status"] == "pending"
    assert report_id in job["input_ref"]["report_ids"]
    assert grants_after == grants_before


def test_공유개인보고서_현재고정검토자가_독립승인하고_기존권한만유지한다(
    personal_scope_case,
):
    client, seeded, document_id, headers = personal_scope_case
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
        grants = [
            u.add(
                "resource_grants",
                resource_kind=kind,
                resource_id=resource_id,
                user_id=seeded["reviewer_id"],
                role="reader",
                scope={},
                valid_until=u.timestamp + timedelta(days=1),
            )
            for kind, resource_id in (
                ("report", report_id),
                ("document", document_id),
            )
        ]
        grants_before = u.rows("resource_grants")
        assert (
            classification_change_mode(u, seeded["owner_id"], "report", report_id)
            == "independent_review"
        )
        outsider_id = str(uuid4())
        u.add(
            "users",
            id=outsider_id,
            google_sub=f"classification-outsider-{outsider_id}",
            email=f"{outsider_id}@example.test",
            display_name="outsider",
            status="active",
            state_version=0,
        )

    request_response = client.post(
        f"/api/v1/reports/{report_id}/classification/requests",
        json={
            "target_classification": "L3",
            "expected_policy_version": 1,
            "reason": "가상 공유 보고서 보호",
        },
        headers=headers(),
    )
    assert request_response.status_code == 201, request_response.text
    request = request_response.json()["data"]
    assert request["can_decide"] is False
    with runtime.engine.begin() as connection:
        UnitOfWork(connection).change(
            "classification_policies",
            {"resource_type": "report", "resource_id": report_id},
            reassessment_state="ready",
        )

    def as_user(user_id):
        with runtime.engine.begin() as connection:
            token = issue_session(UnitOfWork(connection), user_id)
        client.cookies.set("haejwo_session", token)
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, token),
            "Idempotency-Key": str(uuid4()),
        }

    decision_url = f"/api/v1/classification-requests/{request['id']}/decision"
    decision_body = {
        "decision": "approve",
        "reason": "현재 배정 검토자의 독립 승인",
        "expected_policy_version": request["policy_version"],
    }
    reviewer_list_before_revoke = client.get(
        "/api/v1/classification-requests",
        headers=as_user(seeded["reviewer_id"]),
    )
    assert reviewer_list_before_revoke.status_code == 200
    visible_before_revoke = next(
        item
        for item in reviewer_list_before_revoke.json()["data"]["items"]
        if item["id"] == request["id"]
    )
    assert visible_before_revoke["can_decide"] is True
    assert visible_before_revoke["request_reason"] == "가상 공유 보고서 보호"
    assert visible_before_revoke["requester_name"]
    assert visible_before_revoke["resource_title"]
    self_decision = client.post(
        decision_url, json=decision_body, headers=as_user(seeded["owner_id"])
    )
    assert_error(self_decision, 403, "SELF_APPROVAL")

    outsider_decision = client.post(
        decision_url,
        json=decision_body,
        headers=as_user(outsider_id),
    )
    assert_error(outsider_decision, 403, "CLASSIFICATION_DENIED")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one(
            "review_assignments",
            workflow_id=seeded["workflow_id"],
            reviewer_id=seeded["reviewer_id"],
        )
        assert all(
            u.get("resource_grants", grant["id"])["revoked_at"] is None
            for grant in grants
        )
        u.change("resource_grants", {"id": grants[0]["id"]}, revoked_at=u.timestamp)

    reviewer_list_after_revoke = client.get(
        "/api/v1/classification-requests",
        headers=as_user(seeded["reviewer_id"]),
    )
    assert reviewer_list_after_revoke.status_code == 200
    assert request["id"] not in {
        item["id"] for item in reviewer_list_after_revoke.json()["data"]["items"]
    }

    revoked_reviewer_decision = client.post(
        decision_url,
        json=decision_body,
        headers=as_user(seeded["reviewer_id"]),
    )
    assert_error(revoked_reviewer_decision, 403, "CLASSIFICATION_DENIED")
    revoked_reviewer_rejection = client.post(
        decision_url,
        json={**decision_body, "decision": "reject"},
        headers=as_user(seeded["reviewer_id"]),
    )
    assert_error(revoked_reviewer_rejection, 403, "CLASSIFICATION_DENIED")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current_grant = u.get("resource_grants", grants[0]["id"])
        u.change("resource_grants", {"id": grants[0]["id"]}, revoked_at=None)
        policy = effective_policy(u, "report", report_id)
        assert can_read_classification_resource(u, seeded["reviewer_id"], policy)

    approved_response = client.post(
        decision_url,
        json=decision_body,
        headers=as_user(seeded["reviewer_id"]),
    )
    assert approved_response.status_code == 200, approved_response.text
    assert approved_response.json()["data"]["status"] == "approved"
    assert approved_response.json()["data"]["can_decide"] is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        stored_request = u.get("classification_requests", request["id"])
        grants_after = u.rows("resource_grants")
        report_policy = effective_policy(u, "report", report_id)
    assert stored_request["decided_by"] == seeded["reviewer_id"]
    assert report_policy.classification == "L3"
    assert grants_after == grants_before
    assert current_grant["revoked_at"] is not None
