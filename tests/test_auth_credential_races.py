"""PostgreSQL regression tests for OAuth refresh and revocation races."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.bootstrap import Runtime
from app.core.adapters import GoogleAdapter
from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.auth import oauth
from app.modules.auth.credentials import (
    credential_guard,
    finish_refresh,
    principal,
)
from app.modules.auth.revocation import ensure_reconnect_allowed, process_due
from app.modules.auth.service import disconnect_integration
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from scripts.seed import seed


@pytest.fixture
def auth_runtime(tmp_path, postgres_database_url):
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


def test_해제_중_도착한_회전_토큰은_폐기_대기열로_인계한다(auth_runtime):
    runtime, integration = auth_runtime
    key = principal("google", integration["account_ref"])

    with credential_guard(runtime.engine, key) as connection:
        with connection.begin():
            snapshot = UnitOfWork(connection).one("integrations", id=integration["id"])

        # Disconnect closes local access immediately even while refresh owns IO.
        with runtime.engine.begin() as disconnect_connection:
            disconnect_integration(
                UnitOfWork(disconnect_connection),
                integration["id"],
                integration["user_id"],
            )

        with connection.begin():
            retained = finish_refresh(
                UnitOfWork(connection),
                integration,
                snapshot,
                protected={"credential": "rotated"},
                expires_at=UnitOfWork(connection).timestamp + timedelta(hours=1),
                scopes=integration["granted_scopes"],
                reauth=False,
            )
            assert retained is False

        with runtime.engine.begin() as check_connection:
            u = UnitOfWork(check_connection)
            current = u.one("integrations", id=integration["id"])
            queued = u.one(
                "credential_revocations",
                principal_digest=key,
                status="pending",
                live=False,
            )
            assert current["status"] == "disconnected"
            assert current["encrypted_credentials"] == {}
            assert queued["encrypted_credentials"] == {"credential": "rotated"}
            with pytest.raises(AppError) as error:
                ensure_reconnect_allowed(u, "google", integration["account_ref"])
            assert error.value.info["code"] == "INVALID_STATE"


def test_폐기_실패는_재시도_한도_후_미확인으로_남긴다(auth_runtime):
    runtime, integration = auth_runtime
    key = principal("google", integration["account_ref"])
    deletion_id = str(uuid4())
    with runtime.engine.begin() as connection:
        disconnect_integration(
            UnitOfWork(connection),
            integration["id"],
            integration["user_id"],
            deletion_id,
        )

    attempts = []

    def fail_revoke(provider, protected):
        attempts.append((provider, protected))
        raise AppError("INTEGRATION_UNAVAILABLE", 503, retryable=True)

    runtime.adapters.revoke_integration = fail_revoke
    for _ in range(3):
        with runtime.engine.begin() as connection:
            row = UnitOfWork(connection).one(
                "credential_revocations", principal_digest=key, status="pending"
            )
            UnitOfWork(connection).change(
                "credential_revocations",
                {"id": row["id"]},
                next_attempt_at=UnitOfWork(connection).timestamp,
            )
        process_due(runtime)

    assert len(attempts) == 3
    with runtime.engine.begin() as connection:
        row = UnitOfWork(connection).one(
            "credential_revocations", deletion_id=deletion_id, live=False
        )
        assert row["status"] == "unconfirmed"
        assert row["encrypted_credentials"] == {}


def test_폐기_작업은_갱신_중인_자격증명을_시도하지_않는다(auth_runtime):
    runtime, integration = auth_runtime
    key = principal("google", integration["account_ref"])
    with runtime.engine.begin() as connection:
        disconnect_integration(
            UnitOfWork(connection), integration["id"], integration["user_id"]
        )
    calls = []
    runtime.adapters.revoke_integration = lambda *_: calls.append("revoke")

    with credential_guard(runtime.engine, key):
        process_due(runtime)

    assert calls == []
    with runtime.engine.begin() as connection:
        row = UnitOfWork(connection).one(
            "credential_revocations", principal_digest=key, status="pending"
        )
        assert row["attempt_count"] == 0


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


def test_폐기_대기_중_OAuth_재연결은_새_토큰을_활성화하지_않는다(
    auth_runtime, monkeypatch
):
    runtime, integration = auth_runtime
    deletion_id = str(uuid4())
    key = principal("google", integration["account_ref"])
    with runtime.engine.begin() as connection:
        disconnect_integration(
            UnitOfWork(connection),
            integration["id"],
            integration["user_id"],
            deletion_id,
        )

    class Provider:
        @staticmethod
        def protect_credentials(values):
            return {"credential": "new-authorization"}

    runtime.adapters.google = Provider()
    monkeypatch.setattr(
        oauth,
        "exchange_callback",
        lambda *_: (
            {"target": "/"},
            {
                "sub": integration["account_ref"],
                "email": "author@example.test",
                "name": "Author",
            },
            {"access_token": "new-access", "refresh_token": "new-refresh"},
        ),
    )

    with pytest.raises(AppError) as error:
        oauth.callback(
            runtime,
            {"state": "fixture"},
            None,
            lambda *_: None,
            "fixture-browser",
        )
    assert error.value.info["code"] == "OAUTH_SCOPE_REQUIRED"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.one("integrations", id=integration["id"])
        pending = u.rows(
            "credential_revocations",
            principal_digest=key,
            status="pending",
            live=False,
        )
        assert current["status"] == "disconnected"
        assert current["encrypted_credentials"] == {}
        assert len(pending) == 2
        credentials = [row["encrypted_credentials"] for row in pending]
        assert {"credential": "before"} in credentials
        assert {"credential": "new-authorization"} in credentials
