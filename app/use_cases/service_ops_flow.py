"""서비스 관리자 요청과 수명주기 처리를 한 트랜잭션에서 조율한다."""

from app.bootstrap import Runtime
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


OPERATIONS = {"retireOpsTeam": retire_team}
