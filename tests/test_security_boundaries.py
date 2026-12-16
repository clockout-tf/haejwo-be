"""Security boundary tests using isolated PostgreSQL and provider stubs."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from redis import Redis

from app.bootstrap import Runtime
from app.core.config import Config
from app.core.contracts import SCHEMAS, validate
from app.main import create_app
from app.modules.auth import oauth
from app.platform.database.schema import metadata
from scripts.seed import seed
from tests.fixtures.pdf_fonts import pdf_font_paths


@pytest.fixture
def clients(tmp_path, postgres_database_url, isolated_redis_url):
    regular, bold = pdf_font_paths()
    config = Config(
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
        redis_url=isolated_redis_url,
        document_index_backend="memory",
        storage_dir=tmp_path / "storage",
        session_secret="local-test-only",
        google_client_id="fixture-client",
        origin="http://testserver",
        pdf_font_regular=regular,
        pdf_font_bold=bold,
    )
    runtime = Runtime(config)
    metadata.create_all(runtime.engine)
    ids = seed(runtime.engine)
    redis = Redis.from_url(isolated_redis_url)
    redis.delete(
        *(f"member-lookup:admission:{{{user_id}}}" for user_id in ids.values())
    )
    redis.close()
    app = create_app(config)
    app.state.runtime = runtime
    yield app, runtime, ids
    runtime.engine.dispose()


def test_public_json_is_stream_limited(clients, monkeypatch):
    from app.api import request_body

    app, _, _ = clients
    monkeypatch.setattr(request_body, "MAX_JSON_BYTES", 1024)
    response = TestClient(app).post(
        "/api/v1/auth/google/start",
        json={"requested_scopes": [], "return_to": "/" + "x" * 2048},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "FILE_SIZE_LIMIT"
    assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
    assert response.headers["Cache-Control"] == "no-store"
    validate(SCHEMAS["ErrorResponse"], response.json())


def test_google_login_rejects_external_and_malformed_return_to(clients):
    app, _, _ = clients
    client = TestClient(app)
    invalid_targets = (
        "/\t///example.com",
        "/line\nbreak",
        "/del\x7f",
        "/encoded%0acontrol",
        "https://example.com",
        "//example.com",
        "/path//child",
        "/\\example.com",
        "/%2f%2fevil.example",
        "/%5cevil.example",
        "/bad%escape",
        "/../login",
    )

    for target in invalid_targets:
        response = client.post(
            "/api/v1/auth/google/start",
            json={"requested_scopes": [], "return_to": target},
        )

        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_google_state_is_bound_to_initiating_browser(clients, monkeypatch):
    import httpx2

    app, runtime, _ = clients

    class Cache:
        def __init__(self):
            self.data = {}

        def set(self, key, value, **kwargs):
            self.data[key] = value
            return True

        def get(self, key):
            return self.data.get(key)

        def getdel(self, key):
            return self.data.pop(key, None)

    class Provider:
        def protect_credentials(self, values):
            return {"fixture": True}

    class Claims(dict):
        pass

    class Response:
        status_code = 200

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    cache = Cache()
    runtime.adapters.google = Provider()
    monkeypatch.setattr(oauth, "redis_client", lambda _: cache)
    calls = []

    def post(*args, **kwargs):
        calls.append("exchange")
        return Response(
            {
                "id_token": "fixture",
                "access_token": "fixture",
                "scope": "openid email profile",
            }
        )

    monkeypatch.setattr(httpx2, "post", post)
    monkeypatch.setattr(httpx2, "get", lambda *a, **k: Response({"keys": []}))
    monkeypatch.setattr(
        oauth,
        "_validated_google_id_token",
        lambda _token, _keys, _client_id, nonce: Claims(
            sub="fixture-sub",
            email="fixture@example.test",
            email_verified=True,
            nonce=nonce,
        ),
    )
    first = TestClient(app)
    other = TestClient(app)

    result = first.post(
        "/api/v1/auth/google/start",
        json={"requested_scopes": [], "return_to": "/"},
    )
    assert result.status_code == 200
    state = parse_qs(urlsplit(result.json()["data"]["authorization_url"]).query)[
        "state"
    ][0]
    assert first.cookies.get("haejwo_test_oauth")

    wrong_browser_cancel = other.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "error": "access_denied"},
        follow_redirects=False,
    )
    assert wrong_browser_cancel.status_code == 400
    assert wrong_browser_cancel.json()["error"]["code"] == "OAUTH_STATE_INVALID"
    assert cache.get("oauth:" + state)
    assert calls == []

    other_provider_error = first.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "error": "server_error"},
        follow_redirects=False,
    )
    assert other_provider_error.status_code == 400
    assert other_provider_error.json()["error"]["code"] == "OAUTH_STATE_INVALID"
    assert cache.get("oauth:" + state)
    assert calls == []

    cancelled_login = first.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "error": "access_denied"},
        follow_redirects=False,
    )
    assert cancelled_login.status_code == 303
    assert cancelled_login.headers["location"] == "/?oauth=cancelled"
    assert cancelled_login.headers["cache-control"] == "no-store"
    assert "haejwo_session" not in first.cookies
    assert cache.get("oauth:" + state) is None
    assert calls == []

    replay_cancel = first.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "error": "access_denied"},
        follow_redirects=False,
    )
    assert replay_cancel.status_code == 400
    assert replay_cancel.json()["error"]["code"] == "OAUTH_STATE_INVALID"

    result = first.post(
        "/api/v1/auth/google/start",
        json={"requested_scopes": [], "return_to": "/"},
    )
    assert result.status_code == 200
    state = parse_qs(urlsplit(result.json()["data"]["authorization_url"]).query)[
        "state"
    ][0]
    state_value = json.loads(cache.get("oauth:" + state))
    state_value["target"] = "/\t///example.com"
    cache.data["oauth:" + state] = json.dumps(state_value)
    invalid_target_login = first.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "code": "fixture"},
        follow_redirects=False,
    )
    assert invalid_target_login.status_code == 400
    assert invalid_target_login.json()["error"]["code"] == "OAUTH_STATE_INVALID"
    assert cache.get("oauth:" + state) is None
    assert calls == []
    assert "haejwo_session" not in first.cookies

    result = first.post(
        "/api/v1/auth/google/start",
        json={"requested_scopes": [], "return_to": "/"},
    )
    assert result.status_code == 200
    state = parse_qs(urlsplit(result.json()["data"]["authorization_url"]).query)[
        "state"
    ][0]
    state_value = json.loads(cache.get("oauth:" + state))
    state_value["target"] = "/\t///example.com"
    cache.data["oauth:" + state] = json.dumps(state_value)
    invalid_target_cancel = first.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "error": "access_denied"},
        follow_redirects=False,
    )
    assert invalid_target_cancel.status_code == 400
    assert invalid_target_cancel.json()["error"]["code"] == "OAUTH_STATE_INVALID"
    assert cache.get("oauth:" + state) is None
    assert calls == []
    assert "haejwo_session" not in first.cookies

    result = first.post("/api/v1/auth/google/start", json={"requested_scopes": []})
    assert result.status_code == 200
    state = parse_qs(urlsplit(result.json()["data"]["authorization_url"]).query)[
        "state"
    ][0]
    bad = other.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "code": "fixture"},
        follow_redirects=False,
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "OAUTH_STATE_INVALID"
    assert calls == [] and cache.get("oauth:" + state)
    valid = first.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "code": "fixture"},
        follow_redirects=False,
    )
    assert valid.status_code == 303
    assert valid.headers["location"] == "/"
    assert first.cookies.get("haejwo_session")
    assert calls == ["exchange"] and cache.get("oauth:" + state) is None
    replay = first.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "code": "fixture"},
        follow_redirects=False,
    )
    assert replay.status_code == 400
    assert replay.json()["error"]["code"] == "OAUTH_STATE_INVALID"

    result = first.post(
        "/api/v1/auth/google/start",
        json={
            "requested_scopes": ["drive_read"],
            "return_to": (
                "/mypage?section=sources&oauth=stale&next=reports%2Fweek#source-picker"
            ),
        },
    )
    assert result.status_code == 200
    state = parse_qs(urlsplit(result.json()["data"]["authorization_url"]).query)[
        "state"
    ][0]
    session = first.cookies.get("haejwo_session")
    cancelled_consent = first.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "error": "access_denied"},
        follow_redirects=False,
    )
    assert cancelled_consent.status_code == 303
    assert cancelled_consent.headers["location"] == (
        "/mypage?section=sources&next=reports%2Fweek&oauth=cancelled#source-picker"
    )
    assert cancelled_consent.headers["cache-control"] == "no-store"
    assert first.cookies.get("haejwo_session") == session
    assert cache.get("oauth:" + state) is None
    assert calls == ["exchange"]

    result = first.post(
        "/api/v1/auth/google/start",
        json={"requested_scopes": ["drive_read"], "return_to": "/mypage"},
    )
    assert result.status_code == 200
    state = parse_qs(urlsplit(result.json()["data"]["authorization_url"]).query)[
        "state"
    ][0]
    monkeypatch.setattr(oauth, "OAUTH_STATE_TTL_SECONDS", 0)
    expired_cancel = first.get(
        "/api/v1/auth/google/callback",
        params={"state": state, "error": "access_denied"},
        follow_redirects=False,
    )
    assert expired_cancel.status_code == 400
    assert expired_cancel.json()["error"]["code"] == "OAUTH_STATE_INVALID"
    assert cache.get("oauth:" + state) is None
    assert calls == ["exchange"]


def production_config(**overrides):
    values = {
        "app_env": "production",
        "use_test_adapters": False,
        "cookie_secure": True,
        "database_url": "postgresql+psycopg://user:password@db.example.test/app?sslmode=verify-full",
        "redis_url": "rediss://cache.example.test:6379/0?ssl_cert_reqs=required",
        "elasticsearch_url": "https://search.example.test:9200",
        "origin": "https://app.example.test",
        "session_secret": "a" * 32,
        "google_client_id": "fixture-client",
        "google_client_secret": "fixture-secret",
        "ai_daily_cost_limit_microusd": 1_000_000,
        "ai_monthly_cost_limit_microusd": 10_000_000,
    }
    values.update(overrides)
    return Config(_env_file=None, _secrets_dir=None, **values)


def test_production_configuration_requires_tls_and_blocks_test_login():
    production_config().validate_runtime()
    for invalid in (
        {"origin": "http://app.example.test"},
        {"database_url": "postgresql+psycopg://db.example.test/app"},
        {"redis_url": "redis://cache.example.test:6379/0"},
        {"redis_url": "rediss://cache.example.test:6379/0?ssl_cert_reqs=none"},
        {
            "redis_url": "rediss://cache.example.test:6379/0?ssl_cert_reqs=required&ssl_check_hostname=false"
        },
        {"elasticsearch_url": "http://search.example.test:9200"},
        {"test_login_key": "test"},
        {"session_secret": "local-test-only-secret-do-not-use-production"},
    ):
        with pytest.raises(RuntimeError):
            production_config(**invalid).validate_runtime()
    with pytest.raises(RuntimeError):
        production_config(
            app_env="staging", origin="http://app.example.test"
        ).validate_runtime()
    with pytest.raises(ValueError):
        production_config(app_env="prodution")
