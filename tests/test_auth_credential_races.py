"""PostgreSQL regression tests for OAuth refresh and revocation races."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic
from urllib.parse import parse_qs, urlsplit

import pytest
import sqlalchemy as sa

from app.bootstrap import Runtime
from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.auth import oauth
from app.modules.auth.credentials import (
    principal,
)
from app.modules.auth.revocation import process_due
from app.modules.auth.service import disconnect_integration
from app.modules.document import mark_reauthorized
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.google_adapter import GoogleAdapter
from scripts.seed import seed
from tests.fixtures.pdf_fonts import pdf_font_paths


class OAuthStateStore:
    def __init__(self):
        self.values = {}

    def set(self, key, value, **_kwargs):
        self.values[key] = value
        return True

    def get(self, key):
        return self.values.get(key)

    def getdel(self, key):
        return self.values.pop(key, None)


def start_oauth(runtime, actor, monkeypatch):
    redis = OAuthStateStore()
    monkeypatch.setattr(oauth, "redis_client", lambda _runtime: redis)
    with runtime.engine.begin() as connection:
        result = oauth.start(
            UnitOfWork(connection),
            actor,
            {"requested_scopes": []},
            {},
            {},
            runtime,
            browser_binding="fixture-browser",
        )
    state = parse_qs(urlsplit(result["authorization_url"]).query)["state"][0]
    return redis, state


@pytest.fixture
def auth_runtime(tmp_path, postgres_database_url):
    regular, bold = pdf_font_paths()
    config = Config(
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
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
    with runtime.engine.begin() as connection:
        user = UnitOfWork(connection).one("users", id=ids["author"])
        u = UnitOfWork(connection)
        integration = u.one("integrations", user_id=user["id"], provider="google")
        u.change(
            "integrations",
            {"id": integration["id"]},
            account_ref=user["google_sub"],
            granted_scopes=["openid", "drive.readonly"],
            encrypted_credentials={"credential": "before"},
            status="active",
            expires_at=u.timestamp + timedelta(minutes=1),
        )
        integration = u.one("integrations", id=integration["id"])
    yield runtime, integration
    runtime.engine.dispose()


def test_두_동시_갱신은_한_번만_제공자_갱신을_호출한다(auth_runtime, monkeypatch):
    import httpx2

    runtime, integration = auth_runtime
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "integrations",
            {"id": integration["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
            encrypted_credentials={"access_token": "old", "refresh_token": "refresh"},
        )
        integration = u.one("integrations", id=integration["id"])

    adapter = GoogleAdapter(runtime.config, runtime.engine)
    adapter.credentials = lambda row: row["encrypted_credentials"]
    adapter.protect_credentials = lambda values: dict(values)
    started = Event()
    release = Event()
    second_calling = Event()
    provider_calls = []

    class Response:
        status_code = 200
        headers = {}

        @staticmethod
        def json():
            return {"access_token": "fresh", "expires_in": 3600}

    def provider_post(*args, **kwargs):
        provider_calls.append("refresh")
        started.set()
        assert release.wait(5)
        return Response()

    monkeypatch.setattr(httpx2, "post", provider_post)

    def refresh():
        return adapter.access_token(integration)

    def second_refresh():
        second_calling.set()
        return adapter.access_token(integration)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(refresh)
        assert started.wait(5)
        second = workers.submit(second_refresh)
        assert second_calling.wait(5)

        # Observe PostgreSQL's actual waiting advisory lock before releasing the
        # first refresh, avoiding timing assumptions between Python threads.
        deadline = monotonic() + 5
        waiting = False
        while monotonic() < deadline:
            with runtime.engine.connect() as connection:
                waiting = bool(
                    connection.execute(
                        sa.text(
                            "SELECT EXISTS (SELECT 1 FROM pg_locks "
                            "WHERE locktype = 'advisory' AND NOT granted "
                            "AND database = (SELECT oid FROM pg_database "
                            "WHERE datname = current_database()))"
                        )
                    ).scalar_one()
                )
            if waiting:
                break
            Event().wait(0.01)
        assert waiting, "두 번째 갱신 연결이 PostgreSQL advisory lock 대기 상태가 아님"
        release.set()
        assert first.result(timeout=5) == "fresh"
        assert second.result(timeout=5) == "fresh"

    assert provider_calls == ["refresh"]


def test_이전_갱신_결과는_이미_교체된_최신_자격증명을_덮거나_폐기하지_않는다(
    auth_runtime, monkeypatch
):
    import httpx2

    runtime, integration = auth_runtime
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "integrations",
            {"id": integration["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
            encrypted_credentials={
                "access_token": "old-access",
                "refresh_token": "old-refresh",
            },
        )
        integration = u.one("integrations", id=integration["id"])

    adapter = GoogleAdapter(runtime.config, runtime.engine)
    adapter.credentials = lambda row: row["encrypted_credentials"]
    adapter.protect_credentials = lambda values: {"wrapped": values}
    started = Event()
    release = Event()

    class Response:
        status_code = 200
        headers = {}

        @staticmethod
        def json():
            return {"access_token": "stale-access", "expires_in": 3600}

    def provider_post(*_args, **_kwargs):
        started.set()
        assert release.wait(5)
        return Response()

    monkeypatch.setattr(httpx2, "post", provider_post)

    with ThreadPoolExecutor(max_workers=1) as workers:
        refresh = workers.submit(adapter.access_token, integration)
        assert started.wait(5)
        latest = {
            "access_token": "latest-access",
            "refresh_token": "latest-refresh",
        }
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.change(
                "integrations",
                {"id": integration["id"]},
                encrypted_credentials={"wrapped": latest},
                expires_at=u.timestamp + timedelta(hours=1),
            )
        release.set()
        with pytest.raises(AppError) as error:
            refresh.result(timeout=5)

    assert error.value.info["code"] == "OAUTH_SCOPE_REQUIRED"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.one("integrations", id=integration["id"])
        pending = u.rows(
            "credential_revocations",
            principal_digest=principal("google", integration["account_ref"]),
            status="pending",
            live=False,
        )
        assert current["status"] == "active"
        assert current["encrypted_credentials"] == {"wrapped": latest}
        assert pending == []


def test_제공자_폐기_중에는_oauth_교환이_시작되지_않는다(auth_runtime, monkeypatch):
    runtime, integration = auth_runtime
    revoke_entered = Event()
    release_revoke = Event()
    exchange_entered = Event()
    redis, state = start_oauth(runtime, integration["user_id"], monkeypatch)

    class Provider:
        @staticmethod
        def protect_credentials(_values):
            return {"credential": "late-authorization"}

    runtime.adapters.google = Provider()

    def revoke(_provider, _protected):
        revoke_entered.set()
        assert release_revoke.wait(5)
        return "revoked"

    runtime.adapters.revoke_integration = revoke
    with runtime.engine.begin() as connection:
        disconnect_integration(
            UnitOfWork(connection), integration["id"], integration["user_id"]
        )

    def exchange(_runtime, query, _binding):
        exchange_entered.set()
        state_payload = json.loads(redis.getdel("oauth:" + query["state"]))
        return (
            state_payload,
            {
                "sub": integration["account_ref"],
                "email": "author@example.test",
                "name": "Author",
            },
            {"access_token": "late-access", "refresh_token": "late-refresh"},
        )

    monkeypatch.setattr(oauth, "exchange_callback", exchange)
    with ThreadPoolExecutor(max_workers=2) as workers:
        revoker = workers.submit(process_due, runtime)
        assert revoke_entered.wait(5)
        callback = workers.submit(
            oauth.callback,
            runtime,
            {"state": state},
            None,
            lambda *_: None,
            "fixture-browser",
            mark_reauthorized=mark_reauthorized,
        )
        assert not exchange_entered.wait(0.1)
        release_revoke.set()
        revoker.result(timeout=5)
        with pytest.raises(AppError) as error:
            callback.result(timeout=5)

    assert error.value.info["code"] == "OAUTH_SCOPE_REQUIRED"
    assert exchange_entered.is_set()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.one("integrations", id=integration["id"])
        pending = u.one(
            "credential_revocations",
            principal_digest=principal("google", integration["account_ref"]),
            status="pending",
            live=False,
        )
        assert current["status"] == "disconnected"
        assert pending["encrypted_credentials"] == {"credential": "late-authorization"}
