"""Register an approved public report template version and its MD/DOCX assets."""

import argparse
import json
from pathlib import Path

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.settings.templates import (
    cleanup_unlinked_template_asset,
    register_template,
)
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
    parser.add_argument(
        "--cleanup-unlinked",
        choices=("markdown", "docx"),
        help="Remove one exact, unlinked object after verifying its source bytes",
    )
    parser.add_argument(
        "--confirm-cleanup",
        action="store_true",
        help="Confirm removal of the exact unlinked object selected above",
    )
    parser.add_argument(
        "--flow-pdf", type=Path, help="Original PDF for a verified public flow"
    )
    parser.add_argument(
        "--catalog-policy", type=Path, help="Catalog policy and original PDF SHA-256"
    )
    parser.add_argument(
        "--flow-cases",
        type=Path,
        help="Independent product fixture cases for the public flow",
    )
    parser.add_argument(
        "--flow-version",
        type=int,
        default=1,
        help="Published version of a verified public flow (legacy default: v1)",
    )
    parser.add_argument(
        "--reference-layout",
        action="store_true",
        help="Use the reviewed layout for this verified source on this new flow version",
    )
    parser.add_argument(
        "--native-flow",
        action="store_true",
        help="Verify the approved native MD/DOCX and register the next flow version in the local test environment",
    )
    parser.add_argument(
        "--native-source-layout",
        action="store_true",
        help="Preserve approved native DOCX grids in a separate source-layout version; requires --native-flow",
    )
    parser.add_argument(
        "--native-source-version",
        type=int,
        help="Explicit new source-layout version; requires --native-source-layout",
    )
    args = parser.parse_args()
    if args.native_source_version is not None and not args.native_source_layout:
        parser.error("--native-source-version requires --native-source-layout")
    if args.native_source_layout and not args.native_flow:
        parser.error("--native-source-layout requires --native-flow")
    config = Config()
    config.validate_runtime()
    flow = bool(args.flow_pdf or args.catalog_policy or args.flow_cases)
    if args.reference_layout and not flow:
        parser.error("--reference-layout requires a verified public flow")
    definition_limit = 512 if flow else 128
    if args.definition.stat().st_size > definition_limit * 1024:
        parser.error(f"Template definition exceeds {definition_limit} KiB")
    try:
        data = json.loads(args.definition.read_text(encoding="utf-8"))
        if args.native_flow:
            if (
                flow
                or args.cleanup_unlinked
                or args.confirm_cleanup
                or not (args.markdown and args.docx)
            ):
                parser.error(
                    "--native-flow requires the approved --markdown and --docx"
                )
            if config.app_env != "test" or config.uses_real_ai:
                parser.error("--native-flow requires local test adapters")
            if not isinstance(data, dict) or set(data) != {
                "template_key",
                "version",
                "schema",
            }:
                parser.error("Expected template_key, version, schema")
            from app.bootstrap import Runtime
            from app.use_cases.native_flow_templates import register_native_flow

            runtime = Runtime(config)
            try:
                result = register_native_flow(
                    runtime,
                    data,
                    _read_asset(parser, args.markdown),
                    _read_asset(parser, args.docx),
                    source_layout=args.native_source_layout,
                    source_version=args.native_source_version,
                )
            finally:
                runtime.telemetry.shutdown()
                runtime.engine.dispose()
            print(
                json.dumps(
                    {key: result[key] for key in ("id", "template_key", "version")}
                )
            )
            return
        if flow:
            if not all((args.flow_pdf, args.catalog_policy, args.flow_cases)) or any(
                (args.markdown, args.docx, args.cleanup_unlinked, args.confirm_cleanup)
            ):
                parser.error(
                    "Supply --flow-pdf, --catalog-policy, and --flow-cases together"
                )
            from app.bootstrap import Runtime
            from app.use_cases.public_flow_templates import register_verified

            runtime = Runtime(config)
            try:
                result = register_verified(
                    runtime,
                    data,
                    _read_asset(parser, args.flow_pdf),
                    json.loads(args.catalog_policy.read_text()),
                    args.flow_cases,
                    version=args.flow_version,
                    reference_layout=args.reference_layout,
                )
            finally:
                runtime.telemetry.shutdown()
                runtime.engine.dispose()
            print(
                json.dumps(
                    {key: result[key] for key in ("id", "template_key", "version")},
                    ensure_ascii=False,
                )
            )
            return
        if not isinstance(data, dict) or set(data) != {
            "template_key",
            "version",
            "schema",
        }:
            parser.error("Expected template_key, version, schema")
        if args.cleanup_unlinked:
            if not args.confirm_cleanup:
                parser.error("Cleanup requires --confirm-cleanup")
            expected_path = (
                args.markdown if args.cleanup_unlinked == "markdown" else args.docx
            )
            other_path = (
                args.docx if args.cleanup_unlinked == "markdown" else args.markdown
            )
            if expected_path is None or other_path is not None:
                parser.error("Cleanup requires only the matching --markdown or --docx")
        else:
            if args.confirm_cleanup:
                parser.error("--confirm-cleanup requires --cleanup-unlinked")
            if (args.markdown is None) != (args.docx is None):
                parser.error("Supply both --markdown and --docx")
        markdown_data = _read_asset(parser, args.markdown)
        docx_data = _read_asset(parser, args.docx)
        storage = _storage(config) if markdown_data or docx_data else None
        with create_engine(config.database_url).begin() as conn:
            u = UnitOfWork(conn)
            if args.cleanup_unlinked:
                result = {
                    "deleted": cleanup_unlinked_template_asset(
                        u,
                        data["template_key"],
                        data["version"],
                        data["schema"],
                        args.cleanup_unlinked,
                        markdown_data or docx_data,
                        storage,
                        confirmed=args.confirm_cleanup,
                    ),
                    "template_key": data["template_key"],
                    "version": data["version"],
                    "asset_role": args.cleanup_unlinked,
                }
            else:
                result = register_template(
                    u,
                    data["template_key"],
                    data["version"],
                    data["schema"],
                    markdown_data=markdown_data,
                    docx_data=docx_data,
                    storage=storage,
                )
    except AppError as error:
        parser.error(f"Template operation failed ({error.info['code']})")
    except OSError, ValueError, KeyError, TypeError:
        parser.error("Invalid template definition or source file")
    if args.cleanup_unlinked:
        output = result
    else:
        output = {k: result[k] for k in ("id", "template_key", "version")}
    print(json.dumps(output, ensure_ascii=False))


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
