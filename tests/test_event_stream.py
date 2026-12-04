"""실제 세션과 PostgreSQL을 사용해 상태 알림 연결을 검증한다."""

import asyncio
import json
import os
import socket
import sys
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx2
import pytest
import sqlalchemy as sa
import uvicorn
from fastapi.testclient import TestClient
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.requests import ClientDisconnect, Request

from app.api import events
from app.core.config import Config
from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth import issue_session, revoke_session
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.google_adapter import GoogleAdapter
from app.platform.observability import Telemetry
from app.platform.sse_admission import SseAdmission


@pytest.fixture
def redis_url() -> str:
    value = os.environ.get("HAEJWO_TEST_REDIS_URL")
    if not value:
        pytest.fail("HAEJWO_TEST_REDIS_URL에 격리된 Redis를 지정하세요.", pytrace=False)
    url = sa.engine.make_url(value)
    if url.host != "127.0.0.1" or url.database != "15":
        pytest.fail("127.0.0.1의 격리 Redis DB 15만 사용할 수 있습니다.", pytrace=False)
    return value


def event_runtime(engine, redis_url: str):
    config = Config(_env_file=None, redis_url=redis_url)
    return SimpleNamespace(
        engine=engine,
        config=config,
        telemetry=Telemetry(config),
    )


@pytest.mark.asyncio
async def test_상태_알림은_변경을_전달하고_세션이_회수되면_종료한다(
    postgres_database_url, redis_url
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    user_id = str(uuid4())
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            u.add(
                "users",
                id=user_id,
                google_sub=f"events-{user_id}",
                email=f"{user_id}@example.test",
                display_name="알림 사용자",
                status="active",
                state_version=1,
            )
            session = issue_session(u, user_id)

        app = create_app(Config(_env_file=None))
        app.state.runtime = event_runtime(engine, redis_url)
        endpoint = next(
            route.endpoint for route in app.routes if route.path == "/api/v1/events"
        )
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/v1/events",
                "headers": [(b"cookie", f"haejwo_session={session}".encode())],
                "app": app,
            }
        )
        request.is_disconnected = AsyncMock(return_value=False)
        response = await endpoint(request)
        assert response.media_type == "text/event-stream"
        assert response.headers["cache-control"] == "no-store"
        first = await anext(response.body_iterator)
        assert "event: state_changed" in first
        assert json.loads(first.split("data: ", 1)[1])["state_version"] == 1
        assert await anext(response.body_iterator) == ": heartbeat\n\n"

        with engine.begin() as connection:
            UnitOfWork(connection).change("users", {"id": user_id}, state_version=2)
        changed = await anext(response.body_iterator)
        assert json.loads(changed.split("data: ", 1)[1])["state_version"] == 2

        with engine.begin() as connection:
            revoke_session(UnitOfWork(connection), session)
        with pytest.raises(StopAsyncIteration):
            await anext(response.body_iterator)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_상태_알림은_인증되지_않은_연결을_거부한다(
    postgres_database_url, redis_url
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    try:
        app = create_app(Config(_env_file=None))
        app.state.runtime = event_runtime(engine, redis_url)
        endpoint = next(
            route.endpoint for route in app.routes if route.path == "/api/v1/events"
        )
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/v1/events",
                "headers": [],
                "app": app,
            }
        )
        with pytest.raises(AppError) as failure:
            await endpoint(request)
        assert failure.value.info["code"] == "AUTH_REQUIRED"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_여러_API_인스턴스가_사용자별_연결과_요청_한도를_공유한다(
    postgres_database_url, redis_url
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    user_id = str(uuid4())
    config = Config(_env_file=None, redis_url=redis_url)
    app, peer = create_app(config), create_app(config)
    for instance in (app, peer):
        instance.state.runtime = event_runtime(engine, redis_url)

    def endpoint(instance):
        return next(
            route.endpoint
            for route in instance.routes
            if route.path == "/api/v1/events"
        )

    responses = []
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            u.add(
                "users",
                id=user_id,
                google_sub=f"admission-{user_id}",
                email=f"{user_id}@example.test",
                display_name="입장 제한 사용자",
                status="active",
                state_version=1,
            )
            session = issue_session(u, user_id)

        def request(instance):
            value = Request(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/api/v1/events",
                    "headers": [(b"cookie", f"haejwo_session={session}".encode())],
                    "app": instance,
                }
            )
            value.is_disconnected = AsyncMock(return_value=False)
            return value

        for instance in (app, peer, app):
            response = await endpoint(instance)(request(instance))
            responses.append(response)
            assert "event: state_changed" in await anext(response.body_iterator)

        denied_request = request(peer)
        with pytest.raises(AppError) as connection_limit:
            await endpoint(peer)(denied_request)
        assert connection_limit.value.info["code"] == "SSE_CONNECTION_LIMIT"
        assert connection_limit.value.status == 429
        assert 1 <= connection_limit.value.retry_after_seconds <= 60

        await responses[0].body_iterator.aclose()
        admitted_after_release = await endpoint(peer)(request(peer))
        responses.append(admitted_after_release)
        assert "event: state_changed" in await anext(
            admitted_after_release.body_iterator
        )

        with pytest.raises(AppError) as request_limit:
            await endpoint(app)(request(app))
        assert request_limit.value.info["code"] == "REQUEST_RATE_LIMIT"
        assert request_limit.value.status == 429
        assert request_limit.value.retry_after_seconds >= 1

        handler = peer.exception_handlers[AppError]
        http_response = await handler(denied_request, connection_limit.value)
        assert http_response.status_code == 429
        assert http_response.headers["retry-after"] == str(
            connection_limit.value.retry_after_seconds
        )
        assert json.loads(http_response.body)["error"]["code"] == "SSE_CONNECTION_LIMIT"
    finally:
        for response in responses:
            await response.body_iterator.aclose()
        engine.dispose()


