"""실제 세션과 PostgreSQL을 사용해 상태 알림 연결을 검증한다."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from starlette.requests import Request

from app.core.config import Config
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth import issue_session, revoke_session
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork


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
