"""PostgreSQL regression tests for OAuth refresh and revocation races."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.bootstrap import Runtime
from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.auth import oauth, revocation
from app.modules.auth.credentials import (
    credential_guard,
    finish_refresh,
    principal,
)
from app.modules.auth.revocation import ensure_reconnect_allowed, process_due
from app.modules.auth.service import _lock_user_email, disconnect_integration
from app.modules.document import mark_reauthorized
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.google_adapter import GoogleAdapter
from scripts.seed import seed
from tests.fixtures.pdf_fonts import nanum_font_paths
from tests.test_schedule_occurrences import _wait_for_database_lock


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
    regular, bold = nanum_font_paths()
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


def test_인증_자격증명_처리기는_실행_환경에서_조립된다(auth_runtime):
    runtime, _ = auth_runtime
    assert isinstance(runtime.adapters.google, GoogleAdapter)
    assert runtime.adapters.google.engine is runtime.engine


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
        u = UnitOfWork(connection)
        row = u.one("credential_revocations", deletion_id=deletion_id, live=False)
        assert row["status"] == "unconfirmed"
        assert row["encrypted_credentials"] == {}
        assert row["principal_digest"] is None
        assert u.one("credential_revocations", principal_digest=key, live=False) is None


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


def test_폐기_완료의_오래된_마커는_동시_재연결을_disconnected로_되돌리지_않는다(
    auth_runtime, monkeypatch
):
    runtime, integration = auth_runtime
    deletion_id = str(uuid4())
    marker_read = Event()
    finish_marker = Event()
    with runtime.engine.begin() as connection:
        disconnect_integration(
            UnitOfWork(connection),
            integration["id"],
            integration["user_id"],
            deletion_id,
        )

    original_mark = revocation._mark_disconnected_if_unchanged

    def delayed_mark(u, snapshot):
        marker_read.set()
        assert finish_marker.wait(5)
        original_mark(u, snapshot)

    monkeypatch.setattr(revocation, "_mark_disconnected_if_unchanged", delayed_mark)
    runtime.adapters.revoke_integration = lambda *_: "revoked"
    with ThreadPoolExecutor(max_workers=1) as workers:
        worker = workers.submit(process_due, runtime, deletion_id)
        assert marker_read.wait(5)
        latest = {"access_token": "reconnected-access", "refresh_token": "latest"}
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.change(
                "integrations",
                {"id": integration["id"]},
                status="active",
                encrypted_credentials={"wrapped": latest},
                granted_scopes=["openid", "drive.readonly"],
            )
        finish_marker.set()
        worker.result(timeout=5)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.one("integrations", id=integration["id"])
        terminal = u.one("credential_revocations", deletion_id=deletion_id, live=False)
        assert current["status"] == "active"
        assert current["encrypted_credentials"] == {"wrapped": latest}
        assert terminal["status"] == "revoked"
        assert terminal["principal_digest"] is None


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
    redis, state = start_oauth(runtime, integration["user_id"], monkeypatch)
    stored_state = json.loads(redis.get("oauth:" + state))
    assert datetime.fromisoformat(stored_state["started_at"]).utcoffset() is not None
    assert not {"access_token", "refresh_token"} & stored_state.keys()

    def exchange(_runtime, query, _binding):
        return (
            json.loads(redis.getdel("oauth:" + query["state"])),
            {
                "sub": integration["account_ref"],
                "email": "author@example.test",
                "name": "Author",
            },
            {"access_token": "new-access", "refresh_token": "new-refresh"},
        )

    monkeypatch.setattr(
        oauth,
        "exchange_callback",
        exchange,
    )

    with pytest.raises(AppError) as error:
        oauth.callback(
            runtime,
            {"state": state},
            None,
            lambda *_: None,
            "fixture-browser",
            mark_reauthorized=mark_reauthorized,
        )
    assert error.value.info["code"] == "OAUTH_SCOPE_REQUIRED"
    assert error.value.status == 403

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


def test_OAuth_토큰_교환_중_구_토큰_폐기_완료되어도_새_연동은_활성화하지_않는다(
    auth_runtime, monkeypatch
):
    runtime, integration = auth_runtime
    entered_exchange = Event()
    finish_exchange = Event()
    revoked = []

    redis, state = start_oauth(runtime, integration["user_id"], monkeypatch)

    def exchange(_runtime, query, _binding):
        state_payload = json.loads(redis.getdel("oauth:" + query["state"]))
        entered_exchange.set()
        assert finish_exchange.wait(5)
        return (
            state_payload,
            {
                "sub": integration["account_ref"],
                "email": "author@example.test",
                "name": "Author",
            },
            {"access_token": "new-access", "refresh_token": "new-refresh"},
        )

    class Provider:
        @staticmethod
        def protect_credentials(values):
            return {"credential": "new-authorization"}

    monkeypatch.setattr(oauth, "exchange_callback", exchange)
    runtime.adapters.google = Provider()
    runtime.adapters.revoke_integration = lambda provider, protected: (
        revoked.append((provider, protected)) or "revoked"
    )

    with ThreadPoolExecutor(max_workers=1) as workers:
        callback = workers.submit(
            oauth.callback,
            runtime,
            {"state": state},
            None,
            lambda *_: None,
            "fixture-browser",
            mark_reauthorized=mark_reauthorized,
        )
        assert entered_exchange.wait(5)
        with runtime.engine.begin() as connection:
            disconnect_integration(
                UnitOfWork(connection), integration["id"], integration["user_id"]
            )
        with runtime.engine.begin() as connection:
            assert (
                UnitOfWork(connection).one("integrations", id=integration["id"])[
                    "status"
                ]
                == "disconnected"
            )
        process_due(runtime)
        assert revoked == []
        finish_exchange.set()
        with pytest.raises(AppError) as error:
            callback.result(timeout=5)

    assert error.value.info["code"] == "OAUTH_SCOPE_REQUIRED"
    process_due(runtime)
    assert ("google", {"credential": "before"}) in revoked
    assert ("google", {"credential": "new-authorization"}) in revoked
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.one("integrations", id=integration["id"])
        pending = u.rows(
            "credential_revocations",
            principal_digest=principal("google", integration["account_ref"]),
            status="pending",
            live=False,
        )
        assert current["status"] == "disconnected"
        assert current["encrypted_credentials"] == {}
        assert pending == []


def test_실제_갱신_중_해제되면_회전_토큰을_폐기_어댑터에_전달한다(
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
            return {
                "access_token": "rotated-access",
                "refresh_token": "rotated-refresh",
                "expires_in": 3600,
            }

    def provider_post(*args, **kwargs):
        assert kwargs["data"]["refresh_token"] == "old-refresh"
        started.set()
        assert release.wait(5)
        return Response()

    monkeypatch.setattr(httpx2, "post", provider_post)
    revoked = []
    runtime.adapters.revoke_integration = lambda provider, protected: (
        revoked.append((provider, protected)) or "revoked"
    )

    with ThreadPoolExecutor(max_workers=1) as workers:
        refresh = workers.submit(adapter.access_token, integration)
        assert started.wait(5)
        with runtime.engine.begin() as connection:
            disconnect_integration(
                UnitOfWork(connection), integration["id"], integration["user_id"]
            )
        release.set()
        with pytest.raises(AppError) as error:
            refresh.result(timeout=5)

    assert error.value.info["code"] == "OAUTH_SCOPE_REQUIRED"
    rotated = {
        "wrapped": {
            "access_token": "rotated-access",
            "refresh_token": "rotated-refresh",
        }
    }
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.one("integrations", id=integration["id"])
        queued = u.one(
            "credential_revocations",
            principal_digest=principal("google", integration["account_ref"]),
            status="pending",
            live=False,
        )
        assert current["status"] == "disconnected"
        assert current["encrypted_credentials"] == {}
        assert queued["encrypted_credentials"] == rotated

    process_due(runtime)
    assert ("google", rotated) in revoked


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


def test_기존_토큰_폐기_완료_후_새로_시작한_oauth_재연결을_허용한다(
    auth_runtime, monkeypatch
):
    runtime, integration = auth_runtime

    class Provider:
        @staticmethod
        def protect_credentials(_values):
            return {"credential": "new"}

    runtime.adapters.google = Provider()
    runtime.adapters.revoke_integration = lambda *_: "revoked"
    with runtime.engine.begin() as connection:
        disconnect_integration(
            UnitOfWork(connection), integration["id"], integration["user_id"]
        )
    process_due(runtime)

    redis, state = start_oauth(runtime, integration["user_id"], monkeypatch)

    def exchange(_runtime, query, _binding):
        state_payload = json.loads(redis.getdel("oauth:" + query["state"]))
        return (
            state_payload,
            {
                "sub": integration["account_ref"],
                "email": "author@example.test",
                "name": "Author",
            },
            {"access_token": "new-access", "refresh_token": "new-refresh"},
        )

    monkeypatch.setattr(oauth, "exchange_callback", exchange)
    response = oauth.callback(
        runtime,
        {"state": state},
        None,
        lambda *_: None,
        "fixture-browser",
        mark_reauthorized=mark_reauthorized,
    )

    assert response.status_code == 303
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
        assert current["encrypted_credentials"] == {"credential": "new"}
        assert pending == []


def test_작은_connection_pool에서도_oauth_callback이_같은_연결로_잠금을_건다(
    auth_runtime, monkeypatch
):
    runtime, integration = auth_runtime
    runtime.engine.dispose()
    runtime.engine = sa.create_engine(
        runtime.config.database_url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.2,
    )
    redis, state = start_oauth(runtime, integration["user_id"], monkeypatch)

    class Provider:
        @staticmethod
        def protect_credentials(values):
            return {"credential": values["refresh_token"]}

    runtime.adapters.google = Provider()

    def exchange(_runtime, query, _binding):
        return (
            json.loads(redis.getdel("oauth:" + query["state"])),
            {
                "sub": integration["account_ref"],
                "email": "author@example.test",
                "name": "Author",
            },
            {"access_token": "small-pool-access", "refresh_token": "small-pool"},
        )

    monkeypatch.setattr(oauth, "exchange_callback", exchange)
    response = oauth.callback(
        runtime,
        {"state": state},
        None,
        lambda *_: None,
        "fixture-browser",
        mark_reauthorized=mark_reauthorized,
    )

    assert response.status_code == 303
    with runtime.engine.begin() as connection:
        current = UnitOfWork(connection).one("integrations", id=integration["id"])
        assert current["encrypted_credentials"] == {"credential": "small-pool"}


def test_폐기_대기_중_시작한_oauth는_교환_중_폐기가_끝나도_활성화하지_않는다(
    auth_runtime, monkeypatch
):
    runtime, integration = auth_runtime
    entered_exchange = Event()
    finish_exchange = Event()
    revoked = []

    class Provider:
        @staticmethod
        def protect_credentials(_values):
            return {"credential": "late-authorization"}

    runtime.adapters.google = Provider()
    runtime.adapters.revoke_integration = lambda provider, protected: (
        revoked.append((provider, protected)) or "revoked"
    )
    with runtime.engine.begin() as connection:
        disconnect_integration(
            UnitOfWork(connection), integration["id"], integration["user_id"]
        )

    redis, state = start_oauth(runtime, integration["user_id"], monkeypatch)

    def exchange(_runtime, query, _binding):
        state_payload = json.loads(redis.getdel("oauth:" + query["state"]))
        entered_exchange.set()
        assert finish_exchange.wait(5)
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
    with ThreadPoolExecutor(max_workers=1) as workers:
        callback = workers.submit(
            oauth.callback,
            runtime,
            {"state": state},
            None,
            lambda *_: None,
            "fixture-browser",
            mark_reauthorized=mark_reauthorized,
        )
        assert entered_exchange.wait(5)
        process_due(runtime)
        assert revoked == []
        finish_exchange.set()
        with pytest.raises(AppError) as error:
            callback.result(timeout=5)

    assert error.value.info["code"] == "OAUTH_SCOPE_REQUIRED"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.rows(
            "credential_revocations",
            principal_digest=principal("google", integration["account_ref"]),
            status="pending",
            live=False,
        )
    process_due(runtime)
    assert ("google", {"credential": "before"}) in revoked
    assert ("google", {"credential": "late-authorization"}) in revoked
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.one("integrations", id=integration["id"])
        pending = u.rows(
            "credential_revocations",
            principal_digest=principal("google", integration["account_ref"]),
            status="pending",
            live=False,
        )
        assert current["status"] == "disconnected"
        assert current["encrypted_credentials"] == {}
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


def test_이메일_잠금대기중_OAuth_state가_만료되면_가입하지않고_토큰을_폐기한다(
    auth_runtime, monkeypatch
):
    runtime, _ = auth_runtime
    email = f"{uuid4()}@example.test"
    google_sub = f"delayed-signup-{uuid4()}"
    monkeypatch.setattr(oauth, "OAUTH_STATE_TTL_SECONDS", 2)

    class Provider:
        @staticmethod
        def protect_credentials(values):
            return {"credential": values["refresh_token"]}

    runtime.adapters.google = Provider()
    with runtime.engine.connect() as connection:
        transaction = connection.begin()
        try:
            unit_of_work = UnitOfWork(connection)
            _lock_user_email(unit_of_work, email)
            blocker = connection.execute(
                sa.text("SELECT pg_backend_pid()")
            ).scalar_one()
            started_at = unit_of_work.clock().isoformat()
            monkeypatch.setattr(
                oauth,
                "exchange_callback",
                lambda *_: (
                    {"started_at": started_at, "target": "/"},
                    {"sub": google_sub, "email": email, "name": "신규 가입자"},
                    {
                        "access_token": "fixture-access",
                        "refresh_token": "expired-token",
                    },
                ),
            )
            with ThreadPoolExecutor(max_workers=1) as workers:
                callback = workers.submit(
                    oauth.callback,
                    runtime,
                    {},
                    None,
                    lambda *_: None,
                    "fixture-browser",
                    mark_reauthorized=lambda *_: None,
                )
                try:
                    _wait_for_database_lock(runtime.engine, blocker)
                    connection.execute(sa.text("SELECT pg_sleep(2.1)"))
                finally:
                    transaction.commit()
                with pytest.raises(AppError) as error:
                    callback.result(timeout=10)
        finally:
            if transaction.is_active:
                transaction.rollback()
    assert error.value.info["code"] == "OAUTH_STATE_INVALID"
    assert error.value.status == 400
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert unit_of_work.one("users", google_sub=google_sub) is None
        assert unit_of_work.one("integrations", account_ref=google_sub) is None
        pending = unit_of_work.rows(
            "credential_revocations",
            principal_digest=principal("google", google_sub),
            status="pending",
            live=False,
        )
        assert [row["encrypted_credentials"] for row in pending] == [
            {"credential": "expired-token"}
        ]


def test_만료된_OAuth_state의_늦은_교환_결과는_활성화하지_않고_폐기한다(
    auth_runtime, monkeypatch
):
    runtime, integration = auth_runtime
    redis, state = start_oauth(runtime, integration["user_id"], monkeypatch)

    class Provider:
        @staticmethod
        def protect_credentials(values):
            return {"credential": values["refresh_token"]}

    runtime.adapters.google = Provider()
    with runtime.engine.begin() as connection:
        disconnect_integration(
            UnitOfWork(connection), integration["id"], integration["user_id"]
        )

    def exchange(_runtime, query, _binding):
        state_payload = json.loads(redis.getdel("oauth:" + query["state"]))
        state_payload["started_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=601)
        ).isoformat()
        return (
            state_payload,
            {
                "sub": integration["account_ref"],
                "email": "author@example.test",
                "name": "Author",
            },
            {"access_token": "late-access", "refresh_token": "expired-grant"},
        )

    monkeypatch.setattr(oauth, "exchange_callback", exchange)
    with pytest.raises(AppError) as error:
        oauth.callback(
            runtime,
            {"state": state},
            None,
            lambda *_: None,
            "fixture-browser",
            mark_reauthorized=mark_reauthorized,
        )
    assert error.value.info["code"] == "OAUTH_STATE_INVALID"
    assert error.value.status == 400

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.one("integrations", id=integration["id"])
        pending = u.rows(
            "credential_revocations",
            principal_digest=principal("google", integration["account_ref"]),
            status="pending",
            live=False,
        )
        assert current["status"] == "disconnected"
        assert current["encrypted_credentials"] == {}
        assert {"credential": "expired-grant"} in [
            row["encrypted_credentials"] for row in pending
        ]


def test_이전_OAuth_결과는_최신_활성_자격증명을_덮거나_폐기하지_않는다(
    auth_runtime, monkeypatch
):
    runtime, integration = auth_runtime
    redis, state = start_oauth(runtime, integration["user_id"], monkeypatch)
    latest = {"access_token": "latest-access", "refresh_token": "latest-refresh"}
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "integrations",
            {"id": integration["id"]},
            encrypted_credentials={"wrapped": latest},
        )

    class Provider:
        @staticmethod
        def credentials(row):
            return row["encrypted_credentials"]["wrapped"]

        @staticmethod
        def protect_credentials(values):
            return {"wrapped": values}

    runtime.adapters.google = Provider()

    def exchange(_runtime, query, _binding):
        state_payload = json.loads(redis.getdel("oauth:" + query["state"]))
        return (
            state_payload,
            {
                "sub": integration["account_ref"],
                "email": "author@example.test",
                "name": "Author",
            },
            {"access_token": "stale-access", "refresh_token": "stale-refresh"},
        )

    monkeypatch.setattr(oauth, "exchange_callback", exchange)
    with pytest.raises(AppError) as error:
        oauth.callback(
            runtime,
            {"state": state},
            None,
            lambda *_: None,
            "fixture-browser",
            mark_reauthorized=mark_reauthorized,
        )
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
