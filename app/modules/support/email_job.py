"""문의 답변 발송의 소유권과 외부 효과 상태를 관리한다."""

from typing import NamedTuple

from app.core.exceptions import require
from app.platform.database.store import UnitOfWork


class EmailSnapshot(NamedTuple):
    delivery_id: str
    message_id: str
    ticket_id: str
    owner_id: str
    recipient_ciphertext: str
    body: str


def email_snapshot(u: UnitOfWork, job: dict) -> EmailSnapshot:
    delivery = u.get("support_email_deliveries", job["target_id"])
    message = u.get("support_messages", delivery["message_id"])
    ticket = u.get("support_tickets", message["ticket_id"])
    require(
        ticket["owner_id"] == job["owner_id"]
        and ticket["status"] == "answered"
        and message["author_kind"] == "operator"
        and delivery["status"] == "pending",
        "INVALID_STATE",
    )
    return EmailSnapshot(
        delivery["id"],
        message["id"],
        ticket["id"],
        ticket["owner_id"],
        delivery["recipient_ciphertext"],
        message["body"],
    )


def mark_sending(u: UnitOfWork, job: dict, expected: EmailSnapshot) -> None:
    u.get("support_email_deliveries", job["target_id"], lock=True)
    # 잠금을 기다리는 사이 문의와 발송 정보가 만료될 수 있다.
    u.timestamp = u.clock()
    require(email_snapshot(u, job) == expected, "INVALID_STATE")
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
