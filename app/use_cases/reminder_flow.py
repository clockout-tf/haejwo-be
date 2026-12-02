"""Reminder preferences combine reminder records and review assignment access."""

from app.bootstrap import Runtime
from app.modules import lifecycle, reminder, review
from app.platform.database.store import UnitOfWork


def tick(u: UnitOfWork) -> None:
    reminder.tick(u, lifecycle.backup_retention_state)


def get_preference(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    assigned = review.can_review_workflow(u, p["workflow_id"], a)
    return reminder.preference(u, a, p["workflow_id"], reviewer_assigned=assigned)


def update_preference(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    assigned = review.can_review_workflow(u, p["workflow_id"], a)
    return reminder.set_preference(
        u, a, p["workflow_id"], b["interval_min"], reviewer_assigned=assigned
    )


OPERATIONS = {
    "getWorkflowNotificationPreference": get_preference,
    "updateWorkflowNotificationPreference": update_preference,
}
