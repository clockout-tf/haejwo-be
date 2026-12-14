"""회원과 운영 로그인은 각각의 호스트와 세션으로만 성립한다."""

from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import ApiRuntime, Runtime
from app.core.surface import ApiSurface
from app.main import create_app
from app.modules.auth import csrf, oauth
from app.modules.auth.service import issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error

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
        assert_error(member.get("/api/v1/ops/teams"), 404, "RESOURCE_NOT_FOUND")
        assert_error(
            member.post("/api/v1/ops/auth/google/start"),
            404,
            "RESOURCE_NOT_FOUND",
        )
        assert member.get("/openapi.json").status_code == 404
        assert ApiSurface.OPERATOR.cookie_name == "__Host-haejwo_ops"
        assert config.session_cookie_name == "haejwo_test_ops_session"
        operator.cookies.set(config.session_cookie_name, member_token)
        assert operator.get("/api/v1/ops/teams").status_code == 401
        operator.cookies.set(config.session_cookie_name, "ops." + member_token)
        assert operator.get("/api/v1/ops/teams").status_code == 401
        operator.cookies.set(config.session_cookie_name, sessions["operator"])
        assert operator.get("/api/v1/ops/teams").status_code == 200
        assert_error(operator.get("/api/v1/dashboard"), 404, "RESOURCE_NOT_FOUND")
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
    client, runtime, config, _, _ = ops_case

    def identity(*args):
        return (
            {"started_at": datetime.now(UTC).isoformat()},
            {"sub": f"service-ops-{subject}"},
            {},
        )

    monkeypatch.setattr(oauth, "exchange_callback", identity)
    login = client.get(
        "/api/v1/ops/auth/google/callback?code=test&state=test", follow_redirects=False
    )
    assert login.status_code == 303
    assert login.headers["location"] == expected
    assert (config.session_cookie_name in login.cookies) == (expected == "/")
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
    path = "/api/v1/ops/auth/google/start"
    headers = {"origin": config.origin}
    response = client.post(path, headers=headers)
    assert response.status_code == 200
    query = parse_qs(urlsplit(response.json()["data"]["authorization_url"]).query)
    assert query["access_type"] == ["online"]
    assert query["client_id"] == ["internal-test-client"]
    assert "drive" not in query["scope"][0]
    assert query["redirect_uri"] == [config.origin + "/api/v1/ops/auth/google/callback"]
    assert keys == ["operator-oauth:" + query["state"][0]]
    assert "haejwo_test_oauth_operator" in response.cookies


def test_운영_로그아웃은_공식_empty_계약과_운영_쿠키를_사용한다(ops_case):
    client, _, config, _, sessions = ops_case
    client.cookies.set(config.session_cookie_name, sessions["operator"])
    response = client.post(
        "/api/v1/ops/auth/logout",
        headers={
            "Origin": config.origin,
            "X-CSRF-Token": csrf(config.session_secret, sessions["operator"]),
        },
    )
    assert response.status_code == 200
    assert "state_version" not in response.json()
    assert config.session_cookie_name in response.headers.get("set-cookie", "")


def test_운영_쿠키는_production_host_cookie_속성을_사용한다(ops_case):
    _, _, config, _, _ = ops_case
    production = config.model_copy(
        update={"app_env": "production", "cookie_secure": True}
    )
    response = oauth._login_response(production, "/", "ops.test-token")
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("__Host-haejwo_ops=")
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert "Path=/" in cookie
    assert "Domain=" not in cookie
    assert "SameSite=lax" in cookie


def test_개발_http_운영_쿠키는_host_prefix를_사용하지_않는다(ops_case):
    _, _, config, _, _ = ops_case
    development = config.model_copy(
        update={"app_env": "development", "cookie_secure": False}
    )
    response = oauth._login_response(development, "/", "ops.test-token")
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("haejwo_ops_session=")
    assert "Secure" not in cookie


def test_운영_프로세스는_업무_자료_저장소와_AI_클라이언트를_생성하지_않는다(ops_case):
    _, _, config, _, _ = ops_case
    app = create_app(config)
    with TestClient(app) as client:
        assert type(app.state.runtime) is ApiRuntime
        assert client.get("/api/v1/health").status_code == 200
