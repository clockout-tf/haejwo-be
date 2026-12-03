from app.modules.support.address import reveal_address
from app.modules.support.email_job import (
    email_snapshot,
    mark_accepted,
    mark_sending,
    record_failure,
)
from app.modules.support.retention import (
    RETENTION,
    SUPPORT_MESSAGE_RESOURCE,
    SUPPORT_OWNER_ROLE,
)
from app.modules.support.service import (
    create_reply,
    create_ticket,
    get_ticket,
    list_tickets,
    reply_dto,
    reply_for_retention,
    ticket_dto,
    ticket_owner_id,
    tickets_page,
)

OPERATIONS = {
    "createSupportTicket": create_ticket,
    "listSupportTickets": list_tickets,
    "getSupportTicket": get_ticket,
}
__all__ = [
    "RETENTION",
    "SUPPORT_MESSAGE_RESOURCE",
    "SUPPORT_OWNER_ROLE",
    "OPERATIONS",
    "create_reply",
    "email_snapshot",
    "get_ticket",
    "mark_accepted",
    "mark_sending",
    "record_failure",
    "reveal_address",
    "reply_for_retention",
    "reply_dto",
    "ticket_dto",
    "ticket_owner_id",
    "tickets_page",
]
