"""반복 실행 가능한 서버 임시 자원 정리.

R90 관계 정리는 purge 모듈에서 수행한다. 이 모듈은 임시 자원을 조율한다.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.platform.database.maintenance import expire_command_keys_and_audit
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import expire_uploads

if TYPE_CHECKING:
    from app.bootstrap import Runtime


def expire_temporary(u: UnitOfWork, runtime: Runtime) -> None:
    """만료 업로드·편집·세션·중복키 및 안전한 PC 읽기 실행권을 정리한다."""
    from app.modules.auth.service import expire_sessions
    from app.modules.report.service import expire_edit_sessions
    from app.modules.workflow.pc import expire_claims

    expire_uploads(u, runtime)
    expire_edit_sessions(u)
    expire_sessions(u)
    expire_command_keys_and_audit(u)
    from app.modules.delivery.storage_jobs import (
        mark_pc_write_unknown,
        refresh_pc_storage_status,
    )

    for effect, job, item_id, code in expire_claims(u):
        if effect == "write":
            mark_pc_write_unknown(u, job, item_id, code)
        else:
            task = u.one("storage_tasks", id=job["target_id"], lock=True)
            if task:
                refresh_pc_storage_status(u, job, task)