@pytest.mark.asyncio
async def test_만료된_lease는_갱신되지_않고_새_연결이_입장한다(redis_url):
    user_id = str(uuid4())
    lease_id = uuid4().hex
    next_lease_id = uuid4().hex
    admission = SseAdmission.from_url(redis_url)
    redis = Redis.from_url(redis_url, decode_responses=True)
    token_key = f"sse:admission:{{{user_id}}}:tokens"
    lease_key = f"sse:admission:{{{user_id}}}:leases"
    try:
        assert (await admission.admit(user_id, lease_id)).admitted
        redis_time = await redis.time()
        now_ms = redis_time[0] * 1000 + redis_time[1] // 1000
        await redis.zadd(lease_key, {lease_id: now_ms - 1})

        assert not await admission.renew(user_id, lease_id, 30_000)
        assert (await admission.admit(user_id, next_lease_id)).admitted
    finally:
        await redis.delete(token_key, lease_key)
        await redis.aclose()
        await admission.close()


@pytest.mark.asyncio
async def test_http_sse_429는_두_오류코드에_정수_retry_after를_반환한다(
    postgres_database_url, redis_url
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    user_id = str(uuid4())
    lease_ids = [uuid4().hex for _ in range(3)]
    admission = SseAdmission.from_url(redis_url)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            u.add(
                "users",
                id=user_id,
                google_sub=f"http-admission-{user_id}",
                email=f"{user_id}@example.test",
                display_name="입장 제한 사용자",
                status="active",
                state_version=1,
            )
            session = issue_session(u, user_id)

        for lease_id in lease_ids:
            decision = await admission.admit(user_id, lease_id)
            assert decision.admitted

        app = create_app(Config(_env_file=None, redis_url=redis_url))
        app.state.runtime = event_runtime(engine, redis_url)
        with TestClient(app) as client:
            client.cookies.set("haejwo_session", session)
            connection_limited = client.get("/api/v1/events")
            token_limited = client.get("/api/v1/events")
            rate_limited = client.get("/api/v1/events")

        assert connection_limited.status_code == 429
        assert connection_limited.json()["error"]["code"] == "SSE_CONNECTION_LIMIT"
        assert 1 <= int(connection_limited.headers["retry-after"]) <= 60
        assert token_limited.status_code == 429
        assert token_limited.json()["error"]["code"] == "SSE_CONNECTION_LIMIT"
        assert rate_limited.status_code == 429
        assert rate_limited.json()["error"]["code"] == "REQUEST_RATE_LIMIT"
        for response in (connection_limited, token_limited, rate_limited):
            assert response.headers["retry-after"].isdigit()
            assert (
                response.json()["error"]["request_id"]
                == response.headers["X-Request-ID"]
            )
            assert response.headers["Cache-Control"] == "no-store"
            validate(SCHEMAS["ErrorResponse"], response.json())
    finally:
        for lease_id in lease_ids:
            await admission.release(user_id, lease_id)
        await admission.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_google_api_429는_정수_retry_after를_요구하지_않는다(
    postgres_database_url, monkeypatch
):
    engine = sa.create_engine(postgres_database_url)
    try:
        metadata.create_all(engine)
        app = create_app(Config(_env_file=None))
        app.state.runtime = event_runtime(engine, "redis://127.0.0.1:6379/15")
        provider_calls = []

        def synthetic_rate_limit(method, url, **kwargs):
            provider_calls.append((method, url))
            return SimpleNamespace(status_code=429, headers={"Retry-After": "0.5"})

        monkeypatch.setattr(httpx2, "request", synthetic_rate_limit)
        adapter = GoogleAdapter(app.state.runtime.config, engine)
        adapter.access_token = lambda _integration: "synthetic-access-token"
        drive_url = "https://www.googleapis.com/drive/v3/files"

        with pytest.raises(AppError) as raised:
            adapter._request(
                {"account_ref": "synthetic-account"},
                "GET",
                drive_url,
                params={"pageSize": 1},
            )
        assert raised.value.retry_after_seconds == 0.5
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/v1/settings",
                "headers": [],
                "app": app,
            }
        )
        response = await app.exception_handlers[AppError](request, raised.value)
        assert response.status_code == 429
        assert json.loads(response.body)["error"]["code"] == "PROVIDER_RATE_LIMIT"
        assert "retry-after" not in response.headers
        assert provider_calls == [("GET", drive_url)]
    finally:
        engine.dispose()


