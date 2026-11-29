"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "reminder",
    frozenset(
        {
            "confirmation_corrections",
            "confirmation_records",
            "notification_deliveries",
            "requests",
            "workflow_notification_preferences",
        }
    ),
)
