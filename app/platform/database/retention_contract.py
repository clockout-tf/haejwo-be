"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "database",
    frozenset(
        {
            "command_keys",
            "minimum_audit_events",
            "classification_policies",
            "classification_source_defaults",
            "company_pc_input_source_defaults",
            "classification_requests",
            "classification_audit_events",
        }
    ),
)