def test_http_redis_연결실패는_sse_unavailable_503_json으로_응답한다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    user_id = str(uuid4())
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            u.add(
                "users",
                id=user_id,
                google_sub=f"redis-failure-{user_id}",
                email=f"{user_id}@example.test",
                display_name="입장 제한 사용자",
                status="active",
                state_version=1,
            )
            session = issue_session(u, user_id)

        redis_url = "redis://127.0.0.1:1/15"
        app = create_app(Config(_env_file=None, redis_url=redis_url))
        app.state.runtime = event_runtime(engine, redis_url)
        with TestClient(app) as client:
            client.cookies.set("haejwo_session", session)
            response = client.get("/api/v1/events")

        assert response.status_code == 503
        assert response.json()["error"]["code"] == "SSE_ADMISSION_UNAVAILABLE"
        assert response.headers["content-type"].startswith("application/json")
        assert "text/event-stream" not in response.headers["content-type"]
        assert (
            response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
        )
        assert response.headers["Cache-Control"] == "no-store"
        validate(SCHEMAS["ErrorResponse"], response.json())
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_프로세스가_강제종료돼도_연결_실행권은_TTL로_회수된다(redis_url):
    user_id = str(uuid4())
    script = """
import asyncio
import os
import sys
from app.platform import sse_admission

async def hold_lease():
    sse_admission.LEASE_TTL_MILLISECONDS = 1500
    admission = sse_admission.SseAdmission.from_url(os.environ["HAEJWO_TEST_REDIS_URL"])
    assert (await admission.admit(sys.argv[1], "old-process")).admitted
    print("admitted", flush=True)
    await asyncio.Event().wait()

asyncio.run(hold_lease())
"""
    redis = Redis.from_url(redis_url, decode_responses=True)
    admission = SseAdmission.from_url(redis_url)
    token_key = f"sse:admission:{{{user_id}}}:tokens"
    lease_key = f"sse:admission:{{{user_id}}}:leases"
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, user_id, stdout=asyncio.subprocess.PIPE
    )
    try:
        assert (
            await asyncio.wait_for(child.stdout.readline(), timeout=5) == b"admitted\n"
        )
        child.kill()
        await asyncio.wait_for(child.wait(), timeout=5)
        assert child.returncode != 0
        assert await redis.zscore(lease_key, "old-process") is not None

        async with asyncio.timeout(4):
            while await redis.exists(lease_key):
                await asyncio.sleep(0.02)

        assert not await admission.renew(user_id, "old-process", 30_000)
        assert (await admission.admit(user_id, "replacement")).admitted
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
        await redis.delete(token_key, lease_key)
        await admission.close()
        await redis.aclose()


@pytest.mark.asyncio
async def test_최대_수명에서_대기_중이던_연결은_정상_종료_프레임을_보낸다(
    monkeypatch,
):
    sent = []
    release = AsyncMock()
    renew = AsyncMock(return_value=True)

    async def body():
        yield "event"
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.disconnect"}

    monkeypatch.setattr(events, "LEASE_RENEW_INTERVAL_SECONDS", 10)
    response = events._SseStreamingResponse(
        body(),
        admitted_at=events.monotonic(),
        max_duration_seconds=0.02,
        renew_lease=renew,
        release_lease=release,
        media_type="text/event-stream",
    )
    await asyncio.wait_for(
        response(
            {"type": "http", "asgi": {"spec_version": "2.4"}},
            receive,
            send,
        ),
        timeout=0.5,
    )
    assert [message.get("more_body") for message in sent] == [None, True, False]
    release.assert_awaited_once()


