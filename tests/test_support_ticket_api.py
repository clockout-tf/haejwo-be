import logging
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import Runtime
from app.core.exceptions import AppError
from app.core.surface import ApiSurface
from app.main import create_app
from app.modules import service_ops, support
from app.modules.auth import begin_withdrawal
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from app.workers.reconciliation import reconcile_due
from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ["tests.test_service_ops_api"]


def authorize(client, config, token):
    client.cookies.set(config.session_cookie_name, token)
    return {
        "Origin": config.origin,
        "X-CSRF-Token": csrf(config.session_secret, token),
        "Idempotency-Key": str(uuid4()),
    }


def test_본인_문의와_운영_답변_멱등성_및_권한회수(ops_case, monkeypatch):
    operator, runtime, config, ids, sessions = ops_case
    member_config = config.model_copy(update={"api_surface": ApiSurface.MEMBER})
    member_app = create_app(member_config)
    member_app.state.runtime = Runtime(member_config)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        author = issue_session(u, ids["one"])
        other = issue_session(u, ids["two"])
    with TestClient(member_app) as member:
        base = "/api/v1/support/tickets"
        ops_base = "/api/v1/ops/support/tickets"
        assert member.get(base).status_code == 401
        from app.api import request_body

        monkeypatch.setattr(request_body, "MAX_JSON_BYTES", 1024)
        oversized = member.post(
            base,
            headers=authorize(member, member_config, author),
            json={"type": "이용 문의", "body": "x" * 2048},
        )
        assert_error(oversized, 413, "FILE_SIZE_LIMIT")
        operation = member_app.openapi()["paths"]["/api/v1/support/tickets"]["post"]
        assert operation["x-error-codes"]["413"] == ["FILE_SIZE_LIMIT"]
        assert operation["responses"]["413"]["$ref"] == (
            "#/components/responses/Error413"
        )
        invalid_question = member.post(
            base,
            headers=authorize(member, member_config, author),
            json={"type": "이용 문의", "body": "   "},
        )
        assert_error(invalid_question, 422, "VALIDATION_ERROR")
        headers = authorize(member, member_config, author)
        question = {"type": "이용 문의", "body": "일정은 어디에서 보나요?"}
        first = member.post(base, headers=headers, json=question)
        assert first.status_code == 200, first.text
        ticket = first.json()["data"]
        assert (
            member.post(base, headers=headers, json=question).json()["data"]["id"]
            == ticket["id"]
        )
        conflict = member.post(
            base,
            headers=headers,
            json={**question, "body": "같은 키의 다른 문의"},
        )
        assert_error(conflict, 409, "IDEMPOTENCY_CONFLICT")
        assert member.get(base).json()["data"]["items"] == [ticket]
        assert "requester_id" not in ticket
        assert_error(member.get(ops_base), 404, "RESOURCE_NOT_FOUND")
        authorize(member, member_config, other)
        assert member.get(base).json()["data"]["items"] == []
        assert_error(member.get(f"{base}/{ticket['id']}"), 404, "RESOURCE_NOT_FOUND")
        authorize(operator, config, sessions["outsider"])
        assert_error(operator.get(ops_base), 403, "ACCESS_DENIED")
        assert_error(operator.get(f"{ops_base}/{ticket['id']}"), 403, "ACCESS_DENIED")
        denied = operator.get(
            f"{ops_base}/{ticket['id']}", params={"purpose": "team_creation"}
        )
        assert_error(denied, 403, "ACCESS_DENIED")
        assert ids["one"] not in denied.text
        ops_headers = authorize(operator, config, sessions["operator"])
        reply_url = f"{ops_base}/{ticket['id']}/replies"
        assert operator.get(ops_base).json()["data"]["items"] == [ticket]
        detail = operator.get(f"{ops_base}/{ticket['id']}")
        assert (
            assert_success("/ops/support/tickets/{ticket_id}", "get", detail) == ticket
        )
        team_request = operator.get(
            f"{ops_base}/{ticket['id']}", params={"purpose": "team_creation"}
        )
        team_detail = assert_success(
            "/ops/support/tickets/{ticket_id}", "get", team_request
        )
        assert team_detail["requester_id"] == ids["one"]
        with runtime.engine.begin() as connection:
            owner_state_before = UnitOfWork(connection).get("users", ids["one"])[
                "state_version"
            ]
        answer = {"body": "상단 달력 버튼에서 일정을 확인하세요."}
        reply = operator.post(reply_url, headers=ops_headers, json=answer)
        assert reply.status_code == 200, reply.text
        assert reply.json()["data"]["delivery_status"] == "pending"
        assert (
            operator.post(reply_url, headers=ops_headers, json=answer).json()["data"]
            == reply.json()["data"]
        )
        authorize(member, member_config, author)
        detail = member.get(f"{base}/{ticket['id']}").json()["data"]
        assert detail["status"] == "answered"
        assert detail["replies"] == [reply.json()["data"]]
        assert "requester_id" not in detail
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            deliveries = u.rows("support_email_deliveries")
            assert len(deliveries) == 1
            assert "example.test" not in deliveries[0]["recipient_ciphertext"]
            jobs = u.rows("jobs", kind="send_support_email")
            assert len(jobs) == 1
            assert jobs[0]["target_id"] == deliveries[0]["id"]
            assert jobs[0]["owner_id"] == ids["one"]
            assert jobs[0]["status"] == "pending"
            assert u.get("users", ids["one"])["state_version"] == owner_state_before + 1
            u.change(
                "service_operator_grants",
                {"user_id": ids["operator"]},
                revoked_at=u.timestamp,
            )
        assert (
            operator.post(reply_url, headers=ops_headers, json=answer).status_code
            == 403
        )


