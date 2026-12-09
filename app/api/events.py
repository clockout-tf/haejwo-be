"""인증된 사용자에게 제한된 상태 변경 이벤트를 전달한다."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from time import monotonic
from uuid import uuid4

import anyio
from fastapi import Request
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool
from starlette.types import Message, Receive, Scope, Send

from app.api.authentication import authenticate_request
from app.core.exceptions import AppError
from app.platform.database.store import UnitOfWork, now
from app.platform.sse_admission import SseAdmission

MAX_STREAM_SECONDS = 30 * 60
SEND_TIMEOUT_SECONDS = 30
POLL_INTERVAL_SECONDS = 2
HEARTBEAT_INTERVAL_SECONDS = 15
LEASE_RENEW_INTERVAL_SECONDS = 15


class _SendTimeout(Exception):
    pass


class _SseStreamingResponse(StreamingResponse):
    def __init__(
        self,
        *args,
        admitted_at: float,
        max_duration_seconds: float,
        renew_lease: Callable[[int], Awaitable[bool]],
        release_lease: Callable[[], Awaitable[None]],
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._admitted_at = admitted_at
        self._max_duration_seconds = max_duration_seconds
        self._renew_lease = renew_lease
        self._release_lease = release_lease

    async def stream_response(self, send: Send) -> None:
        async def send_with_deadline(message: Message) -> None:
            try:
                await asyncio.wait_for(send(message), timeout=SEND_TIMEOUT_SECONDS)
            except TimeoutError:
                raise _SendTimeout from None

        try:
            await super().stream_response(send_with_deadline)
        except _SendTimeout:
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                await close()

    async def _watch_lease(self) -> None:
        next_renewal = self._admitted_at + LEASE_RENEW_INTERVAL_SECONDS
        deadline = self._admitted_at + self._max_duration_seconds
        while True:
            current = monotonic()
            if current >= deadline:
                return
            await asyncio.sleep(max(0, min(next_renewal, deadline) - current))
            current = monotonic()
            if current >= deadline:
                return
            remaining_ms = int(max(0, deadline - current) * 1000)
            if remaining_ms <= 0:
                return
            try:
                if not await self._renew_lease(remaining_ms):
                    return
            except RedisError:
                return
            next_renewal = monotonic() + LEASE_RENEW_INTERVAL_SECONDS

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        stream_open = False
        sending = False

        async def track_send(message: Message) -> None:
            nonlocal stream_open, sending
            sending = True
            await send(message)
            sending = False
            if message["type"] == "http.response.start":
                stream_open = True
            elif message["type"] == "http.response.body" and not message.get(
                "more_body"
            ):
                stream_open = False

        response_task = asyncio.create_task(
            super().__call__(scope, receive, track_send)
        )
        lease_task = asyncio.create_task(self._watch_lease())
        try:
            done, _ = await asyncio.wait(
                {response_task, lease_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            stopped_by_lease = lease_task in done and response_task not in done
            if stopped_by_lease:
                response_task.cancel()
            else:
                lease_task.cancel()
            await asyncio.gather(response_task, lease_task, return_exceptions=True)
            if lease_task in done and not lease_task.cancelled():
                lease_task.result()
            if response_task.done() and not response_task.cancelled():
                response_task.result()
            if stopped_by_lease and stream_open and not sending:
                try:
                    await asyncio.wait_for(
                        send(
                            {
                                "type": "http.response.body",
                                "body": b"",
                                "more_body": False,
                            }
                        ),
                        timeout=1,
                    )
                except OSError, TimeoutError:
                    # 연결이 이미 끊겼거나 종료 프레임을 보낼 수 없다.
                    pass
        finally:
            for task in (response_task, lease_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(response_task, lease_task, return_exceptions=True)
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                with anyio.CancelScope(shield=True):
                    await close()
            await self._release_lease()


async def stream_events(request: Request) -> StreamingResponse:
    request.scope["haejwo_operation"] = "streamEvents"
    config = request.app.state.runtime.config
    cookie = config.api_surface.session_token(
        request.cookies,
        test_mode=config.app_env == "test",
        secure=config.cookie_secure,
    )

    def read_state() -> tuple[str, int]:
        with request.app.state.runtime.engine.begin() as conn:
            user = authenticate_request(
                UnitOfWork(conn), cookie, request.headers.get("X-Haejwo-User")
            )
            return user["id"], user["state_version"]

    user_id, _ = await run_in_threadpool(read_state)
    admission = SseAdmission.from_url(request.app.state.runtime.config.redis_url)
    lease_id = uuid4().hex
    try:
        decision = await admission.admit(user_id, lease_id)
    except RedisError:
        await admission.close()
        raise AppError(
            "SSE_ADMISSION_UNAVAILABLE",
            503,
            retryable=True,
            owner="operator",
        ) from None

    if not decision.admitted:
        await admission.close()
        if decision.error_code is None or decision.retry_after_seconds is None:
            raise AppError(
                "SSE_ADMISSION_UNAVAILABLE",
                503,
                retryable=True,
                owner="operator",
            )
        raise AppError(
            decision.error_code,
            429,
            retryable=True,
            owner="frontend",
            retry_after_seconds=decision.retry_after_seconds,
        )

    released = False

    async def release_lease() -> None:
        nonlocal released
        if released:
            return
        released = True
        with anyio.CancelScope(shield=True):
            try:
                await admission.release(user_id, lease_id)
            except RedisError:
                # Lease TTL 회수가 연결 종료 시 정리 실패의 안전망이다.
                pass
            finally:
                try:
                    await admission.close()
                except RedisError:
                    pass

    async def renew_lease(remaining_ms: int) -> bool:
        return await admission.renew(user_id, lease_id, remaining_ms)

    admitted_at = monotonic()

    async def stream():
        prior = -1
        next_poll = next_heartbeat = admitted_at
        try:
            while monotonic() - admitted_at < MAX_STREAM_SECONDS:
                if await request.is_disconnected():
                    return

                current = monotonic()
                if current >= next_poll:
                    try:
                        current_user_id, version = await run_in_threadpool(read_state)
                    except AppError:
                        return
                    if current_user_id != user_id:
                        return
                    next_poll = monotonic() + POLL_INTERVAL_SECONDS
                    if version != prior:
                        event = {
                            "state_version": version,
                            "areas": ["all"],
                            "server_time": now().isoformat(),
                        }
                        yield (
                            f"id: {version}\nevent: state_changed\n"
                            f"data: {json.dumps(event)}\n\n"
                        )
                        prior = version

                current = monotonic()
                if current >= next_heartbeat:
                    next_heartbeat = current + HEARTBEAT_INTERVAL_SECONDS
                    yield ": heartbeat\n\n"

                expires_at = admitted_at + MAX_STREAM_SECONDS
                delay = max(
                    0,
                    min(next_poll, next_heartbeat, expires_at) - monotonic(),
                )
                await asyncio.sleep(delay)
        finally:
            await release_lease()

    return _SseStreamingResponse(
        stream(),
        admitted_at=admitted_at,
        max_duration_seconds=MAX_STREAM_SECONDS,
        renew_lease=renew_lease,
        release_lease=release_lease,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
