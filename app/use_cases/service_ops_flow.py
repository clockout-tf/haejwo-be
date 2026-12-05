"""서비스 관리자 요청과 수명주기 처리를 한 트랜잭션에서 조율한다."""

from datetime import datetime

from app.bootstrap import ApiRuntime, Runtime
from app.modules import lifecycle, service_ops
from app.platform.database.store import UnitOfWork


def retire_team(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return service_ops.retire_team(
        u,
        actor,
        body,
        path,
        query,
        app,
        schedule_purge=lifecycle.schedule_team_purge,
    )


def get_storage_usage(
    u: UnitOfWork,
    actor: str,
    body: dict,
    path: dict,
    query: dict,
    app: ApiRuntime,
    *,
    physical_usage: tuple[int, datetime] | None = None,
) -> dict:
    return service_ops.storage_usage(
        u,
        actor,
        body,
        path,
        query,
        physical_usage=physical_usage,
    )


OPERATIONS = {"retireOpsTeam": retire_team, "getOpsUsage": get_storage_usage}
