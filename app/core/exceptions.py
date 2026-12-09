from collections.abc import Mapping

from app.platform.observability import request_id


class AppError(Exception):
    def __init__(
        self,
        code: str,
        status: int = 409,
        message: str = "요청 조건을 확인하세요.",
        *,
        stage: str = "other",
        origin: str = "backend",
        owner: str = "user",
        external_result: str = "not_applicable",
        retryable: bool = False,
        retry_after_seconds: int | None = None,
        auto_retry: bool = True,
    ) -> None:
        super().__init__(code)
        if retry_after_seconds is not None and retry_after_seconds < 0:
            raise ValueError("Retry-After must be non-negative")
        self.status = status
        self.retry_after_seconds = retry_after_seconds
        self.auto_retry = auto_retry
        self.info = {
            "code": code,
            "message": message,
            "request_id": request_id(),
            "retryable": retryable,
            "origin": origin,
            "stage": stage,
            "resolution_owner": owner,
            "external_result": external_result,
        }


def require(
    condition: bool,
    code: str = "INVALID_STATE",
    status: int = 409,
    message: str = "요청 조건을 확인하세요.",
) -> None:
    if not condition:
        raise AppError(code, status, message)


def rate_limit_error(headers: Mapping[str, str]) -> AppError:
    """Retry-After can be seconds or an HTTP date; invalid values use Job backoff."""
    from datetime import datetime, timezone
    from email.utils import parsedate_to_datetime

    error = AppError(
        "PROVIDER_RATE_LIMIT",
        429,
        external_result="confirmed_failure",
        retryable=True,
        origin="external_service",
    )
    value = headers.get("Retry-After", "")
    try:
        delay = float(value)
    except ValueError, TypeError:
        try:
            delay = (
                parsedate_to_datetime(value) - datetime.now(timezone.utc)
            ).total_seconds()
        except ValueError, TypeError, OverflowError:
            delay = 0
    from math import isfinite

    error.retry_after_seconds = max(0, delay) if isfinite(delay) else 0
    return error
