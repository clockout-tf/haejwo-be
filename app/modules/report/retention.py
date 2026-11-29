"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "report",
    frozenset(
        {
            "edit_sessions",
            "report_checks",
            "report_outputs",
            "report_revisions",
            "reports",
        }
    ),
)
