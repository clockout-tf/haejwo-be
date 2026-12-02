"""실제 세션과 PostgreSQL을 사용해 상태 알림 연결을 검증한다."""

import asyncio
import json
import socket
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx2
import pytest
import sqlalchemy as sa
import uvicorn
from starlette.requests import Request

from app.api import events
from app.core.config import Config
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth import issue_session, revoke_session
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.observability import Telemetry


@pytest.mark.asyncio
async def test_상태_알림은_변경을_전달하고_세션이_회수되면_종료한다(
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
                google_sub=f"events-{user_id}",
                email=f"{user_id}@example.test",
                display_name="알림 사용자",
                status="active",
                state_version=1,
            )
            session = issue_session(u, user_id)

        app = create_app(Config(_env_file=None))
        app.state.runtime = SimpleNamespace(engine=engine)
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
async def test_상태_알림은_인증되지_않은_연결을_거부한다(postgres_database_url):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    try:
        app = create_app(Config(_env_file=None))
        app.state.runtime = SimpleNamespace(engine=engine)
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
async def test_상태_조회_주기와_연결_유지_신호_주기를_각각_지킨다(
    postgres_database_url, monkeypatch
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
        app.state.runtime = SimpleNamespace(engine=engine)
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
        assert poll_times == [0, 0, 2, 4, 6, 8, 10, 12, 14, 15]
        assert await anext(response.body_iterator) == ": heartbeat\n\n"
        assert current_time == 30
        await response.body_iterator.aclose()
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_실제_HTTP_연결에서_유지_신호를_받고_세션_회수시_종료한다(
    postgres_database_url,
):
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
    app.state.runtime = SimpleNamespace(engine=engine, telemetry=Telemetry(config))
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
