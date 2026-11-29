"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "workflow",
    frozenset(
        {
            "active_slots",
            "job_attempts",
            "jobs",
            "pc_commands",
            "schedule_occurrences",
            "schedules",
            "workflow_runs",
            "workflows",
        }
    ),
)
