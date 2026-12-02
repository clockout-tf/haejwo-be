"""Register an approved public report template version and its MD/DOCX assets."""

import argparse
import json
from pathlib import Path

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.settings.templates import register_template
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import (
    MAX_FILE,
    LocalStorage,
    ObjectStorage,
    S3Storage,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.epilog = (
        "Without --markdown/--docx, only an identical existing version may be "
        "re-registered. New versions require both approved assets."
    )
    parser.add_argument(
        "definition", type=Path, help="JSON containing template_key, version, schema"
    )
    parser.add_argument(
        "--apply-approved",
        action="store_true",
        required=True,
        help=(
            "Confirm that the supplied definition has been approved by the "
            "product owner"
        ),
    )
    parser.add_argument(
        "--markdown",
        type=Path,
        help="Approved Markdown authoring guide; both this and --docx are required for new versions",
    )
    parser.add_argument(
        "--docx",
        type=Path,
        help="Approved DOCX output template; both this and --markdown are required for new versions",
    )
    args = parser.parse_args()
    config = Config()
    config.validate_runtime()
    if args.definition.stat().st_size > 131072:
        parser.error("Template definition exceeds 128 KiB")
    try:
        data = json.loads(args.definition.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data) != {
            "template_key",
            "version",
            "schema",
        }:
            parser.error("Expected template_key, version, schema")
        if (args.markdown is None) != (args.docx is None):
            parser.error("Supply both --markdown and --docx")
        markdown_data = _read_asset(parser, args.markdown) if args.markdown else None
        docx_data = _read_asset(parser, args.docx) if args.docx else None
        storage = _storage(config) if markdown_data is not None else None
        with create_engine(config.database_url).begin() as conn:
            result = register_template(
                UnitOfWork(conn),
                data["template_key"],
                data["version"],
                data["schema"],
                markdown_data=markdown_data,
                docx_data=docx_data,
                storage=storage,
            )
    except OSError, ValueError, AppError:
        parser.error("Invalid definition, conflicting version or unapproved format")
    print(
        json.dumps(
            {k: result[k] for k in ("id", "template_key", "version")},
            ensure_ascii=False,
        )
    )


def _read_asset(parser: argparse.ArgumentParser, path: Path | None) -> bytes | None:
    if path is None:
        return None
    size = path.stat().st_size
    if not 0 < size <= MAX_FILE:
        parser.error("Template asset must be between 1 byte and 50,000,000 bytes")
    return path.read_bytes()


def _storage(config: Config) -> ObjectStorage:
    if config.use_test_adapters or config.local_integration_key:
        return LocalStorage(config.storage_dir)
    if not config.s3_bucket or not config.kms_key_id:
        raise AppError("INTEGRATION_UNAVAILABLE", 503)
    return S3Storage(config.s3_bucket, config.kms_key_id, config.aws_region)


if __name__ == "__main__":
    main()
