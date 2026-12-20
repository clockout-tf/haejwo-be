from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.exceptions import AppError, require
from app.modules.auth import active_integration_for_user
from app.modules.reminder.notification import notification_text
from app.modules.settings import enabled_channel_destination, excluded
from app.platform.database.store import UnitOfWork

if TYPE_CHECKING:
    from app.bootstrap import Runtime


def execute_notify(runtime: Runtime, j: dict) -> None:
    from app.modules.workflow import live_job, renewal, success

    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, j)
        n = u.get("notification_deliveries", j["target_id"], lock=True)
        r = u.get("requests", n["request_id"])
        require(r["target_user_id"] == j["owner_id"])
        dest = (
            enabled_channel_destination(u, j["owner_id"], n["destination_id"])
            if n["destination_id"]
            else None
        )
        it = (
            active_integration_for_user(u, j["owner_id"], dest["integration_id"])
            if dest
            else None
        )
        if (
            n["status"] in {"cancelled", "suppressed"}
            or r["status"] != "open"
            or not it
            or excluded(u, j["owner_id"])
        ):
            u.change(
                "notification_deliveries",
                {"id": n["id"]},
                status="suppressed" if r["status"] == "open" else "cancelled",
            )
            success(u, j, n["id"])
            return
        require(n["status"] in {"pending", "retry_wait"})
        u.change("notification_deliveries", {"id": n["id"]}, status="sending")
        from app.modules.workflow import record_external_effect_start

        record_external_effect_start(u, j["attempt_id"])
    text = notification_text(
        runtime.config.origin, runtime.config.public_mascot_url, r["id"]
    )
    with renewal(runtime, j):
        provider = runtime.adapters.notify(it, dest["target_ref"], text)
    try:
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            live_job(u, j)
            from app.modules.workflow import record_external_receipt

            record_external_receipt(u, j["attempt_id"], provider)
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            live_job(u, j)
            u.change(
                "notification_deliveries",
                {"id": n["id"]},
                status="sent",
                provider_ref=provider,
                sent_at=u.timestamp,
                error_code=None,
            )
            success(u, j, n["id"])
    except Exception as error:
        raise AppError(
            "RESULT_UNKNOWN", 409, external_result="unknown", owner="backend"
        ) from error
