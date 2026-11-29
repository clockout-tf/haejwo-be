"""Bound external I/O by the current attempt; leave five seconds for DB commit."""

from contextvars import ContextVar, Token
from time import monotonic
from types import ModuleType

from app.core.exceptions import AppError

_deadline: ContextVar[float | None] = ContextVar("attempt_deadline", default=None)


def start(seconds: float) -> Token[float | None]:
    return _deadline.set(monotonic() + seconds)


def reset(token: Token[float | None]) -> None:
    _deadline.reset(token)


def remaining(maximum: float) -> float:
    deadline = _deadline.get()
    seconds = (
        min(maximum, deadline - monotonic() - 5) if deadline is not None else maximum
    )
    if seconds <= 0:
        raise AppError(
            "JOB_TIMEOUT", 504, external_result="not_started", retryable=True
        )
    return seconds


def http_timeout(module: ModuleType, maximum: float) -> object:
    seconds = remaining(maximum)
    # Both real SDKs expose Timeout; the fixture uses a conservative scalar.
    factory = getattr(module, "Timeout", None)
    return factory(seconds, connect=min(10, seconds)) if factory else min(10, seconds)
