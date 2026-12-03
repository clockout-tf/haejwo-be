"""문의와 답변의 독립 보존 기간을 PostgreSQL에서 확인한다."""

from datetime import timedelta

from fastapi.testclient import TestClient

from app.bootstrap import Runtime
from app.core.surface import ApiSurface
from app.main import create_app
from app.modules.auth.service import issue_session
from app.modules.lifecycle.purge import expire_due
from app.platform.database.store import UnitOfWork
from tests.test_support_ticket_api import authorize

pytest_plugins = ["tests.test_service_ops_api"]


def test_문의가먼저만료돼도_최소관계와유효한답변을보존한다(ops_case):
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
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        ticket = u.one("support_tickets", id=ticket_id, live=False)
        assert ticket["access_state"] == "purged"
        assert ticket["updated_at"] is None
        assert u.one("support_messages", id=question["id"], live=False) is None
        assert u.one("support_messages", ticket_id=ticket_id, author_kind="operator")
        assert u.one("support_email_deliveries")
