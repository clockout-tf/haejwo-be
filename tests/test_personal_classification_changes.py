"""개인 전용 서버 판정과 본인 확인을 독립 승인·완료에서 분리한다."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.auth.service import csrf, issue_session
from app.modules.classification import effective_policy, request_policy_change
from app.platform.database.store import UnitOfWork
from app.use_cases.classification_flow import is_personal_only_resource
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
    from app.workers.engine import execute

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
        with runtime.engine.begin() as connection:
            assert UnitOfWork(connection).rows("resource_grants") == grants_before
