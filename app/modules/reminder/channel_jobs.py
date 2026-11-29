from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.config import Config
from app.core.exceptions import require
from app.modules.settings.service import excluded
from app.platform.database.store import UnitOfWork

if TYPE_CHECKING:
    from app.bootstrap import Runtime


def notification_text(config: Config, request_id: str) -> str:
    from urllib.parse import urlencode

    from app.core.channel_adapter import public_mascot

    link = config.origin.rstrip("/") + "/?" + urlencode({"request_id": request_id})
    text = f"해줘: 확인이 필요한 업무가 있습니다. {link}"
    mascot = public_mascot(config.public_mascot_url)
    if mascot:
        text += "\n" + mascot
    return text


def execute_notify(runtime: Runtime, j: dict) -> None:
    from app.modules.workflow.jobs import live_job, renewal, success

    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, j)
        n = u.get("notification_deliveries", j["target_id"], lock=True)
        r = u.get("requests", n["request_id"])
        require(r["target_user_id"] == j["owner_id"])
        dest = (
            u.one(
                "channel_destinations",
                id=n["destination_id"],
                user_id=j["owner_id"],
                enabled=True,
            )
            if n["destination_id"]
            else None
        )
        it = (
            u.one(
                "integrations",
                id=dest["integration_id"],
                user_id=j["owner_id"],
                status="active",
            )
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
        from app.modules.workflow.service import record_external_effect_start

        record_external_effect_start(u, j["attempt_id"])
    text = notification_text(runtime.config, r["id"])
    with renewal(runtime, j):
        provider = runtime.adapters.notify(it, dest["target_ref"], text)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, j)
        from app.modules.workflow.service import record_external_receipt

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
        )
        success(u, j, n["id"])
