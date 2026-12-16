"""Structured document formats agreed by input and report generation."""

from pathlib import PurePath

from app.core.exceptions import require

STRUCTURED_MEDIA = {
    "csv": {"text/csv", "application/csv"},
    "json": {"application/json"},
    "jsonl": {"application/x-ndjson", "application/ndjson", "application/jsonl"},
}


def input_format(filename: str, media_type: str) -> str:
    suffix = PurePath(filename).suffix.casefold().removeprefix(".")
    media = media_type.split(";", 1)[0].strip().casefold()
    require(
        suffix in STRUCTURED_MEDIA
        and media in STRUCTURED_MEDIA[suffix] | {"application/octet-stream"},
        "UNSUPPORTED_FORMAT",
        422,
    )
    return suffix
