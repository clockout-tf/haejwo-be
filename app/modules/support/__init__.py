from app.modules.support.retention import RETENTION
from app.modules.support.service import (
    create_reply,
    create_ticket,
    get_ticket,
    list_tickets,
    reply_dto,
    ticket_dto,
    tickets_page,
)

OPERATIONS = {
    "createSupportTicket": create_ticket,
    "listSupportTickets": list_tickets,
    "getSupportTicket": get_ticket,
}
__all__ = [
    "RETENTION",
    "OPERATIONS",
    "create_reply",
    "get_ticket",
    "reply_dto",
    "ticket_dto",
    "tickets_page",
]
