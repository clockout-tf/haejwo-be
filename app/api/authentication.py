"""HTTP 요청의 세션과 선택 계정을 확인한다."""

from typing import Any

from app.core.exceptions import require
from app.modules.auth import authenticate
from app.platform.database.store import UnitOfWork


def authenticate_request(
    u: UnitOfWork, cookie: str | None, expected_user: str | None
) -> dict[str, Any]:
    user = authenticate(u, cookie)
    require(
        expected_user is None or expected_user == user["id"],
        "SESSION_EXPIRED",
        401,
        "다른 계정으로 전환되었습니다. 다시 로그인하세요.",
    )
    return user
