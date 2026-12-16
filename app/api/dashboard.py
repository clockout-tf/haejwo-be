"""공통 HTTP 실행 규약을 대시보드 조회에 연결한다."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.platform.database.store import UnitOfWork
from app.use_cases import dashboard_flow

if TYPE_CHECKING:
    from app.bootstrap import Runtime


def dashboard(
    u: UnitOfWork,
    actor: str,
    body: dict[str, Any],
    path: dict[str, Any],
    query: dict[str, Any],
    runtime: Runtime,
) -> dict[str, Any]:
    return dashboard_flow.dashboard(
        u,
        actor,
        include_company_contexts=True,
        enforce_catalog=True,
    )


def sync(
    u: UnitOfWork,
    actor: str,
    body: dict[str, Any],
    path: dict[str, Any],
    query: dict[str, Any],
    runtime: Runtime,
) -> dict[str, Any]:
    return dashboard_flow.sync(u, actor)


OPERATIONS = {"getDashboard": dashboard, "getSync": sync}
