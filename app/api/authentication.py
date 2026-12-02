"""HTTP 요청의 세션, 선택 계정과 변경 요청 권한을 확인한다."""

import hmac
from typing import Any

from fastapi import Request

from app.core.exceptions import require
from app.modules.auth import authenticate, csrf
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import upload_reservation_for_owner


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


def require_mutation_csrf(
    request: Request, cookie: str, *, expected_origin: str, session_secret: str
) -> None:
    """변경 요청의 출처와 현재 세션에 연결된 토큰을 검사한다."""
    require(
        request.headers.get("origin") == expected_origin
        and hmac.compare_digest(
            request.headers.get("X-CSRF-Token", ""), csrf(session_secret, cookie)
        ),
        "CSRF_INVALID",
        403,
    )


def counts_as_activity(
    u: UnitOfWork, actor: str, operation: str, body: Any, path: dict[str, Any]
) -> bool:
    """자동 PC 수집·heartbeat는 사용자의 직접 활동이 아니다."""
    if operation in {
        "heartbeatDevice",
        "heartbeatEdit",
        "claimPcCommand",
        "submitPcResult",
        "logout",
    }:
        return False
    if operation == "reserveUpload":
        return body["purpose"] != "pc_result"
    if operation in {"uploadContent", "releaseUpload"}:
        reservation = upload_reservation_for_owner(
            u, path["upload_id"], actor, live=False
        )
        return bool(reservation and reservation["purpose"] != "pc_result")
    return True
