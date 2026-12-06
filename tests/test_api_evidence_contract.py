"""증빙 제출과 독립 판정의 HTTP 계약을 검증한다."""

from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.reminder import service as reminder
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success
from tests.test_report_edit_conflicts import _runtime

pytest_plugins = ("tests.test_evidence_rules",)


def test_담당자_증빙_제출과_독립_판정이_요청을_완료한다(
    evidence_case, postgres_database_url, tmp_path
):
    engine, case = evidence_case
    runtime = _runtime(tmp_path / "runtime", postgres_database_url)
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        unit_of_work.change(
            "evidence_tasks",
            {"id": case["task"]},
            conditions={
                "description": "결과 확인",
                "required_information": [],
                "allow_links": False,
                "rule_key": "manual",
                "rule_parameters": {},
            },
        )
        record = reminder.create_request(
            unit_of_work, case["assignee"], case["workflow"], "evidence", case["task"]
        )
        sessions = {
            role: issue_session(unit_of_work, case[role])
            for role in ("owner", "assignee", "outsider")
        }

    def headers(session):
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, session),
            "Idempotency-Key": str(uuid4()),
        }

    base = f"/api/v1/evidence-tasks/{case['task']}"
    route = "/evidence-tasks/{task_id}"
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", sessions["owner"])
        owner_tasks = assert_success(
            "/evidence-tasks", "get", client.get("/api/v1/evidence-tasks")
        )
        assert case["task"] not in {item["id"] for item in owner_tasks["items"]}
        assert_error(client.get(base), 404, "RESOURCE_NOT_FOUND")
        assert_error(client.get(base + "/submissions"), 404, "RESOURCE_NOT_FOUND")
        submission_body = {
            "approval_id": case["approval"],
            "links": [],
            "description": "작업 완료",
            "values": {},
        }
        assert_error(
            client.post(
                base + "/submissions",
                json=submission_body,
                headers=headers(sessions["owner"]),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", sessions["assignee"])
        assigned_tasks = assert_success(
            "/evidence-tasks", "get", client.get("/api/v1/evidence-tasks")
        )
        assert case["task"] in {item["id"] for item in assigned_tasks["items"]}
        task = assert_success(route, "get", client.get(base))
        assert task["id"] == case["task"]
        empty = assert_success(
            route + "/submissions", "get", client.get(base + "/submissions")
        )
        assert empty["items"] == []
        submitted = client.post(
            base + "/submissions",
            json=submission_body,
            headers=headers(sessions["assignee"]),
        )
        submission = assert_success(route + "/submissions", "post", submitted, 201)
        decision = {
            "submission_id": submission["id"],
            "outcome": "satisfied",
            "reason": "확인 완료",
        }
        denied = client.post(
            base + "/decisions", json=decision, headers=headers(sessions["assignee"])
        )
        assert_error(denied, 403, "SELF_EVIDENCE_JUDGMENT")
        client.cookies.set("haejwo_session", sessions["outsider"])
        judged = client.post(
            base + "/decisions", json=decision, headers=headers(sessions["outsider"])
        )
        result = assert_success(route + "/decisions", "post", judged, 201)
        assert result["outcome"] == "satisfied"
        client.cookies.set("haejwo_session", sessions["assignee"])
        assert_error(
            client.post(
                base + "/submissions",
                json=submission_body,
                headers=headers(sessions["assignee"]),
            ),
            409,
            "INVALID_STATE",
        )
        with engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            assert (
                unit_of_work.get("evidence_tasks", case["task"])["status"]
                == "satisfied"
            )
            assert unit_of_work.get("requests", record["id"])["status"] == "completed"
            assert (
                len(unit_of_work.rows("evidence_submissions", task_id=case["task"]))
                == 1
            )