def test_팀생성문의_작성자조회는_감사실패_만료_권한회수시_차단된다(
    ops_case, monkeypatch
):
    operator, runtime, config, ids, sessions = ops_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        tickets = [
            support.create_ticket(
                unit_of_work,
                ids["one"],
                {"type": "팀 생성", "body": "팀 생성 요청"},
                {},
                {},
                runtime,
            )
            for _ in range(2)
        ]
    authorize(operator, config, sessions["operator"])
    first_path = f"/api/v1/ops/support/tickets/{tickets[0]['id']}"
    second_path = f"/api/v1/ops/support/tickets/{tickets[1]['id']}"
    params = {"purpose": "team_creation"}
    response = operator.get(first_path, params=params)
    assert response.status_code == 200
    assert response.json()["data"]["requester_id"] == ids["one"]
    with runtime.engine.begin() as connection:
        audit = UnitOfWork(connection).rows(
            "service_operator_audit_events",
            actor_id=ids["operator"],
            action="support_read",
        )
        assert audit

    def fail_audit(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as context:
        context.setattr(service_ops, "audit", fail_audit)
        denied = operator.get(first_path, params=params)
    assert denied.status_code == 500
    assert denied.json()["error"]["code"] == "INTERNAL_ERROR"
    assert ids["one"] not in denied.text

    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        unit_of_work.change(
            "support_tickets",
            {"id": tickets[0]["id"]},
            expires_at=unit_of_work.timestamp - timedelta(seconds=1),
        )
    expired = operator.get(first_path, params=params)
    assert expired.status_code == 404
    assert ids["one"] not in expired.text

    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        unit_of_work.change(
            "service_operator_grants",
            {"user_id": ids["operator"]},
            revoked_at=unit_of_work.timestamp,
        )
    denied = operator.get(second_path, params=params)
    assert denied.status_code == 403
    assert ids["one"] not in denied.text


@pytest.mark.parametrize("outcome", ["accepted", "unknown", "receipt_recorded"])
def test_문의답변발송은_실행권을사용하고_불명확한결과를재전송하지않는다(
    ops_case, outcome, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    operator, runtime, config, ids, sessions = ops_case
    member_config = config.model_copy(update={"api_surface": ApiSurface.MEMBER})
    member_app = create_app(member_config)
    member_app.state.runtime = Runtime(member_config)
    with runtime.engine.begin() as connection:
        token = issue_session(UnitOfWork(connection), ids["one"])
    with TestClient(member_app) as member:
        headers = authorize(member, member_config, token)
        question = member.post(
            "/api/v1/support/tickets",
            headers=headers,
            json={"type": "이용 문의", "body": "알려 주세요."},
        )
        assert question.status_code == 200
        reply_url = (
            f"/api/v1/ops/support/tickets/{question.json()['data']['id']}/replies"
        )
        ops_headers = authorize(operator, config, sessions["operator"])
        response = operator.post(
            reply_url, headers=ops_headers, json={"body": "안내입니다."}
        )
        assert response.status_code == 200

    class MailAdapter:
        def __init__(self) -> None:
            self.calls = []

        def access_token(self) -> str:
            return "test-token"

        def send(self, token: str, recipient: str, text: str) -> str:
            self.calls.append((token, recipient, text))
            if outcome == "unknown":
                raise AppError("RESULT_UNKNOWN", 409, external_result="unknown")
            return "provider-message-id"

    mail = MailAdapter()
    runtime.support_gmail = mail
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        delivery = u.one("support_email_deliveries")
        job = u.one("jobs", kind="send_support_email", target_id=delivery["id"])

    original_mark_accepted = support.mark_accepted
    if outcome == "receipt_recorded":

        def fail_finalize(*args, **kwargs):
            raise AppError("INTERNAL_ERROR", 500)

        monkeypatch.setattr(support, "mark_accepted", fail_finalize)
    assert execute(runtime, job["id"]) is (outcome == "accepted")
    assert not execute(runtime, job["id"])
    assert mail.calls == [("test-token", "one@example.test", "안내입니다.")]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.get("support_email_deliveries", delivery["id"])
        assert current["status"] == ("accepted" if outcome == "accepted" else "unknown")
        assert current["provider_id"] == (
            "provider-message-id" if outcome == "accepted" else None
        )
        if outcome == "receipt_recorded":
            u.change("jobs", {"id": job["id"]}, next_reconcile_at=u.timestamp)
    if outcome == "receipt_recorded":
        monkeypatch.setattr(support, "mark_accepted", original_mark_accepted)
        reconcile_due(runtime)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert (
                u.get("support_email_deliveries", delivery["id"])["status"]
                == "accepted"
            )
            assert u.get("jobs", job["id"])["status"] == "succeeded"
        assert len(mail.calls) == 1
    assert "one@example.test" not in caplog.text
    assert "안내입니다." not in caplog.text
    assert "test-token" not in caplog.text


def test_최초대조후_늦게저장된_고객지원접수증거가_동일epoch에서_재대조를예약한다(
    ops_case, monkeypatch
):
    operator, runtime, config, ids, sessions = ops_case
    member_config = config.model_copy(update={"api_surface": ApiSurface.MEMBER})
    member_app = create_app(member_config)
    member_app.state.runtime = Runtime(member_config)
    with runtime.engine.begin() as connection:
        token = issue_session(UnitOfWork(connection), ids["one"])
    with TestClient(member_app) as member:
        question = member.post(
            "/api/v1/support/tickets",
            headers=authorize(member, member_config, token),
            json={"type": "이용 문의", "body": "알려 주세요."},
        )
        assert question.status_code == 200
        ticket_id = question.json()["data"]["id"]
        reply_url = f"/api/v1/ops/support/tickets/{ticket_id}/replies"
        response = operator.post(
            reply_url,
            headers=authorize(operator, config, sessions["operator"]),
            json={"body": "안내입니다."},
        )
        assert response.status_code == 200

    class MailAdapter:
        def __init__(self) -> None:
            self.calls = []

        def access_token(self) -> str:
            return "test-token"

        def send(self, token: str, recipient: str, text: str) -> str:
            self.calls.append((token, recipient, text))
            return "provider-message-id"

    mail = MailAdapter()
    runtime.support_gmail = mail
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        delivery = u.one("support_email_deliveries")
        job = u.one("jobs", kind="send_support_email", target_id=delivery["id"])

    from app.modules.workflow.jobs import recover_expired_jobs
    from app.workers import engine as worker_engine
    from app.workers.engine import update_failure_target

    receipt_write_started = Event()
    allow_receipt_write = Event()
    receipt_write_completed = Event()
    record_receipt = worker_engine.record_external_receipt

    def record_receipt_after_first_check(*args):
        receipt_write_started.set()
        assert allow_receipt_write.wait(timeout=30)
        record_receipt(*args)
        receipt_write_completed.set()

    monkeypatch.setattr(
        worker_engine, "record_external_receipt", record_receipt_after_first_check
    )
    with ThreadPoolExecutor(max_workers=1) as workers:
        execution = workers.submit(execute, runtime, job["id"])
        assert receipt_write_started.wait(timeout=10)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            current_job = u.get("jobs", job["id"])
            attempt = u.one(
                "job_attempts", job_id=job["id"], lease_epoch=current_job["lease_epoch"]
            )
            u.change(
                "job_attempts",
                {"id": attempt["id"]},
                started_at=u.timestamp - timedelta(seconds=91),
            )
            expired = recover_expired_jobs(u)
            assert any(row[0]["id"] == job["id"] for row in expired)
            for failure in expired:
                update_failure_target(u, *failure)
            u.change("jobs", {"id": job["id"]}, next_reconcile_at=u.timestamp)

        reconcile_due(runtime)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            current_job = u.get("jobs", job["id"])
            assert current_job["status"] == "unknown"
            assert current_job["next_reconcile_at"] is None
            assert (
                u.get("support_email_deliveries", delivery["id"])["status"] == "unknown"
            )

        allow_receipt_write.set()
        assert not execution.result(timeout=10)
        assert receipt_write_completed.is_set()

    assert len(mail.calls) == 1
    assert not execute(runtime, job["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current_job = u.get("jobs", job["id"])
        attempt = u.one("job_attempts", job_id=job["id"])
        assert current_job["status"] == "unknown"
        assert current_job["next_reconcile_at"] <= u.timestamp
        assert attempt["provider_result_ref"] == "provider-message-id"

    reconcile_due(runtime)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current_job = u.get("jobs", job["id"])
        current_delivery = u.get("support_email_deliveries", delivery["id"])
        attempt = u.one("job_attempts", job_id=job["id"])
        assert current_job["status"] == "succeeded"
        assert current_delivery["status"] == "accepted"
        assert current_delivery["provider_id"] == "provider-message-id"
        assert attempt["outcome"] == "succeeded"
    assert len(mail.calls) == 1


def test_발송작업등록에실패하면_문의답변과상태변경을롤백한다(ops_case, monkeypatch):
    operator, runtime, config, ids, sessions = ops_case
    member_config = config.model_copy(update={"api_surface": ApiSurface.MEMBER})
    member_app = create_app(member_config)
    member_app.state.runtime = Runtime(member_config)
    with runtime.engine.begin() as connection:
        token = issue_session(UnitOfWork(connection), ids["one"])
    with TestClient(member_app) as member:
        headers = authorize(member, member_config, token)
        question = member.post(
            "/api/v1/support/tickets",
            headers=headers,
            json={"type": "이용 문의", "body": "알려 주세요."},
        )
        ticket_id = question.json()["data"]["id"]

    def fail_registration(*args, **kwargs):
        raise AppError("INTEGRATION_UNAVAILABLE", 503)

    monkeypatch.setattr(
        "app.modules.support.service.workflow.register_job", fail_registration
    )
    ops_headers = authorize(operator, config, sessions["operator"])
    response = operator.post(
        f"/api/v1/ops/support/tickets/{ticket_id}/replies",
        headers=ops_headers,
        json={"body": "안내입니다."},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "INTEGRATION_UNAVAILABLE"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("support_tickets", ticket_id)["status"] == "open"
        assert len(u.rows("support_messages", ticket_id=ticket_id)) == 1
        assert not u.rows("support_email_deliveries")
        assert not u.rows("jobs", kind="send_support_email")


def test_탈퇴가먼저확정되면_문의답변과발송을등록하지않는다(ops_case):
    operator, runtime, config, ids, sessions = ops_case
    member_config = config.model_copy(update={"api_surface": ApiSurface.MEMBER})
    member_app = create_app(member_config)
    member_app.state.runtime = Runtime(member_config)
    with runtime.engine.begin() as connection:
        token = issue_session(UnitOfWork(connection), ids["one"])
    with TestClient(member_app) as member:
        headers = authorize(member, member_config, token)
        question = member.post(
            "/api/v1/support/tickets",
            headers=headers,
            json={"type": "이용 문의", "body": "알려 주세요."},
        )
        ticket_id = question.json()["data"]["id"]
    headers = authorize(operator, config, sessions["operator"])
    started = Event()

    def reply():
        started.set()
        return operator.post(
            f"/api/v1/ops/support/tickets/{ticket_id}/replies",
            headers=headers,
            json={"body": "안내입니다."},
        )

    with ThreadPoolExecutor(max_workers=1) as executor:
        with runtime.engine.begin() as connection:
            begin_withdrawal(UnitOfWork(connection), ids["one"])
            future = executor.submit(reply)
            assert started.wait(timeout=2)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.2)
        response = future.result(timeout=5)
    assert response.status_code == 404
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.rows("support_email_deliveries")
        assert not u.rows("jobs", kind="send_support_email")
