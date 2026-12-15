from __future__ import annotations

import hashlib
import re

from app.core.exceptions import AppError, require
from app.modules.settings.service import (
    _template_response,
    public_template_schema,
)
from app.modules.settings.template_assets import (
    TEMPLATE_ASSETS,
    template_asset_snapshot,
    template_by_id,
)
from app.modules.settings.template_definition import (
    template_writing_guide,
    validate_template_definition,
)
from app.platform.database.scope_metadata import template_fields
from app.platform.database.store import UnitOfWork
from app.platform.docx_output import DOCX_MAPPING, open_docx, parse_mapping
from app.platform.storage.files import MAX_FILE, ObjectStorage, lock_object


def validate_template_identity(template_key: str, version: int) -> None:
    """Validate the scope-independent version identifier."""
    require(
        isinstance(template_key, str)
        and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", template_key))
        and type(version) is int
        and 1 <= version <= 2147483647,
        "VALIDATION_ERROR",
        422,
    )


def validate_template_registration(
    template_key: str,
    version: int,
    schema: dict,
    *,
    markdown_data: bytes | None = None,
    docx_data: bytes | None = None,
    storage: ObjectStorage | None = None,
) -> bool:
    """Validate the definition and originals used by public and personal templates."""

    def text(value, maximum):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= maximum

    validate_template_identity(template_key, version)
    require(
        isinstance(schema, dict)
        and set(public_template_schema(schema)) == {"title", "sections"}
        and text(schema["title"], 200)
        and isinstance(schema["sections"], list)
        and 1 <= len(schema["sections"]) <= 100,
        "VALIDATION_ERROR",
        422,
    )
    assets_supplied = markdown_data is not None or docx_data is not None
    if (markdown_data is None) != (docx_data is None):
        raise AppError(
            "VALIDATION_ERROR",
            422,
            "새 양식 버전에는 MD와 DOCX 원본을 모두 제공해야 합니다.",
        )
    if assets_supplied:
        if storage is None:
            raise AppError("INTEGRATION_UNAVAILABLE", 503)
        if not isinstance(markdown_data, bytes) or not isinstance(docx_data, bytes):
            raise AppError("VALIDATION_ERROR", 422)
        if any(not data or len(data) > MAX_FILE for data in (markdown_data, docx_data)):
            raise AppError("VALIDATION_ERROR", 422, "양식 원본 파일 크기를 확인하세요.")
    section_ids = []
    for section in schema["sections"]:
        if isinstance(section, str):
            identifier = section
        else:
            require(
                isinstance(section, dict)
                and set(section) == {"id", "title"}
                and text(section["title"], 200),
                "VALIDATION_ERROR",
                422,
            )
            identifier = section["id"]
        require(
            text(identifier, 128) and identifier not in section_ids,
            "VALIDATION_ERROR",
            422,
        )
        section_ids.append(identifier)
    validate_template_definition(schema, set(section_ids))
    if docx_data is not None:
        template_writing_guide(markdown_data)
        parse_mapping(open_docx(docx_data), schema.get(DOCX_MAPPING), set(section_ids))
    return assets_supplied


def register_template(
    u: UnitOfWork,
    template_key: str,
    version: int,
    schema: dict,
    *,
    markdown_data: bytes | None = None,
    docx_data: bytes | None = None,
    storage: ObjectStorage | None = None,
    preserve_catalog_newer_version: bool = False,
) -> dict:
    """Register an exact version; only catalog seeding may preserve a newer one."""
    assets_supplied = validate_template_registration(
        template_key,
        version,
        schema,
        markdown_data=markdown_data,
        docx_data=docx_data,
        storage=storage,
    )
    lock_object(u, "template:" + template_key)
    versions = u.rows(
        "report_templates",
        template_key=template_key,
        owner_id=None,
        owner_company_id=None,
        lock=True,
    )
    latest = max(versions, key=lambda row: row["version"]) if versions else None
    existing = next((row for row in versions if row["version"] == version), None)
    if existing:
        require(
            existing["schema"] == schema,
            "IDEMPOTENCY_CONFLICT",
            409,
        )
        if assets_supplied:
            existing_assets = {
                row["asset_role"]: row
                for row in u.rows("report_template_assets", template_id=existing["id"])
            }
            if not existing_assets:
                asset_values = _verified_template_asset_values(
                    u,
                    storage,
                    template_key,
                    version,
                    markdown_data,
                    docx_data,
                )
                _insert_template_assets(u, existing["id"], asset_values)
            else:
                require(
                    set(existing_assets) == set(TEMPLATE_ASSETS),
                    "IDEMPOTENCY_CONFLICT",
                    409,
                    "원본 연결이 불완전한 양식 버전은 다시 등록할 수 없습니다.",
                )
                _verify_attached_template_assets(
                    existing_assets,
                    template_key,
                    version,
                    markdown_data,
                    docx_data,
                    storage,
                )
        if preserve_catalog_newer_version and latest and latest["version"] > version:
            _verify_existing_template_version(u, storage, latest)
        return _template_response(existing)
    if latest and latest["version"] > version:
        _verify_existing_template_version(u, storage, latest)
        require(
            preserve_catalog_newer_version,
            "INVALID_STATE",
            409,
            "요청한 버전보다 상위 버전이 이미 등록되어 있습니다.",
        )
        return _template_response(latest)
    require(
        assets_supplied,
        "VALIDATION_ERROR",
        422,
        "새 양식 버전에는 MD와 DOCX 원본을 모두 제공해야 합니다.",
    )
    require(
        not versions or version > max(row["version"] for row in versions),
        "INVALID_STATE",
        409,
    )

    asset_values = _verified_template_asset_values(
        u, storage, template_key, version, markdown_data, docx_data
    )

    row = u.add(
        "report_templates",
        template_key=template_key,
        owner_id=None,
        version=version,
        schema=schema,
        enabled=True,
    )
    _insert_template_assets(u, row["id"], asset_values)
    return _template_response(row)


