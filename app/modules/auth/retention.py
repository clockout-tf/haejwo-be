"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "auth",
    frozenset(
        {
            "credential_revocations",
            "integrations",
            "org_memberships",
            "organizations",
            "sessions",
            "service_operator_grants",
            "users",
        }
    ),
)
