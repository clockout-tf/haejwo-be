"""가입자 조회 API의 실제 응답을 공식 계약과 대조한다."""

import pytest
from fastapi.testclient import TestClient

from app.core.contracts import CONTRACT, resolve, validate
from app.modules.auth.service import issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_success

pytest_plugins = ("tests.test_security_boundaries",)


@pytest.mark.parametrize(
    "path",
    [
        "/me",
        "/me/nickname",
        "/templates/mine",
        "/support/tickets",
        "/integrations",
        "/settings",
        "/settings/absences",
        "/sources",
        "/channels",
        "/dashboard",
        "/workflows",
        "/schedules",
        "/documents",
        "/review-requests",
        "/received-reports",
        "/evidence-tasks",
        "/requests",
        "/confirmations",
        "/sync",
    ],
)
def test_본인_조회_API는_성공_응답_계약을_지킨다(clients, path):
    app, runtime, ids = clients
    with runtime.engine.begin() as connection:
        session = issue_session(UnitOfWork(connection), ids["author"])
    client = TestClient(app)
    client.cookies.set("haejwo_session", session)

    response = client.get("/api/v1" + path)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    operation = CONTRACT["paths"][path]["get"]
    schema = resolve(operation["responses"]["200"])["content"]["application/json"][
        "schema"
    ]
    validate(schema, response.json())
    assert response.json()["request_id"] == response.headers["X-Request-ID"]


def test_연동_목록은_로그인한_사용자의_연동만_반환한다(clients):
    app, runtime, ids = clients
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        sessions = {
            role: issue_session(unit_of_work, ids[role])
            for role in ("author", "outsider")
        }
        integration_ids = {
            role: unit_of_work.one("integrations", user_id=ids[role])["id"]
            for role in sessions
        }

    with TestClient(app) as client:
        for role, other in (("author", "outsider"), ("outsider", "author")):
            client.cookies.set("haejwo_session", sessions[role])
            data = assert_success(
                "/integrations", "get", client.get("/api/v1/integrations")
            )
            returned_ids = {item["id"] for item in data["items"]}
            assert integration_ids[role] in returned_ids
            assert integration_ids[other] not in returned_ids
