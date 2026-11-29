"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "evidence",
    frozenset(
        {
            "evidence_decisions",
            "evidence_submissions",
            "evidence_tasks",
        }
    ),
)
