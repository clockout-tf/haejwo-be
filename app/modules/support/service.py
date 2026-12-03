"""로그인 회원의 문의와 운영 답변을 저장한다. 발송은 별도 worker가 수행한다."""

from typing import TYPE_CHECKING

from app.core.contracts import page
from app.core.exceptions import require
from app.modules import auth, workflow
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import grant

from .address import protect_address
from .retention import SUPPORT_MESSAGE_RESOURCE, SUPPORT_OWNER_ROLE

if TYPE_CHECKING:
    from app.bootstrap import ApiRuntime


def reply_dto(u: UnitOfWork, message: dict) -> dict:
    delivery = u.one("support_email_deliveries", message_id=message["id"])
    require(delivery is not None, "RESOURCE_NOT_FOUND", 404)
    return {
        "id": message["id"],
        "body": message["body"],
        "delivery_status": delivery["status"],
    }


def ticket_dto(u: UnitOfWork, ticket: dict) -> dict:
    messages = u.rows("support_messages", ticket_id=ticket["id"])
    question = next(
        (message for message in messages if message["author_kind"] == "user"), None
    )
    require(question is not None, "RESOURCE_NOT_FOUND", 404)
    return {
        "id": ticket["id"],
        "type": ticket["type"],
        "status": ticket["status"],
        "body": question["body"],
        "replies": [
            reply_dto(u, message)
            for message in messages
            if message["author_kind"] == "operator"
        ],
    }


def tickets_page(u: UnitOfWork, query: dict, owner: str | None) -> dict:
    tickets = u.rows("support_tickets", **({"owner_id": owner} if owner else {}))
    tickets.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
    result = page(tickets, query)
    return {**result, "items": [ticket_dto(u, row) for row in result["items"]]}


def create_ticket(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    category, text = body["type"].strip(), body["body"].strip()
    require(
        category and text, "VALIDATION_ERROR", 422, "문의 유형과 내용을 입력하세요."
    )
    ticket = u.add("support_tickets", owner_id=actor, type=category, status="open")
    u.add(
        "support_messages",
        ticket_id=ticket["id"],
        author_id=actor,
        author_kind="user",
        body=text,
    )
    return ticket_dto(u, ticket)


def list_tickets(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    return tickets_page(u, query, actor)


def get_ticket(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    ticket = u.one("support_tickets", id=path["ticket_id"], owner_id=actor)
    require(ticket is not None, "RESOURCE_NOT_FOUND", 404)
    return ticket_dto(u, ticket)


def ticket_owner_id(u: UnitOfWork, ticket_id: str) -> str:
    return u.get("support_tickets", ticket_id)["owner_id"]


def create_reply(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "ApiRuntime"
) -> dict:
    text = body["body"].strip()
    require(text, "VALIDATION_ERROR", 422, "답변 내용을 입력하세요.")
    ticket = u.get("support_tickets", path["ticket_id"], lock=True)
    require(ticket["status"] == "open", "INVALID_STATE", 409, "이미 답변한 문의입니다.")
    owner = auth.active_user_by_id(u, ticket["owner_id"], lock=True)
    require(owner is not None, "RESOURCE_NOT_FOUND", 404)
    ciphertext = protect_address(app.config, owner["email"])
    message = u.add(
        "support_messages",
        ticket_id=ticket["id"],
        author_id=actor,
        author_kind="operator",
        body=text,
    )
    grant(
        u,
        message,
        owner["id"],
        SUPPORT_OWNER_ROLE,
        resource_kind=SUPPORT_MESSAGE_RESOURCE,
    )
    delivery = u.add(
        "support_email_deliveries",
        message_id=message["id"],
        recipient_ciphertext=ciphertext,
        status="pending",
    )
    workflow.register_job(u, "send_support_email", delivery["id"], owner["id"])
    u.change("support_tickets", {"id": ticket["id"]}, status="answered")
    if owner["id"] != actor:
        u.bump(owner["id"])
    return reply_dto(u, message)


def reply_for_retention(u: UnitOfWork, message_id: str) -> dict | None:
    """직접 소유 권한이 가리키는 답변을 삭제 범위에 포함한다."""
    return u.one("support_messages", id=message_id, author_kind="operator", live=False)
