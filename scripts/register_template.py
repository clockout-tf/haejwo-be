"""Explicit operator registration of an approved, immutable report template."""

import argparse
import json
from pathlib import Path

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.settings.service import register_template
from app.platform.database.store import UnitOfWork, create_engine


def main():
    parser = argparse.ArgumentParser(description=__doc__)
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
        with create_engine(config.database_url).begin() as conn:
            result = register_template(
                UnitOfWork(conn), data["template_key"], data["version"], data["schema"]
            )
    except ValueError, AppError:
        parser.error("Invalid definition, conflicting version or unapproved format")
    print(
        json.dumps(
            {k: result[k] for k in ("id", "template_key", "version")},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
