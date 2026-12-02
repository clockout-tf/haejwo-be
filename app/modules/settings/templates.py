from __future__ import annotations

import hashlib
import re

from app.core.exceptions import AppError, require
from app.modules.settings.service import _template_response, template_by_id
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import MAX_FILE, ObjectStorage, lock_object

TEMPLATE_ASSETS = {
    "markdown": ("template.md", "text/markdown"),
    "docx": (
        "template.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
}


def register_template(
    u: UnitOfWork,
    template_key: str,
    version: int,
    schema: dict,
    *,
    markdown_data: bytes | None = None,
    docx_data: bytes | None = None,
    storage: ObjectStorage | None = None,
) -> dict:
    """Register an immutable public version and its verified source assets."""

    def text(value, maximum):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= maximum

    require(
        isinstance(template_key, str)
        and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", template_key))
        and type(version) is int
        and 1 <= version <= 2147483647,
        "VALIDATION_ERROR",
        422,
    )
    require(
        isinstance(schema, dict)
        and set(schema) == {"title", "sections"}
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
    lock_object(u, "template:" + template_key)
    versions = u.rows(
        "report_templates", template_key=template_key, owner_id=None, lock=True
    )
    existing = next((row for row in versions if row["version"] == version), None)
    if existing:
        require(existing["schema"] == schema, "IDEMPOTENCY_CONFLICT", 409)
        if assets_supplied:
            existing_assets = {
                row["asset_role"]: row
                for row in u.rows("report_template_assets", template_id=existing["id"])
            }
            require(
                set(existing_assets) == set(TEMPLATE_ASSETS),
                "IDEMPOTENCY_CONFLICT",
                409,
                "기존 양식 버전에는 원본 파일을 추가하거나 변경할 수 없습니다.",
            )
            for role, data in (
                ("markdown", markdown_data),
                ("docx", docx_data),
            ):
                filename, media_type = TEMPLATE_ASSETS[role]
                key = _template_asset_key(template_key, version, filename)
                asset = existing_assets[role]
                sha256 = hashlib.sha256(data).hexdigest()
                require(
                    asset["object_key"] == key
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
        return _template_response(existing)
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

    row = u.add(
        "report_templates",
        template_key=template_key,
        owner_id=None,
        version=version,
        schema=schema,
        enabled=True,
    )
    for asset in asset_values:
        u.add("report_template_assets", template_id=row["id"], **asset)
    return _template_response(row)


def _template_asset_key(template_key: str, version: int, filename: str) -> str:
    return f"system/templates/{template_key}/v{version}/{filename}"


def _read_verified_template_asset(
    storage: ObjectStorage, object_key: str, expected_sha256: str, expected_size: int
) -> bytes:
    data = storage.read_if_exists(object_key)
    require(data is not None, "INVALID_STATE", 409)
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
    return _read_verified_template_asset(
        storage, asset["object_key"], asset["sha256"], asset["size_bytes"]
    )
