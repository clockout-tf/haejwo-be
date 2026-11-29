"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "document",
    frozenset(
        {
            "document_versions",
            "documents",
            "input_items",
        }
    ),
)
