"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "database",
    frozenset(
        {
            "command_keys",
            "minimum_audit_events",
        }
    ),
)
