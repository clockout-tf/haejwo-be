"""인증된 사용자에게 상태 변경 이벤트를 전달한다."""

import asyncio
import json
from time import monotonic

from fastapi import Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.api.authentication import authenticate_request
from app.core.exceptions import AppError
from app.platform.database.store import UnitOfWork, now


async def stream_events(request: Request) -> StreamingResponse:
    request.scope["haejwo_operation"] = "streamEvents"
    cookie = request.cookies.get("haejwo_session")

    def read_state() -> int:
        with request.app.state.runtime.engine.begin() as conn:
            return authenticate_request(
                UnitOfWork(conn), cookie, request.headers.get("X-Haejwo-User")
            )["state_version"]

    await run_in_threadpool(read_state)

    async def stream():
        prior = -1
        next_poll = next_heartbeat = monotonic()
        while not await request.is_disconnected():
            current = monotonic()
            poll_due = current >= next_poll
            heartbeat_due = current >= next_heartbeat
            try:
                value = await run_in_threadpool(read_state)
            except AppError:
                return
            if poll_due:
                next_poll = monotonic() + 2
            if value != prior:
                event = {
                    "state_version": value,
                    "areas": ["all"],
                    "server_time": now().isoformat(),
                }
                yield (
                    f"id: {value}\nevent: state_changed\ndata: {json.dumps(event)}\n\n"
                )
                prior = value
            if heartbeat_due:
                yield ": heartbeat\n\n"
                next_heartbeat = monotonic() + 15
            delay = max(0, min(next_poll, next_heartbeat) - monotonic())
            await asyncio.sleep(delay)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
