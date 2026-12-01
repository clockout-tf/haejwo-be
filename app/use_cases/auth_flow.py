"""Google 로그인 완료 시 인증과 추적 재개를 한 DB 변경으로 조율한다."""

from fastapi.responses import RedirectResponse

from app.bootstrap import Runtime
from app.modules.auth import complete_oauth_callback
from app.modules.auth import me as user_profile
from app.modules.document import mark_reauthorized
from app.modules.settings import (
    initialize as initialize_settings,
)
from app.modules.settings import (
    settings as user_settings,
)
from app.platform.database.store import UnitOfWork


def get_me(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return user_profile(u, actor, user_settings(u, actor)["timezone"])


OPERATIONS = {"getMe": get_me}


def complete_google_login(
    app: Runtime,
    query: dict,
    old_cookie: str | None,
    browser_binding: str | None,
) -> RedirectResponse:
    return complete_oauth_callback(
        app,
        query,
        old_cookie,
        initialize_settings,
        browser_binding,
        mark_reauthorized=mark_reauthorized,
    )
