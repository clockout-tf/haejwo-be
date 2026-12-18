"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "review",
    frozenset(
        {
            "approval_files",
            "approvals",
            "review_assignments",
            "report_warning_acknowledgements",
            "review_request_outputs",
            "review_requests",
        }
    ),
)
