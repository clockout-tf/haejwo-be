"""Common database retention: idempotency and minimum audit events."""

from datetime import timedelta

from app.platform.database.store import UnitOfWork


def record_minimum_audit(u: UnitOfWork, event_type: str, outcome: str) -> None:
    u.add(
        "minimum_audit_events",
        event_type=event_type,
        outcome=outcome,
        occurred_at=u.timestamp,
        expires_at=u.timestamp + timedelta(days=180),
    )


def expire_command_keys_and_audit(u: UnitOfWork) -> None:
    for row in u.rows("command_keys", live=False):
        if row["expires_at"] <= u.timestamp:
            u.remove(
                "command_keys",
                user_id=row["user_id"],
                scope=row["scope"],
                key=row["key"],
            )
    for row in u.rows("minimum_audit_events", live=False):
        if row["expires_at"] <= u.timestamp:
            u.remove("minimum_audit_events", id=row["id"])
