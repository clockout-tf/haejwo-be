from uuid import uuid4

from fastapi.testclient import TestClient

from app.bootstrap import Runtime
from app.core.surface import ApiSurface
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork

pytest_plugins = ["tests.test_service_ops_api"]


def authorize(client, config, token):
    client.cookies.set(config.api_surface.cookie_name, token)
    return {
        "Origin": config.origin,
        "X-CSRF-Token": csrf(config.session_secret, token),
        "Idempotency-Key": str(uuid4()),
    }


def test_본인_문의와_운영_답변_멱등성_및_권한회수(ops_case):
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
        headers = authorize(member, member_config, author)
        question = {"type": "이용 문의", "body": "일정은 어디에서 보나요?"}
        first = member.post(base, headers=headers, json=question)
        assert first.status_code == 200, first.text
        ticket = first.json()["data"]
        assert (
            member.post(base, headers=headers, json=question).json()["data"]["id"]
            == ticket["id"]
        )
        assert member.get(base).json()["data"]["items"] == [ticket]
        assert member.get(ops_base).status_code == 404
        authorize(member, member_config, other)
        assert member.get(base).json()["data"]["items"] == []
        assert member.get(f"{base}/{ticket['id']}").status_code == 404
        authorize(operator, config, sessions["outsider"])
        assert operator.get(ops_base).status_code == 403
        ops_headers = authorize(operator, config, sessions["operator"])
        reply_url = f"{ops_base}/{ticket['id']}/replies"
        assert operator.get(ops_base).json()["data"]["items"] == [ticket]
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
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            deliveries = u.rows("support_email_deliveries")
            assert len(deliveries) == 1
            assert "example.test" not in deliveries[0]["recipient_ciphertext"]
            u.change(
                "service_operator_grants",
                {"user_id": ids["operator"]},
                revoked_at=u.timestamp,
            )
        assert (
            operator.post(reply_url, headers=ops_headers, json=answer).status_code
            == 403
        )
