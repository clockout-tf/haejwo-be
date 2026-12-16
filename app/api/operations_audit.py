"""HTTP 요청의 운영 감사 기록을 담당 모듈에 전달한다."""

from typing import TYPE_CHECKING, Callable

from fastapi import Request

from app.modules import auth, service_ops
from app.platform.database.store import UnitOfWork
from app.platform.observability import request_id, uuid_value

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine


def audit_backup_failure(
    engine: Callable[[], "Engine"], request: Request, status: int
) -> None:
    if request.scope.get("haejwo_operation") != "exportTeamBackup":
        return
    with engine().begin() as connection:
        u = UnitOfWork(connection)
        actor = request.scope.get("haejwo_actor_id")
        if actor and not auth.user_if_exists(u, actor):
            actor = None
        org_id = uuid_value(request.path_params.get("org_id"))
        outcome = "failed" if status >= 500 else "denied"
        service_ops.record_team_backup_failure(u, actor, org_id, request_id(), outcome)


def audit_ops_failure(
    engine: Callable[[], "Engine"], request: Request, status: int
) -> None:
    operation = request.scope.get("haejwo_operation")
    if operation not in service_ops.AUDIT_ACTIONS:
        return
    with engine().begin() as connection:
        u = UnitOfWork(connection)
        actor = request.scope.get("haejwo_actor_id")
        if actor and not auth.user_if_exists(u, actor):
            actor = None
        path, query = request.path_params, request.query_params
        target_kind, target_id = None, None
        for key, kind in (
            ("company_id", "company"),
            ("org_id", "team"),
            ("user_id", "user"),
        ):
            raw = path.get(key) or query.get(key)
            parsed = uuid_value(raw) if raw else None
            if parsed:
                target_kind, target_id = kind, parsed
                break
        service_ops.record_operation_failure(
            u,
            actor,
            operation,
            target_kind,
            target_id,
            request.scope.get("haejwo_request_id") or request_id(),
            "failed" if status >= 500 else "denied",
        )
