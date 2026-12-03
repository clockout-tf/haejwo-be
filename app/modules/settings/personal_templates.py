"""개인 양식의 원본 확인과 버전 확정을 분리한다."""

from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from app.core.exceptions import AppError, require
from app.modules.settings.service import _template_response
from app.modules.settings.template_assets import TEMPLATE_ASSETS
from app.modules.settings.templates import (
    validate_template_identity,
    validate_template_registration,
)
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import (
    ObjectStorage,
    PreparedObject,
    clear_staged_object,
    create_ref,
    lock_object,
    prepare_object,
    sha,
    upload_reservation,
)


@dataclass(frozen=True)
class VerifiedPersonalTemplate:
    uploads: tuple[dict[str, Any], ...]
    schema: dict[str, Any]
    contents: tuple[bytes, ...]
    prepared: tuple[PreparedObject, ...]


def personal_template_uploads(
    u: UnitOfWork, owner_id: str, body: dict[str, Any], *, lock: bool = False
) -> tuple[dict[str, Any], ...]:
    """소유자의 서로 다른 양식 업로드 두 건을 확인한다."""
    ids = (body["markdown_upload_id"], body["docx_upload_id"])
    require(len(set(ids)) == 2, "VALIDATION_ERROR", 422)
    rows = {
        upload_id: upload_reservation(u, upload_id, owner_id, lock=lock)
        for upload_id in sorted(ids)
    }
    uploads = tuple(rows[upload_id] for upload_id in ids)
    require(
        all(
            row["purpose"] == "template"
            and row["status"] == "staged"
            and row["staged_object_key"]
            and row["sha256"]
            and row["actual_bytes"] == row["declared_bytes"]
            for row in uploads
        ),
        "INVALID_STATE",
        409,
    )
    return uploads


def verify_personal_template_uploads(
    storage: ObjectStorage, uploads: tuple[dict[str, Any], ...], schema: dict[str, Any]
) -> VerifiedPersonalTemplate:
    """트랜잭션 밖에서 원본 바이트, 구조, 해시를 검증하고 파일을 준비한다."""
    contents = []
    for upload in uploads:
        try:
            data = storage.read(upload["staged_object_key"])
        except FileNotFoundError:
            raise AppError(
                "INVALID_CONTENT", 422, "양식 원본을 찾을 수 없습니다."
            ) from None
        require(
            len(data) == upload["actual_bytes"] == upload["declared_bytes"]
            and sha(data) == upload["sha256"],
            "INVALID_CONTENT",
            422,
        )
        contents.append(data)
    markdown, docx = contents
    validate_template_registration(
        "personal", 1, schema, markdown_data=markdown, docx_data=docx, storage=storage
    )
    prepared = tuple(prepare_object(storage, data) for data in contents)
    return VerifiedPersonalTemplate(
        uploads, deepcopy(schema), tuple(contents), prepared
    )


def register_personal_template(
    u: UnitOfWork,
    owner_id: str,
    template_key: str,
    version: int,
    schema: dict[str, Any],
    body: dict[str, Any],
    storage: ObjectStorage,
    *,
    verified: VerifiedPersonalTemplate,
) -> dict[str, Any]:
    """양식, 원본 파일 참조와 용량을 같은 트랜잭션에서 확정한다."""
    validate_template_identity(template_key, version)
    u.lock_users(owner_id)
    uploads = personal_template_uploads(u, owner_id, body, lock=True)
    require(
        uploads == verified.uploads and schema == verified.schema,
        "INVALID_STATE",
        409,
        "검증 중 양식 또는 업로드가 변경되었습니다.",
    )
    lock_object(u, f"personal-template:{owner_id}:{template_key}")
    versions = u.rows(
        "report_templates", owner_id=owner_id, template_key=template_key, lock=True
    )
    require(
        not versions or version > max(row["version"] for row in versions),
        "INVALID_STATE",
        409,
    )
    template = u.add(
        "report_templates",
        owner_id=owner_id,
        template_key=template_key,
        version=version,
        schema=schema,
        enabled=True,
    )
    for role, upload, data, prepared in zip(
        ("markdown", "docx"), uploads, verified.contents, verified.prepared, strict=True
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
            reservation=upload,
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
        clear_staged_object(u, storage, upload)
    return _template_response(template)
