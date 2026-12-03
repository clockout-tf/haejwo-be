"""문의와 답변의 독립 보존 기간을 PostgreSQL에서 확인한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

from fastapi.testclient import TestClient

from app.bootstrap import Runtime
from app.core.surface import ApiSurface
from app.main import create_app
from app.modules.auth import begin_withdrawal
from app.modules.auth.service import issue_session
from app.modules.lifecycle.deletion import impact
from app.modules.lifecycle.purge import expire_due, withdraw
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import has_resource_grant
from app.workers.engine import execute, recover
from tests.test_support_ticket_api import authorize

pytest_plugins = ["tests.test_service_ops_api"]


def _expire_question_with_reply(ops_case):
    operator, runtime, config, ids, sessions = ops_case
    member_config = config.model_copy(update={"api_surface": ApiSurface.MEMBER})
    member_app = create_app(member_config)
    member_app.state.runtime = Runtime(member_config)
    with runtime.engine.begin() as connection:
        token = issue_session(UnitOfWork(connection), ids["one"])
    with TestClient(member_app) as member:
        headers = authorize(member, member_config, token)
        response = member.post(
            "/api/v1/support/tickets",
            headers=headers,
            json={"type": "문의", "body": "질문"},
        )
        assert response.status_code == 200
        ticket_id = response.json()["data"]["id"]
    headers = authorize(operator, config, sessions["operator"])
    response = operator.post(
        f"/api/v1/ops/support/tickets/{ticket_id}/replies",
        headers=headers,
        json={"body": "답변"},
    )
    assert response.status_code == 200
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        question = u.one("support_messages", ticket_id=ticket_id, author_kind="user")
        expired = u.timestamp - timedelta(seconds=1)
        u.change("support_tickets", {"id": ticket_id}, expires_at=expired)
        u.change("support_messages", {"id": question["id"]}, expires_at=expired)
        expire_due(u, runtime)
    return runtime, ids, ticket_id, question["id"]


def test_문의가먼저만료돼도_최소관계와유효한답변을보존한다(ops_case):
    runtime, ids, ticket_id, question_id = _expire_question_with_reply(ops_case)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        ticket = u.one("support_tickets", id=ticket_id, live=False)
        assert ticket["access_state"] == "purged"
        assert ticket["updated_at"] is None
        assert u.one("support_messages", id=question_id, live=False) is None
        reply = u.one("support_messages", ticket_id=ticket_id, author_kind="operator")
        assert reply["body"] == "답변"
        grant = u.one(
            "resource_grants", resource_kind="support_message", resource_id=reply["id"]
        )
        assert grant["expires_at"] == reply["expires_at"]
        assert grant["valid_until"] == reply["expires_at"]
        assert has_resource_grant(
            u, "support_message", reply["id"], ids["one"], "support_owner"
        )
        assert not has_resource_grant(
            u, "support_message", reply["id"], ids["two"], "support_owner"
        )
        assert u.one("support_email_deliveries")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        delivery = u.one("support_email_deliveries", message_id=reply["id"])
        job = u.one("jobs", kind="send_support_email", target_id=delivery["id"])
        expired = u.timestamp - timedelta(seconds=1)
        for table, row in (
            ("support_messages", reply),
            ("support_email_deliveries", delivery),
            ("resource_grants", grant),
            ("jobs", job),
        ):
            u.change(table, {"id": row["id"]}, expires_at=expired)
        expire_due(u, runtime)
        assert u.one("support_tickets", id=ticket_id, live=False) is None
        assert u.one("support_messages", id=reply["id"], live=False) is None
        assert u.one("support_email_deliveries", id=delivery["id"], live=False) is None
        assert u.one("resource_grants", id=grant["id"], live=False) is None


def test_문의만료뒤탈퇴하면_답변과암호화된수신주소도삭제한다(ops_case):
    runtime, ids, ticket_id, _ = _expire_question_with_reply(ops_case)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        reply = u.one("support_messages", ticket_id=ticket_id, author_kind="operator")
        delivery = u.one("support_email_deliveries", message_id=reply["id"])
        affected = impact(u, ids["one"], "account", ids["one"], "account")
        assert {
            ("support_message", reply["id"]),
            ("support_email_delivery", delivery["id"]),
        } <= {(item["kind"], item["id"]) for item in affected}
        begin_withdrawal(u, ids["one"])
        withdraw(u, runtime, ids["one"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("support_messages", id=reply["id"], live=False) is None
        assert u.one("support_email_deliveries", id=delivery["id"], live=False) is None


def test_문의만료뒤_실제탈퇴확정과삭제처리에서_답변과수신주소를삭제한다(ops_case):
    runtime, ids, ticket_id, _ = _expire_question_with_reply(ops_case)
    operator, _, operator_config, _, sessions = ops_case
    member_config = runtime.config.model_copy(update={"api_surface": ApiSurface.MEMBER})
    member_app = create_app(member_config)
    member_app.state.runtime = Runtime(member_config)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        reply = u.one("support_messages", ticket_id=ticket_id, author_kind="operator")
        delivery = u.one("support_email_deliveries", message_id=reply["id"])
        job = u.one("jobs", kind="send_support_email", target_id=delivery["id"])
        token = issue_session(u, ids["one"])
        other_token = issue_session(u, ids["two"])
    with TestClient(member_app) as member:
        other_headers = authorize(member, member_config, other_token)
        other_ticket = member.post(
            "/api/v1/support/tickets",
            headers=other_headers,
            json={"type": "다른 문의", "body": "보존할 질문"},
        )
        assert other_ticket.status_code == 200
        other_id = other_ticket.json()["data"]["id"]
        operator_headers = authorize(operator, operator_config, sessions["operator"])
        other_reply = operator.post(
            f"/api/v1/ops/support/tickets/{other_id}/replies",
            headers=operator_headers,
            json={"body": "보존할 답변"},
        )
        assert other_reply.status_code == 200
        headers = authorize(member, member_config, token)
        preview = member.post(
            "/api/v1/deletions/preview",
            headers=headers,
            json={
                "target_kind": "account",
                "target_id": ids["one"],
                "scope": "account",
            },
        )
        assert preview.status_code == 200, preview.text
        data = preview.json()["data"]
        affected = {(item["kind"], item["id"]) for item in data["affected_resources"]}
        assert ("support_message", reply["id"]) in affected
        assert ("support_email_delivery", delivery["id"]) in affected
        confirmed = member.post(
            f"/api/v1/deletions/{data['id']}/confirm",
            headers=headers,
            json={
                "confirmed": True,
                "remember_scope": False,
                "impact_digest": data["impact_digest"],
                "team_dispositions": [],
            },
        )
        assert confirmed.status_code == 202, confirmed.text

    class MailAdapter:
        def __init__(self) -> None:
            self.calls = 0

        def access_token(self) -> str:
            self.calls += 1
            return "test-token"

    mail = MailAdapter()
    runtime.support_gmail = mail
    assert not execute(runtime, job["id"])
    assert mail.calls == 0
    recover(runtime)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("users", id=ids["one"], live=False) is None
        assert u.one("support_messages", id=reply["id"], live=False) is None
        assert u.one("support_email_deliveries", id=delivery["id"], live=False) is None
        assert u.one("users", id=ids["two"], live=False) is not None
        assert (
            u.one("support_messages", id=other_reply.json()["data"]["id"]) is not None
        )
        assert (
            u.one(
                "support_email_deliveries", message_id=other_reply.json()["data"]["id"]
            )
            is not None
        )


def test_문의만료뒤에도_유효한답변의발송작업을완료한다(ops_case):
    runtime, _, ticket_id, _ = _expire_question_with_reply(ops_case)

    class MailAdapter:
        def __init__(self) -> None:
            self.calls = []

        def access_token(self) -> str:
            return "test-token"

        def send(self, token: str, recipient: str, body: str) -> str:
            self.calls.append((recipient, body))
            return "test-message-id"

    mail = MailAdapter()
    runtime.support_gmail = mail
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        reply = u.one("support_messages", ticket_id=ticket_id, author_kind="operator")
        delivery = u.one("support_email_deliveries", message_id=reply["id"])
        job = u.one("jobs", kind="send_support_email", target_id=delivery["id"])
    assert execute(runtime, job["id"])
    assert mail.calls == [("one@example.test", "답변")]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("support_email_deliveries", delivery["id"])["status"] == "accepted"


def test_답변발송을준비하는동안_탈퇴가확정되면_외부발송을차단한다(ops_case):
    runtime, ids, ticket_id, _ = _expire_question_with_reply(ops_case)
    member_config = runtime.config.model_copy(update={"api_surface": ApiSurface.MEMBER})
    member_app = create_app(member_config)
    member_app.state.runtime = Runtime(member_config)
    started, resume = Event(), Event()

    class MailAdapter:
        def __init__(self) -> None:
            self.sent = 0

        def access_token(self) -> str:
            started.set()
            if not resume.wait(timeout=10):
                raise TimeoutError("발송 준비 대기 시간 초과")
            return "test-token"

        def send(self, token: str, recipient: str, body: str) -> str:
            self.sent += 1
            return "test-message-id"

    mail = MailAdapter()
    runtime.support_gmail = mail
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        reply = u.one("support_messages", ticket_id=ticket_id, author_kind="operator")
        delivery = u.one("support_email_deliveries", message_id=reply["id"])
        job = u.one("jobs", kind="send_support_email", target_id=delivery["id"])
        token = issue_session(u, ids["one"])
    with TestClient(member_app) as member, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(execute, runtime, job["id"])
        try:
            assert started.wait(timeout=5)
            headers = authorize(member, member_config, token)
            preview = member.post(
                "/api/v1/deletions/preview",
                headers=headers,
                json={
                    "target_kind": "account",
                    "target_id": ids["one"],
                    "scope": "account",
                },
            )
            assert preview.status_code == 200, preview.text
            data = preview.json()["data"]
            confirmed = member.post(
                f"/api/v1/deletions/{data['id']}/confirm",
                headers=headers,
                json={
                    "confirmed": True,
                    "remember_scope": False,
                    "impact_digest": data["impact_digest"],
                    "team_dispositions": [],
                },
            )
            assert confirmed.status_code == 202, confirmed.text
        finally:
            resume.set()
        assert not future.result(timeout=10)
    assert mail.sent == 0
    recover(runtime)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("support_email_deliveries", id=delivery["id"], live=False) is None
        assert u.one("support_messages", id=reply["id"], live=False) is None


def test_답변의직접권한이회수되면_메일을발송하지않는다(ops_case):
    runtime, _, ticket_id, _ = _expire_question_with_reply(ops_case)

    class MailAdapter:
        def __init__(self) -> None:
            self.calls = 0

        def access_token(self) -> str:
            self.calls += 1
            return "test-token"

    mail = MailAdapter()
    runtime.support_gmail = mail
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        reply = u.one("support_messages", ticket_id=ticket_id, author_kind="operator")
        delivery = u.one("support_email_deliveries", message_id=reply["id"])
        job = u.one("jobs", kind="send_support_email", target_id=delivery["id"])
        grant = u.one(
            "resource_grants", resource_kind="support_message", resource_id=reply["id"]
        )
        u.change("resource_grants", {"id": grant["id"]}, revoked_at=u.timestamp)
    assert not execute(runtime, job["id"])
    assert mail.calls == 0
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("support_email_deliveries", delivery["id"])["status"] == "failed"
        affected = impact(u, job["owner_id"], "account", job["owner_id"], "account")
        assert ("support_message", reply["id"]) in {
            (x["kind"], x["id"]) for x in affected
        }
