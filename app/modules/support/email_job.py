"""문의 답변 발송의 소유권과 외부 효과 상태를 관리한다."""

from typing import NamedTuple

from app.core.exceptions import require
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import has_resource_grant

from .retention import SUPPORT_MESSAGE_RESOURCE, SUPPORT_OWNER_ROLE


class EmailSnapshot(NamedTuple):
    delivery_id: str
    message_id: str
    ticket_id: str
    owner_id: str
    recipient_ciphertext: str
    body: str


def email_snapshot(u: UnitOfWork, job: dict, *, lock: bool = False) -> EmailSnapshot:
    delivery = u.get("support_email_deliveries", job["target_id"], lock=lock)
    message = u.get("support_messages", delivery["message_id"])
    require(
        message["author_kind"] == "operator"
        and has_resource_grant(
            u,
            SUPPORT_MESSAGE_RESOURCE,
            message["id"],
            job["owner_id"],
            SUPPORT_OWNER_ROLE,
            lock=lock,
        )
        and delivery["status"] == "pending",
        "INVALID_STATE",
    )
    return EmailSnapshot(
        delivery["id"],
        message["id"],
        message["ticket_id"],
        job["owner_id"],
        delivery["recipient_ciphertext"],
        message["body"],
    )


def mark_sending(u: UnitOfWork, job: dict, expected: EmailSnapshot) -> None:
    require(email_snapshot(u, job, lock=True) == expected, "INVALID_STATE")
    u.change("support_email_deliveries", {"id": expected.delivery_id}, status="sending")


def mark_accepted(u: UnitOfWork, delivery_id: str, provider_id: str) -> None:
    delivery = u.get("support_email_deliveries", delivery_id, lock=True)
    require(delivery["status"] in {"sending", "unknown"}, "INVALID_STATE")
    u.change(
        "support_email_deliveries",
        {"id": delivery_id},
        status="accepted",
        provider_id=provider_id,
    )


def record_failure(u: UnitOfWork, delivery_id: str, job_status: str) -> None:
    delivery = u.one("support_email_deliveries", id=delivery_id, lock=True)
    if not delivery or delivery["status"] == "accepted":
        return
    status = (
        "unknown"
        if job_status == "unknown"
        else "pending"
        if job_status in {"pending", "retry_wait"}
        else "failed"
    )
    u.change("support_email_deliveries", {"id": delivery_id}, status=status)
