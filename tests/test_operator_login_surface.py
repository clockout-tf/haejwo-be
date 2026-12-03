"""회원과 운영 로그인은 각각의 호스트와 세션으로만 성립한다."""

from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import ApiRuntime, Runtime
from app.core.surface import ApiSurface
from app.main import create_app
from app.modules.auth import oauth
from app.modules.auth.service import issue_session
from app.platform.database.store import UnitOfWork

pytest_plugins = ["tests.test_service_ops_api"]


def test_회원과_운영_세션은_서로_바꿔_쓸_수_없다(ops_case):
    operator, runtime, config, ids, sessions = ops_case
    member_config = config.model_copy(update={"api_surface": ApiSurface.MEMBER})
    member_app = create_app(member_config)
    member_app.state.runtime = Runtime(member_config)
    with runtime.engine.begin() as connection:
        member_token = issue_session(UnitOfWork(connection), ids["operator"])
    with TestClient(member_app) as member:
        member.cookies.set(ApiSurface.MEMBER.cookie_name, member_token)
        assert member.get("/api/v1/me").status_code == 200
        assert member.get("/api/v1/ops/teams").status_code == 404
        assert member.get("/openapi.json").status_code == 404
        operator.cookies.set(ApiSurface.OPERATOR.cookie_name, member_token)
        assert operator.get("/api/v1/ops/teams").status_code == 401
        operator.cookies.set(ApiSurface.OPERATOR.cookie_name, "ops." + member_token)
        assert operator.get("/api/v1/ops/teams").status_code == 401
        operator.cookies.set(ApiSurface.OPERATOR.cookie_name, sessions["operator"])
        assert operator.get("/api/v1/ops/teams").status_code == 200
        assert operator.get("/api/v1/dashboard").status_code == 404
        member.cookies.set(ApiSurface.MEMBER.cookie_name, sessions["operator"])
        assert member.get("/api/v1/me").status_code == 401
        member.cookies.set(
            ApiSurface.MEMBER.cookie_name, sessions["operator"].removeprefix("ops.")
        )
        assert member.get("/api/v1/me").status_code == 401


@pytest.mark.parametrize(
    "subject, expected",
    [
        ("operator", "/"),
        ("outsider", "/?login=denied"),
        ("unregistered", "/?login=denied"),
    ],
)
def test_운영_콜백은_승인된_기존_계정만_로그인하고_연동은_변경하지_않는다(
    ops_case, monkeypatch, subject, expected
):
    client, runtime, _, _, _ = ops_case

    def identity(*args):
        return (
            {"started_at": datetime.now(UTC).isoformat()},
            {"sub": f"service-ops-{subject}"},
            {},
        )

    monkeypatch.setattr(oauth, "exchange_callback", identity)
    login = client.get(
        "/api/v1/auth/google/callback?code=test&state=test", follow_redirects=False
    )
    assert login.status_code == 303
    assert login.headers["location"] == expected
    assert (ApiSurface.OPERATOR.cookie_name in login.cookies) == (expected == "/")
    assert ApiSurface.MEMBER.cookie_name not in login.cookies
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.rows("integrations")
        assert not u.one("users", google_sub="service-ops-unregistered")
    if expected == "/":
        assert client.get("/api/v1/me").json()["data"]["is_service_admin"] is True


def test_운영_인증은_신원_확인만_요청하고_회원_oauth_state와_분리한다(
    ops_case, monkeypatch
):
    client, _, config, _, _ = ops_case
    config.google_client_id = "internal-test-client"
    keys = []

    class StateStore:
        def set(self, key, *args, **kwargs):
            keys.append(key)
            return True

    monkeypatch.setattr(oauth, "redis_client", lambda _: StateStore())
    path = "/api/v1/auth/google/start"
    headers = {"origin": config.origin}
    assert (
        client.post(
            path,
            json={"requested_scopes": ["drive_read"], "return_to": "/"},
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        client.post(
            path,
            json={"requested_scopes": ["identity"], "return_to": "/review"},
            headers=headers,
        ).status_code
        == 422
    )
    response = client.post(
        path, json={"requested_scopes": ["identity"], "return_to": "/"}, headers=headers
    )
    assert response.status_code == 200
    query = parse_qs(urlsplit(response.json()["data"]["authorization_url"]).query)
    assert query["access_type"] == ["online"]
    assert query["client_id"] == ["internal-test-client"]
    assert "drive" not in query["scope"][0]
    assert keys == ["operator-oauth:" + query["state"][0]]
    assert "haejwo_test_oauth_operator" in response.cookies


def test_운영_프로세스는_업무_자료_저장소와_AI_클라이언트를_생성하지_않는다(ops_case):
    _, _, config, _, _ = ops_case
    app = create_app(config)
    with TestClient(app) as client:
        assert type(app.state.runtime) is ApiRuntime
        assert client.get("/api/v1/health").status_code == 200