@pytest.mark.asyncio
async def test_최대_연결_수명은_송신이_막혀도_응답을_닫고_lease를_해제한다(
    monkeypatch,
):
    closed = asyncio.Event()
    released = asyncio.Event()

    async def body():
        try:
            yield "event"
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def renew(remaining_ms):
        return True

    async def release():
        released.set()

    async def send(message):
        if message["type"] == "http.response.body":
            await asyncio.sleep(5)

    async def receive():
        return {"type": "http.disconnect"}

    monkeypatch.setattr(events, "LEASE_RENEW_INTERVAL_SECONDS", 10)
    monkeypatch.setattr(events, "SEND_TIMEOUT_SECONDS", 1)
    response = events._SseStreamingResponse(
        body(),
        admitted_at=events.monotonic(),
        max_duration_seconds=0.02,
        renew_lease=renew,
        release_lease=release,
        media_type="text/event-stream",
    )
    await asyncio.wait_for(
        response(
            {"type": "http", "asgi": {"spec_version": "2.4"}},
            receive,
            send,
        ),
        timeout=0.5,
    )

    assert closed.is_set()
    assert released.is_set()


@pytest.mark.asyncio
async def test_lease_갱신_실패는_장시간_송신을_기다리지_않고_응답을_닫는다(
    monkeypatch,
):
    closed = asyncio.Event()
    released = asyncio.Event()
    renew_called = asyncio.Event()

    async def body():
        try:
            yield "event"
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def renew(remaining_ms):
        renew_called.set()
        raise RedisError("synthetic renewal failure")

    async def release():
        released.set()

    async def send(message):
        if message["type"] == "http.response.body":
            await asyncio.sleep(5)

    async def receive():
        return {"type": "http.disconnect"}

    monkeypatch.setattr(events, "LEASE_RENEW_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(events, "SEND_TIMEOUT_SECONDS", 1)
    response = events._SseStreamingResponse(
        body(),
        admitted_at=events.monotonic(),
        max_duration_seconds=10,
        renew_lease=renew,
        release_lease=release,
        media_type="text/event-stream",
    )
    await asyncio.wait_for(
        response(
            {"type": "http", "asgi": {"spec_version": "2.4"}},
            receive,
            send,
        ),
        timeout=0.5,
    )

    assert renew_called.is_set()
    assert closed.is_set()
    assert released.is_set()


@pytest.mark.asyncio
async def test_asgi_송신_시간_초과는_응답과_lease를_정리한다(monkeypatch):
    closed = asyncio.Event()
    released = asyncio.Event()

    async def body():
        try:
            yield "event"
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def renew(remaining_ms):
        return True

    async def release():
        released.set()

    async def send(message):
        if message["type"] == "http.response.body":
            await asyncio.sleep(5)

    async def receive():
        return {"type": "http.disconnect"}

    monkeypatch.setattr(events, "LEASE_RENEW_INTERVAL_SECONDS", 10)
    monkeypatch.setattr(events, "SEND_TIMEOUT_SECONDS", 0.02)
    response = events._SseStreamingResponse(
        body(),
        admitted_at=events.monotonic(),
        max_duration_seconds=10,
        renew_lease=renew,
        release_lease=release,
        media_type="text/event-stream",
    )
    await asyncio.wait_for(
        response(
            {"type": "http", "asgi": {"spec_version": "2.4"}},
            receive,
            send,
        ),
        timeout=0.5,
    )

    assert closed.is_set()
    assert released.is_set()


@pytest.mark.asyncio
async def test_응답_본문_시작_전_연결이_끊겨도_lease를_해제한다():
    released = asyncio.Event()

    async def body():
        yield "event"

    async def renew(remaining_ms):
        return True

    async def release():
        released.set()

    async def send(message):
        raise OSError("synthetic client disconnect")

    async def receive():
        return {"type": "http.disconnect"}

    response = events._SseStreamingResponse(
        body(),
        admitted_at=events.monotonic(),
        max_duration_seconds=10,
        renew_lease=renew,
        release_lease=release,
        media_type="text/event-stream",
    )
    with pytest.raises(ClientDisconnect):
        await response(
            {"type": "http", "asgi": {"spec_version": "2.4"}},
            receive,
            send,
        )

    assert released.is_set()


@pytest.mark.asyncio
async def test_상태_조회_주기와_연결_유지_신호_주기를_각각_지킨다(
    postgres_database_url, redis_url, monkeypatch
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    user_id = str(uuid4())
    current_time = 0.0
    poll_times = []
    run_in_threadpool = events.run_in_threadpool

    async def advance(seconds):
        nonlocal current_time
        current_time += seconds

    async def record_poll(function, *args):
        poll_times.append(current_time)
        return await run_in_threadpool(function, *args)

    monkeypatch.setattr(events, "monotonic", lambda: current_time, raising=False)
    monkeypatch.setattr(events, "asyncio", SimpleNamespace(sleep=advance))
    monkeypatch.setattr(events, "run_in_threadpool", record_poll)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            u.add(
                "users",
                id=user_id,
                google_sub=f"heartbeat-{user_id}",
                email=f"{user_id}@example.test",
                display_name="알림 사용자",
                status="active",
                state_version=1,
            )
            session = issue_session(u, user_id)
        app = create_app(Config(_env_file=None))
        app.state.runtime = event_runtime(engine, redis_url)
        endpoint = next(
            route.endpoint for route in app.routes if route.path == "/api/v1/events"
        )
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/v1/events",
                "headers": [(b"cookie", f"haejwo_session={session}".encode())],
                "app": app,
            }
        )
        request.is_disconnected = AsyncMock(return_value=False)
        response = await endpoint(request)
        assert "event: state_changed" in await anext(response.body_iterator)
        assert await anext(response.body_iterator) == ": heartbeat\n\n"
        assert current_time == 0
        assert await anext(response.body_iterator) == ": heartbeat\n\n"
        assert current_time == 15
        assert poll_times == [0, 0, 2, 4, 6, 8, 10, 12, 14]
        assert await anext(response.body_iterator) == ": heartbeat\n\n"
        assert current_time == 30
        await response.body_iterator.aclose()
    finally:
        engine.dispose()


