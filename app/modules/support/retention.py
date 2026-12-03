from app.platform.database.retention import RetentionOwner

SUPPORT_MESSAGE_RESOURCE = "support_message"
SUPPORT_OWNER_ROLE = "support_owner"

RETENTION = RetentionOwner(
    "support",
    frozenset({"support_tickets", "support_messages", "support_email_deliveries"}),
)
