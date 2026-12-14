"""개인 양식 원본 확인과 버전 확정."""

import json
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from app.core.contracts import page
from app.core.exceptions import AppError, require
from app.modules.settings.service import _template_response
from app.modules.settings.template_assets import (
    TEMPLATE_ASSETS,
    has_personal_template_originals,
)
from app.modules.settings.templates import validate_template_registration
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import (
    MAX_QUOTA,
    ObjectStorage,
    PreparedObject,
    create_ref,
    lock_object,
    prepare_object,
    sha,
    usage,
)


@dataclass(frozen=True)
class VerifiedPersonalTemplate:
    schema: dict[str, Any]
    contents: tuple[bytes, bytes]
    prepared: tuple[PreparedObject, PreparedObject]


def _personal_template_response(u: UnitOfWork, row: dict[str, Any]) -> dict[str, Any]:
    return {
        **_template_response(row),
        "enabled": row["enabled"] and has_personal_template_originals(u, row),
    }


def check_personal_template_capacity(u: UnitOfWork, owner_id: str, size: int) -> None:
    used = usage(u, owner_id)
    require(
        used["used_bytes"] + used["reserved_bytes"] + size <= MAX_QUOTA,
        "STORAGE_QUOTA_EXCEEDED",
        413,
    )


def owned_personal_template(
    u: UnitOfWork, owner_id: str, template_id: str, *, lock: bool = False
) -> dict[str, Any]:
    """소유자의 개인 버전만 조회한다."""
    return u.owner("report_templates", template_id, owner_id, lock=lock)


def verify_personal_template(
    storage: ObjectStorage, metadata: str, markdown: bytes, docx: bytes
) -> VerifiedPersonalTemplate:
    """DB 트랜잭션 밖에서 양식 구조와 원본을 검증한다."""
    try:
        schema = json.loads(metadata)
    except TypeError, ValueError:
        raise AppError("VALIDATION_ERROR", 422, "양식 정의를 확인하세요.") from None
    validate_template_registration(
        "personal", 1, schema, markdown_data=markdown, docx_data=docx, storage=storage
    )
    return VerifiedPersonalTemplate(
        schema,
        (markdown, docx),
        (prepare_object(storage, markdown), prepare_object(storage, docx)),
    )


def register_personal_template(
    u: UnitOfWork,
    owner_id: str,
    storage: ObjectStorage,
    verified: VerifiedPersonalTemplate,
    *,
    previous_id: str | None = None,
) -> dict[str, Any]:
    """양식 버전, 원본 참조와 용량을 한 트랜잭션에서 확정한다."""
    u.lock_users(owner_id)
    if previous_id:
        previous = owned_personal_template(u, owner_id, previous_id, lock=True)
        template_key = previous["template_key"]
    else:
        template_key = "personal_" + uuid4().hex
    lock_object(u, f"personal-template:{owner_id}:{template_key}")
    versions = u.rows(
        "report_templates", owner_id=owner_id, template_key=template_key, lock=True
    )
    version = max((row["version"] for row in versions), default=0) + 1
    template = u.add(
        "report_templates",
        owner_id=owner_id,
        source_template_id=previous_id,
        template_key=template_key,
        version=version,
        schema=verified.schema,
        enabled=True,
    )
    for role, data, prepared in zip(
        ("markdown", "docx"), verified.contents, verified.prepared, strict=True
    ):
        filename, media_type = TEMPLATE_ASSETS[role]
        ref = create_ref(
            u,
            storage,
            owner_id,
            "report_template",
            template["id"],
            filename,
            media_type,
            data,
            prepared=prepared,
        )
        u.add(
            "report_template_assets",
            template_id=template["id"],
            asset_role=role,
            file_ref_id=ref["id"],
            filename=filename,
            media_type=media_type,
            sha256=sha(data),
            size_bytes=len(data),
        )
    return _personal_template_response(u, template)


def list_personal_templates(
    u: UnitOfWork, owner_id: str, query: dict[str, Any]
) -> dict[str, Any]:
    """사용 중지된 버전을 포함해 본인 양식을 조회한다."""
    return page(
        [
            _personal_template_response(u, row)
            for row in u.rows("report_templates", owner_id=owner_id)
        ],
        query,
    )


def set_personal_template_enabled(
    u: UnitOfWork, owner_id: str, template_id: str, enabled: bool
) -> dict[str, Any]:
    row = owned_personal_template(u, owner_id, template_id, lock=True)
    if enabled:
        require_personal_template_originals(u, row)
    u.change("report_templates", {"id": row["id"]}, enabled=enabled)
    return _personal_template_response(u, u.get("report_templates", template_id))


def require_personal_template_originals(
    u: UnitOfWork, template: dict[str, Any]
) -> None:
    """활성화와 기존 활성화 요청 재전송에서 원본의 현재 상태를 검사한다."""
    require(
        has_personal_template_originals(u, template),
        "INVALID_STATE",
        409,
        "사용할 수 있는 양식 원본이 필요합니다.",
    )


def personal_template_response(
    u: UnitOfWork,
    owner_id: str,
    template_id: str,
    *,
    require_originals: bool = False,
) -> dict[str, Any]:
    row = owned_personal_template(u, owner_id, template_id)
    if require_originals:
        require_personal_template_originals(u, row)
    return _personal_template_response(u, row)
