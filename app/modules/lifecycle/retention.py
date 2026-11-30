"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "lifecycle",
    frozenset(
        {
            "backup_checks",
            "backup_packages",
            "backup_preservation_choices",
            "deletion_items",
            "deletion_tasks",
            "team_purge_tasks",
            "service_operator_audit_events",
        }
    ),
)
