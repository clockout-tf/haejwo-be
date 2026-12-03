"""문의 삭제 시 연결된 답변과 발송 정보도 정리하는지 확인한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.bootstrap import Runtime
from app.core.surface import ApiSurface
from app.main import create_app
from app.modules.auth import begin_withdrawal
from app.modules.auth.service import issue_session
from app.modules.lifecycle.deletion import impact
from app.modules.lifecycle.purge import expire_due, withdraw
from app.modules.support import create_reply
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute, recover
from tests.test_support_ticket_api import authorize

pytest_plugins = ["tests.test_service_ops_api"]


def _ticket_with_reply(ops_case, owner="one", *, reply=True):
    operator, runtime, config, ids, sessions = ops_case
    member_config = config.model_copy(update={"api_surface": ApiSurface.MEMBER})
    member_app = create_app(member_config)
    member_app.state.runtime = Runtime(member_config)
    with runtime.engine.begin() as connection:
        token = issue_session(UnitOfWork(connection), ids[owner])
    with TestClient(member_app) as member:
        headers = authorize(member, member_config, token)
        response = member.post(
            "/api/v1/support/tickets",
            headers=headers,
            json={"type": "문의", "body": "질문"},
        )
        assert response.status_code == 200
        ticket_id = response.json()["data"]["id"]
    # 답변 등록 시 문의에 남은 기간이 90일보다 짧은 상황을 재현한다.
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        ticket = u.get("support_tickets", ticket_id)
        assert ticket["expires_at"] - ticket["created_at"] == timedelta(days=90)
        u.change(
            "support_tickets",
            {"id": ticket_id},
            expires_at=u.timestamp + timedelta(days=10),
        )
    if reply:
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
    return runtime, ids, ticket_id, question["id"]


def test_답변과_수신주소의_보존기한은_문의기한을넘지않는다(ops_case):
    runtime, _, ticket_id, _ = _ticket_with_reply(ops_case)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        ticket = u.get("support_tickets", ticket_id)
        reply = u.one("support_messages", ticket_id=ticket_id, author_kind="operator")
        delivery = u.one("support_email_deliveries", message_id=reply["id"])
        assert reply["expires_at"] == ticket["expires_at"]
        assert delivery["expires_at"] == ticket["expires_at"]


def test_문의만료는_유효한답변과_수신주소와_발송작업도함께삭제한다(ops_case):
    runtime, _, ticket_id, question_id = _ticket_with_reply(ops_case)
    _, _, other_ticket_id, _ = _ticket_with_reply(ops_case, owner="two")
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        reply = u.one("support_messages", ticket_id=ticket_id, author_kind="operator")
        delivery = u.one("support_email_deliveries", message_id=reply["id"])
        job = u.one("jobs", kind="send_support_email", target_id=delivery["id"])
        assert reply["expires_at"] > u.timestamp
        assert delivery["expires_at"] > u.timestamp
        # 자식의 기록이 아직 유효하더라도 문의 삭제 범위에 함께 들어가야 한다.
        u.change(
            "support_tickets",
            {"id": ticket_id},
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        expire_due(u, runtime)
        assert u.one("support_tickets", id=ticket_id, live=False) is None
        assert u.one("support_messages", id=question_id, live=False) is None
        assert u.one("support_messages", id=reply["id"], live=False) is None
        assert u.one("support_email_deliveries", id=delivery["id"], live=False) is None
        assert u.one("jobs", id=job["id"], live=False) is None
        assert u.get("support_tickets", other_ticket_id)["status"] == "answered"
        other_reply = u.one(
            "support_messages", ticket_id=other_ticket_id, author_kind="operator"
        )
        assert other_reply["body"] == "답변"
        assert u.one("support_email_deliveries", message_id=other_reply["id"])


def test_만료직전답변과_정리작업이겹쳐도_답변과수신주소를함께삭제한다(ops_case):
    runtime, ids, ticket_id, _ = _ticket_with_reply(ops_case, reply=False)
    reply_ready, release_reply, cleanup_started = Event(), Event(), Event()
    cleanup_pid = []

    def make_reply():
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.lock_users(ids["operator"], ids["one"])
            result = create_reply(
                u,
                ids["operator"],
                {"body": "답변"},
                {"ticket_id": ticket_id},
                {},
                runtime,
            )
            reply_ready.set()
            if not release_reply.wait(timeout=10):
                raise TimeoutError("문의 만료 정리 대기 시간 초과")
        return result["id"]

    def cleanup():
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            cleanup_pid.append(
                connection.execute(sa.text("SELECT pg_backend_pid()")).scalar_one()
            )
            ticket = u.get("support_tickets", ticket_id)
            u.timestamp = ticket["expires_at"] + timedelta(microseconds=1)
            cleanup_started.set()
            expire_due(u, runtime)

    with ThreadPoolExecutor(max_workers=2) as pool:
        reply_future = pool.submit(make_reply)
        try:
            assert reply_ready.wait(timeout=5)
            cleanup_future = pool.submit(cleanup)
            assert cleanup_started.wait(timeout=5)
            deadline = monotonic() + 5
            blocked = False
            while monotonic() < deadline:
                with runtime.engine.connect() as connection:
                    blocked = connection.execute(
                        sa.text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"),
                        {"pid": cleanup_pid[0]},
                    ).scalar_one()
                if blocked:
                    break
                release_reply.wait(timeout=0.01)
            assert blocked
        finally:
            release_reply.set()
        reply_id = reply_future.result(timeout=10)
        cleanup_future.result(timeout=10)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("support_tickets", id=ticket_id, live=False) is None
        assert u.one("support_messages", id=reply_id, live=False) is None
        assert (
            u.one("support_email_deliveries", message_id=reply_id, live=False) is None
        )


def test_탈퇴하면_문의와답변과암호화된수신주소를삭제한다(ops_case):
    runtime, ids, ticket_id, _ = _ticket_with_reply(ops_case)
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


def test_실제탈퇴확정과삭제처리에서_답변과수신주소를삭제한다(ops_case):
    runtime, ids, ticket_id, _ = _ticket_with_reply(ops_case)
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


def test_유효한문의의_답변발송작업을완료한다(ops_case):
    runtime, _, ticket_id, _ = _ticket_with_reply(ops_case)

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
        u.change(
            "support_tickets",
            {"id": ticket_id},
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        expire_due(u, runtime)
        assert u.one("support_messages", id=reply["id"], live=False) is None
        assert u.one("support_email_deliveries", id=delivery["id"], live=False) is None
        assert u.one("jobs", id=job["id"], live=False) is None


def test_문의만료후_정리전에도_답변발송을차단한다(ops_case):
    runtime, _, ticket_id, _ = _ticket_with_reply(ops_case)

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
        u.change(
            "support_tickets",
            {"id": ticket_id},
            expires_at=u.timestamp - timedelta(seconds=1),
        )
    assert not execute(runtime, job["id"])
    assert mail.calls == 0


def test_답변발송을준비하는동안_문의가만료되면_외부발송을차단한다(ops_case):
    runtime, _, ticket_id, _ = _ticket_with_reply(ops_case)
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
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(execute, runtime, job["id"])
        try:
            assert started.wait(timeout=5)
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                u.change(
                    "support_tickets",
                    {"id": ticket_id},
                    expires_at=u.timestamp - timedelta(seconds=1),
                )
                expire_due(u, runtime)
        finally:
            resume.set()
        assert not future.result(timeout=10)
    assert mail.sent == 0
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("support_tickets", id=ticket_id, live=False) is None
        assert u.one("support_messages", id=reply["id"], live=False) is None
        assert u.one("support_email_deliveries", id=delivery["id"], live=False) is None
        assert u.one("jobs", id=job["id"], live=False) is None


@pytest.mark.parametrize("locked_resource", ["user", "delivery"])
def test_발송확정잠금을기다리는동안_문의가만료되면_발송하지않는다(
    ops_case, locked_resource
):
    runtime, ids, ticket_id, _ = _ticket_with_reply(ops_case)
    token_requested, resume = Event(), Event()

    class MailAdapter:
        def __init__(self) -> None:
            self.sent = 0

        def access_token(self) -> str:
            token_requested.set()
            if not resume.wait(timeout=10):
                raise TimeoutError("발송 준비 대기 시간 초과")
            return "test-token"

        def send(self, token: str, recipient: str, body: str) -> str:
            self.sent += 1
            return "test-message-id"

    runtime.support_gmail = mail = MailAdapter()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        reply = u.one("support_messages", ticket_id=ticket_id, author_kind="operator")
        delivery = u.one("support_email_deliveries", message_id=reply["id"])
        job = u.one("jobs", kind="send_support_email", target_id=delivery["id"])

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(execute, runtime, job["id"])
        try:
            assert token_requested.wait(timeout=5)
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                if locked_resource == "user":
                    u.lock_users(ids["one"])
                else:
                    u.get("support_email_deliveries", delivery["id"], lock=True)
                blocker = connection.execute(
                    sa.text("SELECT pg_backend_pid()")
                ).scalar_one()
                expires_at = connection.execute(
                    sa.text("SELECT clock_timestamp() + interval '3 seconds'")
                ).scalar_one()
                u.change("support_tickets", {"id": ticket_id}, expires_at=expires_at)
                u.change(
                    "support_messages", {"ticket_id": ticket_id}, expires_at=expires_at
                )
                u.change(
                    "support_email_deliveries",
                    {"id": delivery["id"]},
                    expires_at=expires_at,
                )
                resume.set()
                deadline = monotonic() + 2
                blocked = False
                while monotonic() < deadline:
                    with runtime.engine.connect() as other:
                        blocked = other.execute(
                            sa.text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE :blocker = ANY(pg_blocking_pids(pid)))"
                            ),
                            {"blocker": blocker},
                        ).scalar_one()
                    if blocked:
                        break
                    Event().wait(0.01)
                assert blocked
                assert (
                    connection.execute(
                        sa.select(sa.func.clock_timestamp())
                    ).scalar_one()
                    < expires_at
                )
                connection.execute(
                    sa.text(
                        "SELECT pg_sleep(GREATEST(EXTRACT(EPOCH FROM "
                        "(:deadline - clock_timestamp())), 0) + 0.05)"
                    ),
                    {"deadline": expires_at},
                )
        finally:
            resume.set()
        assert not future.result(timeout=10)
    assert mail.sent == 0
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        attempt = u.one("job_attempts", job_id=job["id"], live=False)
        assert attempt["effect_started_at"] is None


def test_답변발송을준비하는동안_탈퇴가확정되면_외부발송을차단한다(ops_case):
    runtime, ids, ticket_id, _ = _ticket_with_reply(ops_case)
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
