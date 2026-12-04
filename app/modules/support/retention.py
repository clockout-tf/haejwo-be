from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "support",
    frozenset({"support_tickets", "support_messages", "support_email_deliveries"}),
)
