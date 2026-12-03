"""격리된 테스트 환경에서만 등록하는 준비 경로."""

import hmac
import re

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.config import Config
from app.core.exceptions import require
from app.core.surface import ApiSurface
from app.modules.auth import (
    active_user_by_email,
    issue_session,
    require_service_admin,
    revoke_session,
)
from app.platform.database.store import UnitOfWork


def create_test_router(config: Config) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    @router.get("/test/isolation")
    def test_isolation(request: Request) -> JSONResponse:
        require(
            bool(config.test_login_key)
            and hmac.compare_digest(
                request.headers.get("X-Test-Key", ""), config.test_login_key
            ),
            "ACCESS_DENIED",
            403,
        )
        require(
            bool(re.fullmatch(r"haejwo-e2e-[a-z0-9]{12,32}", config.test_run_id)),
            "RESOURCE_NOT_FOUND",
            404,
        )
        return JSONResponse(
            {"run_id": config.test_run_id}, headers={"Cache-Control": "no-store"}
        )

    @router.post("/test/session")
    def test_login(request: Request, email: str) -> JSONResponse:
        request.scope["haejwo_operation"] = "testSession"
        require(
            bool(config.test_login_key)
            and hmac.compare_digest(
                request.headers.get("X-Test-Key", ""), config.test_login_key
            ),
            "ACCESS_DENIED",
            403,
        )
        with request.app.state.runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            user = active_user_by_email(u, email)
            require(user and email.endswith("@example.test"), "RESOURCE_NOT_FOUND", 404)
            if config.api_surface is ApiSurface.OPERATOR:
                require_service_admin(u, user["id"], lock=True)
            previous = config.api_surface.session_token(
                request.cookies, test_mode=config.app_env == "test"
            )
            revoke_session(u, previous)
            token = issue_session(u, user["id"], surface=config.api_surface)
        response = JSONResponse({"user_id": user["id"]})
        response.set_cookie(
            config.session_cookie_name,
            token,
            httponly=True,
            secure=config.cookie_secure,
            samesite="lax",
        )
        return response

    return router
