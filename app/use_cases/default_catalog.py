"""Install missing approved templates and verify existing catalog versions."""

import json
import logging
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.contracts import SCHEMAS, digest, validate
from app.core.exceptions import require
from app.core.template_payload import approved_template_definition_payload
from app.modules.report.public_print_layout import (
    PUBLIC_LAYOUT_SOURCE_HASHES,
)
from app.modules.settings import public_template_responses
from app.modules.settings.templates import register_template
from app.platform.database.store import UnitOfWork
from app.use_cases.catalog_contract import (
    CURRENT_PUBLIC_CATALOG_VERSION,
    PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION,
    catalog_manifest_supports_template,
)
from app.use_cases.native_definition import APPROVED_VERSIONS
from app.use_cases.public_flow_templates import register_catalog_default

if TYPE_CHECKING:
    from app.bootstrap import Runtime

_PUBLIC_DIRECTORY = (
    Path(__file__).resolve().parents[1] / "data" / "default_catalog" / "public"
)
_NATIVE_DIRECTORY = (
    Path(__file__).resolve().parents[2] / "docs" / "approved_report_templates"
)
_NATIVE_FILES = {
    "weekly_report": "01_weekly_report",
    "periodic_report": "02_periodic_report",
    "meeting_minutes": "03_meeting_minutes",
    "expense_approval": "04_expense_approval",
}
_PUBLIC_MANIFEST_SHA256 = PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION[
    CURRENT_PUBLIC_CATALOG_VERSION
]


def _read_public_catalog() -> tuple[str, list[tuple[dict, Path, int, str, str]]]:
    manifest_bytes = (_PUBLIC_DIRECTORY / "catalog.json").read_bytes()
    manifest_sha256 = sha256(manifest_bytes).hexdigest()
    manifest = json.loads(manifest_bytes)
    rows = manifest.get("templates")
    require(
        manifest_sha256 == _PUBLIC_MANIFEST_SHA256
        and manifest.get("format_version") == 1
        and isinstance(rows, list)
        and {row.get("template_key") for row in rows}
        == set(PUBLIC_LAYOUT_SOURCE_HASHES)
        and len(rows) == len(PUBLIC_LAYOUT_SOURCE_HASHES),
        "INVALID_STATE",
        500,
    )
    templates = []
    for row in rows:
        key = row["template_key"]
        definition_path = _PUBLIC_DIRECTORY / row["definition_file"]
        source_path = _PUBLIC_DIRECTORY / row["source_file"]
        require(
            definition_path.parent == _PUBLIC_DIRECTORY
            and source_path.parent == _PUBLIC_DIRECTORY,
            "INVALID_STATE",
            500,
        )
        definition = json.loads(definition_path.read_text(encoding="utf-8"))
        require(
            definition["template_key"] == key
            and definition["catalog_visibility"] == row["catalog_visibility"]
            and definition["catalog_visibility"]
            == ("template_only" if key == "D04-03" else "official")
            and row["definition_sha256"]
            == digest(approved_template_definition_payload(definition))
            and row["source_sha256"] == PUBLIC_LAYOUT_SOURCE_HASHES[key]
            and type(row["version"]) is int
            and 0 < row["version"] <= CURRENT_PUBLIC_CATALOG_VERSION,
            "INVALID_STATE",
            500,
        )
        require(
            catalog_manifest_supports_template(manifest_sha256, key, row["version"]),
            "INVALID_STATE",
            500,
        )
        templates.append(
            (
                definition,
                source_path,
                row["version"],
                row["definition_sha256"],
                row["source_sha256"],
            )
        )
    return manifest_sha256, templates


def ensure_default_catalog(app: "Runtime") -> None:
    """Seed the four native and 30 approved public templates outside tests."""
    if app.config.app_env == "test" and not getattr(
        app.config, "install_default_catalog_in_test", False
    ):
        return

    manifest_sha256, public_templates = _read_public_catalog()
    for key, stem in _NATIVE_FILES.items():
        definition = json.loads(
            (_NATIVE_DIRECTORY / "definitions" / f"{key}.json").read_text(
                encoding="utf-8"
            )
        )
        version = APPROVED_VERSIONS[key]
        require(
            definition["template_key"] == key and definition["version"] == version,
            "INVALID_STATE",
            500,
        )
        with app.engine.begin() as connection:
            u = UnitOfWork(connection)
            register_template(
                u,
                key,
                version,
                definition["schema"],
                markdown_data=(_NATIVE_DIRECTORY / f"{stem}.md").read_bytes(),
                docx_data=(_NATIVE_DIRECTORY / f"{stem}.docx").read_bytes(),
                storage=app.storage,
                preserve_catalog_newer_version=True,
            )

    for (
        definition,
        source_path,
        version,
        definition_sha256,
        source_sha256,
    ) in public_templates:
        key = definition["template_key"]
        register_catalog_default(
            app,
            definition,
            source_path.read_bytes(),
            version=version,
            catalog_visibility=definition["catalog_visibility"],
            expected_definition_sha256=definition_sha256,
            expected_source_sha256=source_sha256,
            catalog_manifest_sha256=manifest_sha256,
        )


def prepare_dashboard_templates(app: "Runtime") -> None:
    """회원 API가 준비되기 전에 공용 양식의 변환 및 검증 캐시를 채운다."""
    try:
        with app.engine.connect() as connection:
            rows = UnitOfWork(connection).latest_enabled_public_templates()
        templates = public_template_responses(rows, enforce_catalog=True)
        validate(
            SCHEMAS["Dashboard"]["properties"]["templates"],
            templates,
            dashboard=True,
        )
    except Exception:
        # 선택적 준비 작업이 실패해도 실제 요청은 기존 조회와 계약 검증을 거친다.
        logging.getLogger("haejwo").warning(
            "Dashboard template warmup failed; retrying on demand"
        )
