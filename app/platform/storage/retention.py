"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "storage",
    frozenset(
        {
            "company_storage_usage",
            "file_blobs",
            "file_refs",
            "pending_object_deletions",
            "resource_grants",
            "storage_usage",
            "upload_reservations",
        }
    ),
)
