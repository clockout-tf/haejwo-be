"""팀 삭제를 계정 수명과 독립적으로 실행한다."""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from app.platform.database.maintenance import record_minimum_audit
from app.platform.database.store import UnitOfWork, uid

if TYPE_CHECKING:
    from app.bootstrap import Runtime


def schedule_team_purge(u: UnitOfWork, org_id: str, purge_due_at: datetime) -> None:
    """삭제 대기 팀의 수명주기 정리 작업을 같은 트랜잭션에 예약한다."""
    u.add(
        "team_purge_tasks",
        org_id=org_id,
        status="pending",
        purge_due_at=purge_due_at,
        lease_owner=None,
        lease_until=None,
        lease_epoch=0,
        attempt_count=0,
        last_error_code=None,
        expires_at=None,
        completed_at=None,
    )


def process_due(runtime: Runtime) -> None:
    from app.modules.service_ops import expire_audit_events

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        expire_audit_events(u)
        for task in u.rows("team_purge_tasks", live=False, lock=True):
            if (
                task["status"] == "succeeded"
                and task["expires_at"]
                and task["expires_at"] <= u.timestamp
            ):
                u.remove("team_purge_tasks", id=task["id"])
        ids = [
            row["id"]
            for row in u.rows("team_purge_tasks", live=False)
            if row["purge_due_at"] <= u.timestamp
            and (
                row["status"] in {"pending", "failed"}
                or (
                    row["status"] == "running"
                    and row["lease_until"] is not None
                    and row["lease_until"] <= u.timestamp
                )
            )
        ]
    for task_id in ids:
        owner = uid()
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            task = u.one("team_purge_tasks", id=task_id, lock=True, live=False)
            if (
                not task
                or task["purge_due_at"] > u.timestamp
                or task["status"] == "succeeded"
            ):
                continue
            if (
                task["status"] == "running"
                and task["lease_until"]
                and task["lease_until"] > u.timestamp
            ):
                continue
            epoch = task["lease_epoch"] + 1
            u.change(
                "team_purge_tasks",
                {"id": task_id},
                status="running",
                lease_owner=owner,
                lease_until=u.timestamp + timedelta(minutes=5),
                lease_epoch=epoch,
                attempt_count=task["attempt_count"] + 1,
                last_error_code=None,
            )
        try:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                task = u.one("team_purge_tasks", id=task_id, lock=True, live=False)
                if (
                    not task
                    or task["status"] != "running"
                    or task["lease_owner"] != owner
                    or task["lease_epoch"] != epoch
                    or task["lease_until"] <= u.timestamp
                ):
                    continue
                from app.modules.auth import (
                    finish_team_purge,
                    lock_team_for_purge,
                    purge_team_memberships,
                )

                if task["org_id"] and lock_team_for_purge(u, task["org_id"]):
                    from app.modules.service_ops import anonymize_team_audit
                    from app.modules.transcription import purge_team_dictionaries

                    org_id = task["org_id"]
                    purge_team_dictionaries(u, org_id)
                    purge_team_memberships(u, org_id)
                    anonymize_team_audit(u, org_id)
                    finish_team_purge(u, org_id)
                u.change(
                    "team_purge_tasks",
                    {"id": task_id},
                    status="succeeded",
                    lease_owner=None,
                    lease_until=None,
                    completed_at=u.timestamp,
                    expires_at=u.timestamp + timedelta(days=180),
                )
                record_minimum_audit(u, "team_purge", "succeeded")
        except Exception:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                task = u.one("team_purge_tasks", id=task_id, lock=True, live=False)
                if (
                    task
                    and task["status"] == "running"
                    and task["lease_owner"] == owner
                    and task["lease_epoch"] == epoch
                ):
                    u.change(
                        "team_purge_tasks",
                        {"id": task_id},
                        status="failed",
                        lease_owner=None,
                        lease_until=None,
                        last_error_code="INTERNAL_ERROR",
                    )
                    record_minimum_audit(u, "team_purge", "failed")