def _verify_existing_template_version(
    u: UnitOfWork, storage: ObjectStorage | None, template: dict
) -> None:
    fields = template_fields(template["schema"])
    require(
        template["definition_format"] == fields["definition_format"]
        and template["catalog_visibility"] == fields["catalog_visibility"]
        and template["definition_digest"] == fields["definition_digest"]
        and storage is not None,
        "IDEMPOTENCY_CONFLICT",
        409,
    )
    assets = {
        row["asset_role"]: row
        for row in u.rows("report_template_assets", template_id=template["id"])
    }
    require(
        set(assets) == set(TEMPLATE_ASSETS),
        "IDEMPOTENCY_CONFLICT",
        409,
        "상위 버전에 승인된 MD와 DOCX 원본이 없습니다.",
    )
    content = {}
    for role, (filename, media_type) in TEMPLATE_ASSETS.items():
        asset = assets[role]
        require(
            asset["filename"] == filename
            and asset["media_type"] == media_type
            and asset["object_key"]
            == _template_asset_key(
                template["template_key"], template["version"], filename
            ),
            "IDEMPOTENCY_CONFLICT",
            409,
        )
        data = _read_verified_template_asset(
            storage, asset["object_key"], asset["sha256"], asset["size_bytes"]
        )
        content[role] = data
    validate_template_registration(
        template["template_key"],
        template["version"],
        template["schema"],
        markdown_data=content["markdown"],
        docx_data=content["docx"],
        storage=storage,
    )


def _verified_template_asset_values(
    u: UnitOfWork,
    storage: ObjectStorage,
    template_key: str,
    version: int,
    markdown_data: bytes,
    docx_data: bytes,
) -> list[dict]:
    asset_values = []
    for role, data in (("markdown", markdown_data), ("docx", docx_data)):
        filename, media_type = TEMPLATE_ASSETS[role]
        key = _template_asset_key(template_key, version, filename)
        require(
            u.one("report_template_assets", object_key=key) is None,
            "IDEMPOTENCY_CONFLICT",
            409,
        )
        sha256 = hashlib.sha256(data).hexdigest()
        stored = _ensure_template_asset(storage, key, data)
        require(
            len(stored) == len(data) and hashlib.sha256(stored).hexdigest() == sha256,
            "INVALID_STATE",
            409,
        )
        asset_values.append(
            {
                "asset_role": role,
                "object_key": key,
                "filename": filename,
                "media_type": media_type,
                "sha256": sha256,
                "size_bytes": len(data),
            }
        )
    return asset_values


def _verify_attached_template_assets(
    assets: dict[str, dict],
    template_key: str,
    version: int,
    markdown_data: bytes,
    docx_data: bytes,
    storage: ObjectStorage,
) -> None:
    for role, data in (("markdown", markdown_data), ("docx", docx_data)):
        filename, media_type = TEMPLATE_ASSETS[role]
        asset = assets[role]
        sha256 = hashlib.sha256(data).hexdigest()
        require(
            asset["object_key"] == _template_asset_key(template_key, version, filename)
            and asset["filename"] == filename
            and asset["media_type"] == media_type
            and asset["sha256"] == sha256
            and asset["size_bytes"] == len(data),
            "IDEMPOTENCY_CONFLICT",
            409,
        )
        stored = _read_verified_template_asset(
            storage, asset["object_key"], asset["sha256"], asset["size_bytes"]
        )
        require(stored == data, "IDEMPOTENCY_CONFLICT", 409)


