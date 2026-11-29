"""Owned tables eligible for lifecycle maintenance."""

from app.platform.database.retention import RetentionOwner

RETENTION = RetentionOwner(
    "transcription",
    frozenset(
        {
            "audio_chunks",
            "dictionaries",
            "dictionary_versions",
            "recordings",
            "transcripts",
        }
    ),
)
