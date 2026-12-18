"""증빙 업무의 담당자·독립 검토자 API와 DB 상태 전이를 확인한다."""

from uuid import uuid4

from fastapi.testclient import TestClient

from app.core.contracts import digest
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ("tests.test_report_edit_conflicts",)


def _headers(runtime, session: str) -> dict[str, str]:
    return {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, session),
        "Idempotency-Key": str(uuid4()),
    }


def test_담당자_제출과_독립검토자_판정이_API와_DB에_반영된다(review_http_case):
    runtime, seeded, _, _, _ = review_http_case
    task_id = str(uuid4())
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        outsider_id = str(uuid4())
        u.add(
            "users",
            id=outsider_id,
            google_sub=f"evidence-api-{outsider_id}",
            email=f"{outsider_id}@example.test",
            display_name="다른 사용자",
            status="active",
            state_version=0,
        )
        sessions = {
            role: issue_session(u, seeded[f"{role}_id"])
            for role in ("owner", "reviewer")
        }
        sessions["outsider"] = issue_session(u, outsider_id)
        snapshot = {
            "revision_id": seeded["revision_id"],
            "output_ids": [],
            "body": {"followups": []},
        }
        review_request = u.add(
            "review_requests",
            revision_id=seeded["revision_id"],
            workflow_id=seeded["workflow_id"],
            reviewer_id=seeded["reviewer_id"],
            status="approved",
            assigned_at=u.timestamp,
            requested_at=u.timestamp,
            decided_at=u.timestamp,
            config_digest="evidence-api-fixture",
        )
        approval = u.add(
            "approvals",
            review_request_id=review_request["id"],
            revision_id=seeded["revision_id"],
            reviewer_id=seeded["reviewer_id"],
            approved_at=u.timestamp,
            snapshot=snapshot,
            snapshot_sha256=digest(snapshot),
        )
        message = u.add(
            "delivery_messages",
            approval_id=approval["id"],
            audience_key="full",
            message_key="evidence-api-fixture",
            status="accepted",
            provider_message_id="synthetic-accepted-message",
            accepted_at=u.timestamp,
        )
        u.add(
            "evidence_tasks",
            id=task_id,
            approval_id=approval["id"],
            action_key="evidence-api-fixture",
            assignee_id=seeded["owner_id"],
            judge_id=seeded["reviewer_id"],
            conditions={
                "description": "독립 검토자 확인",
                "required_information": [
                    {
                        "key": "result",
                        "label": "확인 결과",
                        "type": "text",
                        "required": True,
                    }
                ],
                "allow_links": False,
                "rule_key": "manual",
                "rule_parameters": {},
            },
            status="waiting",
            revision_id=seeded["revision_id"],
            activated_by_message_id=message["id"],
            activated_at=u.timestamp,
        )

    app = create_app(runtime.config)
    app.state.runtime = runtime
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", sessions["outsider"])
        outsider_tasks = assert_success(
            "/evidence-tasks",
            "get",
            client.get("/api/v1/evidence-tasks?limit=100"),
        )
        assert all(item["id"] != task_id for item in outsider_tasks["items"])
        assert_error(
            client.get(f"/api/v1/evidence-tasks/{task_id}"),
            404,
            "RESOURCE_NOT_FOUND",
        )

        client.cookies.set("haejwo_session", sessions["owner"])
        submitted = client.post(
            f"/api/v1/evidence-tasks/{task_id}/submissions",
            json={
                "approval_id": approval["id"],
                "links": [],
                "description": "요구 조건을 확인했습니다.",
                "values": {"result": "verified"},
            },
            headers=_headers(runtime, sessions["owner"]),
        )
        submission = assert_success(
            "/evidence-tasks/{task_id}/submissions", "post", submitted, 201
        )
        assert submission["submitted_by"] == seeded["owner_id"]

        denied_self_decision = client.post(
            f"/api/v1/evidence-tasks/{task_id}/decisions",
            json={
                "submission_id": submission["id"],
                "outcome": "satisfied",
                "reason": "본인 판정 시도",
            },
            headers=_headers(runtime, sessions["owner"]),
        )
        assert_error(denied_self_decision, 403, "SELF_EVIDENCE_JUDGMENT")

        client.cookies.set("haejwo_session", sessions["reviewer"])
        listed = assert_success(
            "/evidence-tasks",
            "get",
            client.get("/api/v1/evidence-tasks?limit=100"),
        )
        assert any(item["id"] == task_id for item in listed["items"])
        task_detail = assert_success(
            "/evidence-tasks/{task_id}",
            "get",
            client.get(f"/api/v1/evidence-tasks/{task_id}"),
        )
        assert task_detail["status"] == "in_review"
        submissions = assert_success(
            "/evidence-tasks/{task_id}/submissions",
            "get",
            client.get(f"/api/v1/evidence-tasks/{task_id}/submissions?limit=100"),
        )
        assert [item["id"] for item in submissions["items"]] == [submission["id"]]

        decision_response = client.post(
            f"/api/v1/evidence-tasks/{task_id}/decisions",
            json={
                "submission_id": submission["id"],
                "outcome": "satisfied",
                "reason": "독립 검토를 완료했습니다.",
            },
            headers=_headers(runtime, sessions["reviewer"]),
        )
        decision = assert_success(
            "/evidence-tasks/{task_id}/decisions", "post", decision_response, 201
        )
        assert decision["task_id"] == task_id
        assert decision["decided_by"] == seeded["reviewer_id"]

        refreshed = assert_success(
            "/evidence-tasks/{task_id}",
            "get",
            client.get(f"/api/v1/evidence-tasks/{task_id}"),
        )
        assert refreshed["status"] == "satisfied"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        persisted = u.get("evidence_tasks", task_id)
        assert persisted["status"] == "satisfied"
        assert len(u.rows("evidence_submissions", task_id=task_id)) == 1
        stored_decisions = u.rows("evidence_decisions", task_id=task_id)
        assert len(stored_decisions) == 1
        assert stored_decisions[0]["decided_by"] == seeded["reviewer_id"]
