"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "delivery",
    frozenset(
        {
            "delivery_messages",
            "delivery_recipients",
            "receipts",
            "storage_items",
            "storage_tasks",
        }
    ),
)