@pytest.mark.parametrize("end_condition", ["session_revoked", "max_duration"])
@pytest.mark.asyncio
async def test_실제_HTTP_연결은_유지_신호를_보내고_종료_조건에_닫힌다(
    postgres_database_url, redis_url, end_condition, monkeypatch
):
    if end_condition == "max_duration":
        monkeypatch.setattr(events, "MAX_STREAM_SECONDS", 1)
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    user_id = str(uuid4())
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "users",
            id=user_id,
            google_sub=f"http-events-{user_id}",
            email=f"{user_id}@example.test",
            display_name="알림 사용자",
            status="active",
            state_version=1,
        )
        session = issue_session(u, user_id)

    config = Config(_env_file=None)
    app = create_app(config)
    app.state.runtime = SimpleNamespace(
        engine=engine,
        telemetry=Telemetry(config),
        config=Config(_env_file=None, redis_url=redis_url),
    )
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical"))
    task = asyncio.create_task(server.serve(sockets=[listener]))

    async def wait_started():
        while not server.started:
            if task.done():
                await task
                raise RuntimeError("HTTP 서버가 시작되지 않았습니다.")
            await asyncio.sleep(0.01)

    async def next_heartbeat(lines):
        async for line in lines:
            if line == ": heartbeat":
                return monotonic()
        raise EOFError("연결 유지 신호 전에 스트림이 종료됐습니다.")

    async def next_nonempty_line(lines):
        async for line in lines:
            if line:
                return line
        raise StopAsyncIteration

    try:
        await asyncio.wait_for(wait_started(), timeout=10)
        async with httpx2.AsyncClient(timeout=25) as client:
            async with client.stream(
                "GET",
                f"http://127.0.0.1:{port}/api/v1/events",
                cookies={"haejwo_session": session},
            ) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                lines = response.aiter_lines()
                first = await asyncio.wait_for(next_heartbeat(lines), timeout=5)
                if end_condition == "session_revoked":
                    second = await asyncio.wait_for(next_heartbeat(lines), timeout=20)
                    assert 14 <= second - first < 19
                    with engine.begin() as connection:
                        revoke_session(UnitOfWork(connection), session)
                with pytest.raises(StopAsyncIteration):
                    await asyncio.wait_for(next_nonempty_line(lines), timeout=5)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)
        listener.close()
        engine.dispose()
