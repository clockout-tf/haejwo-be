"""팀 삭제를 계정 수명과 독립적으로 실행한다."""

from datetime import timedelta
from typing import TYPE_CHECKING

from app.platform.database.maintenance import record_minimum_audit
from app.platform.database.store import UnitOfWork, uid

if TYPE_CHECKING:
    from app.bootstrap import Runtime


def process_due(runtime: Runtime) -> None:
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        for event in u.rows("service_operator_audit_events", live=False, lock=True):
            if event["expires_at"] <= u.timestamp:
                u.remove("service_operator_audit_events", id=event["id"])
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
                org = u.one("organizations", id=task["org_id"], lock=True)
                if org:
                    if org["retired_at"] is None or org["purge_due_at"] > u.timestamp:
                        raise RuntimeError("team purge state mismatch")
                    for dictionary in u.rows(
                        "dictionaries", org_id=org["id"], lock=True
                    ):
                        u.change(
                            "dictionaries",
                            {"id": dictionary["id"]},
                            active_version_id=None,
                        )
                        for version in u.rows(
                            "dictionary_versions",
                            dictionary_id=dictionary["id"],
                            lock=True,
                        ):
                            u.remove("dictionary_versions", id=version["id"])
                        u.remove("dictionaries", id=dictionary["id"])
                    for member in u.rows(
                        "org_memberships", org_id=org["id"], lock=True
                    ):
                        u.remove("org_memberships", id=member["id"])
                    u.change(
                        "service_operator_audit_events",
                        {"target_kind": "team", "target_id": org["id"]},
                        target_kind=None,
                        target_id=None,
                    )
                    u.remove("organizations", id=org["id"])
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