def _insert_template_assets(
    u: UnitOfWork, template_id: str, asset_values: list[dict]
) -> None:
    for asset in asset_values:
        u.add("report_template_assets", template_id=template_id, **asset)


def _template_asset_key(template_key: str, version: int, filename: str) -> str:
    return f"system/templates/{template_key}/v{version}/{filename}"


def _read_verified_template_asset(
    storage: ObjectStorage, object_key: str, expected_sha256: str, expected_size: int
) -> bytes:
    data = storage.read_if_exists(object_key)
    if data is None:
        raise AppError("INVALID_STATE", 409)
    require(
        len(data) == expected_size
        and hashlib.sha256(data).hexdigest() == expected_sha256,
        "INVALID_STATE",
        409,
        "양식 원본 파일의 크기 또는 해시가 일치하지 않습니다.",
    )
    return data


def _ensure_template_asset(
    storage: ObjectStorage, object_key: str, expected_data: bytes
) -> bytes:
    created = storage.put_if_absent(object_key, expected_data)
    stored = storage.read_if_exists(object_key)
    if stored is None:
        if not created:
            raise AppError(
                "IDEMPOTENCY_CONFLICT",
                409,
                "양식 원본 경로의 조건부 등록이 경합에서 완료되지 않았습니다.",
            )
        raise AppError("INTEGRATION_UNAVAILABLE", 503)
    require(
        stored == expected_data,
        "IDEMPOTENCY_CONFLICT",
        409,
        "같은 양식 원본 경로에 다른 내용이 이미 등록되어 있습니다.",
    )
    return stored


def read_template_asset(
    u: UnitOfWork,
    template_id: str,
    owner_id: str,
    asset_role: str,
    storage: ObjectStorage,
) -> bytes:
    """Return one owner-authorized, size-and-hash-verified template asset."""
    require(asset_role in TEMPLATE_ASSETS, "VALIDATION_ERROR", 422)
    template_by_id(u, template_id, owner_id)
    asset = u.one(
        "report_template_assets", template_id=template_id, asset_role=asset_role
    )
    require(asset is not None, "INVALID_STATE", 409)
    filename, media_type = TEMPLATE_ASSETS[asset_role]
    require(
        asset["filename"] == filename and asset["media_type"] == media_type,
        "INVALID_STATE",
        409,
    )
    (snapshot,) = template_asset_snapshot(u, template_id, owner_id, role=asset_role)
    return _read_verified_template_asset(
        storage, snapshot.object_key, snapshot.sha256, snapshot.size_bytes
    )


def cleanup_unlinked_template_asset(
    u: UnitOfWork,
    template_key: str,
    version: int,
    schema: dict,
    asset_role: str,
    expected_data: bytes,
    storage: ObjectStorage,
    *,
    confirmed: bool,
) -> bool:
    """Delete one explicitly confirmed, exact-byte object with no DB reference."""
    require(
        isinstance(template_key, str)
        and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", template_key))
        and type(version) is int
        and 1 <= version <= 2147483647
        and isinstance(schema, dict)
        and asset_role in TEMPLATE_ASSETS
        and isinstance(expected_data, bytes)
        and 0 < len(expected_data) <= MAX_FILE,
        "VALIDATION_ERROR",
        422,
    )
    require(confirmed is True, "VALIDATION_ERROR", 422)
    lock_object(u, "template:" + template_key)
    version_row = u.one(
        "report_templates",
        template_key=template_key,
        owner_id=None,
        owner_company_id=None,
        version=version,
        lock=True,
    )
    if version_row:
        require(
            public_template_schema(version_row["schema"])
            == public_template_schema(schema),
            "IDEMPOTENCY_CONFLICT",
            409,
        )
        require(
            not u.rows("report_template_assets", template_id=version_row["id"]),
            "IDEMPOTENCY_CONFLICT",
            409,
            "연결된 양식 버전의 원본은 정리할 수 없습니다.",
        )
    filename, _ = TEMPLATE_ASSETS[asset_role]
    key = _template_asset_key(template_key, version, filename)
    require(
        u.one("report_template_assets", object_key=key) is None,
        "IDEMPOTENCY_CONFLICT",
        409,
        "등록된 양식 자산은 정리할 수 없습니다.",
    )
    stored = storage.read_if_exists(key)
    if stored is None:
        return False
    expected_sha256 = hashlib.sha256(expected_data).hexdigest()
    require(
        len(stored) == len(expected_data)
        and hashlib.sha256(stored).hexdigest() == expected_sha256
        and stored == expected_data,
        "IDEMPOTENCY_CONFLICT",
        409,
        "객체 키 또는 원본 바이트가 확인한 값과 다릅니다.",
    )
    storage.delete(key)
    return True
