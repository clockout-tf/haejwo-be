"""각 운영 요청과 재시도에서 권한을 확인하고 문의 본문을 제외한 감사만 기록한다."""

from functools import partial
from typing import TYPE_CHECKING

from app.core.exceptions import require
from app.modules import auth, service_ops, support
from app.platform.database.store import UnitOfWork

if TYPE_CHECKING:
    from app.bootstrap import ApiRuntime


def reply_participants(u: UnitOfWork, actor: str, path: dict) -> list[str]:
    """운영 권한을 먼저 확인하고 문의자와 운영자를 같은 순서로 잠근다."""
    auth.require_service_admin(u, actor)
    return [actor, support.ticket_owner_id(u, path["ticket_id"])]


def ops_support(
    u: UnitOfWork,
    actor: str,
    body: dict,
    path: dict,
    query: dict,
    app: "ApiRuntime",
    operation: str,
) -> dict:
    auth.require_service_admin(u, actor, lock=True)
    if operation == "createOpsSupportReply":
        value = support.create_reply(u, actor, body, path, query, app)
    elif operation == "getOpsSupportTicket":
        ticket = u.get("support_tickets", path["ticket_id"])
        value = support.ticket_dto(u, ticket)
        if query.get("purpose") == "team_creation":
            require(ticket["type"].strip() == "팀 생성 신청", "VALIDATION_ERROR", 422)
            value["requester_id"] = ticket["owner_id"]
    else:
        value = support.tickets_page(u, query, None)
    service_ops.audit(u, actor, operation, query)
    return value


def replay(
    u: UnitOfWork,
    actor: str,
    op: str,
    result_id: str,
    path: dict,
    query: dict,
    app: "ApiRuntime",
) -> dict:
    if op == "createSupportTicket":
        return support.get_ticket(u, actor, {}, {"ticket_id": result_id}, query, app)
    auth.require_service_admin(u, actor, lock=True)
    ticket = u.get("support_tickets", path["ticket_id"])
    message = u.get("support_messages", result_id)
    require(
        message["ticket_id"] == ticket["id"] and message["author_id"] == actor,
        "RESOURCE_NOT_FOUND",
        404,
    )
    service_ops.audit(u, actor, op, query)
    return support.reply_dto(u, message)


OPERATIONS = {
    op: partial(ops_support, operation=op)
    for op in ("listOpsSupportTickets", "getOpsSupportTicket", "createOpsSupportReply")
}
