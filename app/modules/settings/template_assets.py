"""Pin and verify the originals used for new report generation and output."""

from typing import NamedTuple

from app.core.exceptions import AppError, require
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import (
    ObjectStorage,
    file_ref_record,
    owned_file_ref,
    ref_snapshot,
    sha,
)

TEMPLATE_ASSETS = {
    "markdown": ("template.md", "text/markdown"),
    "docx": (
        "template.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
}


class TemplateAsset(NamedTuple):
    role: str
    object_key: str
    sha256: str
    size_bytes: int


def template_by_id(u: UnitOfWork, template_id: str, owner_id: str) -> dict:
    """사용자가 접근할 수 있는 공용 또는 본인 양식을 조회한다."""
    template = u.one("report_templates", id=template_id)
    require(
        template is not None and template["owner_id"] in {None, owner_id},
        "RESOURCE_NOT_FOUND",
        404,
    )
    return template


def template_assets_for_file_ref(u: UnitOfWork, file_ref_id: str) -> list[dict]:
    """만료된 개인 파일 참조를 사용하는 양식 원본을 반환한다."""
    return u.rows("report_template_assets", file_ref_id=file_ref_id, live=False)


def has_personal_template_originals(u: UnitOfWork, template: dict) -> bool:
    """개인 양식의 두 원본 참조가 현재 사용 가능한지 확인한다."""
    assets = u.rows("report_template_assets", template_id=template["id"])
    if (
        len(assets) != len(TEMPLATE_ASSETS)
        or {asset["asset_role"] for asset in assets} != TEMPLATE_ASSETS.keys()
    ):
        return False
    checked_at = max(u.timestamp, u.clock())
    for asset in assets:
        if not asset["file_ref_id"]:
            return False
        ref = file_ref_record(u, asset["file_ref_id"], live=False)
        if (
            ref is None
            or ref["access_state"] != "active"
            or ref["expires_at"] <= checked_at
        ):
            return False
        try:
            _asset_snapshot(u, template, asset, template["owner_id"])
        except AppError as error:
            if error.info["code"] not in {
                "RESOURCE_NOT_FOUND",
                "INVALID_STATE",
                "INVALID_CONTENT",
            }:
                raise
            return False
    return True


def disable_personal_templates_for_file_ref(u: UnitOfWork, file_ref_id: str) -> None:
    """접근이 차단된 원본을 사용하는 개인 양식의 신규 사용을 중지한다."""
    for asset in template_assets_for_file_ref(u, file_ref_id):
        template = u.one("report_templates", id=asset["template_id"], lock=True)
        if template and template["owner_id"] and template["enabled"]:
            u.change("report_templates", {"id": template["id"]}, enabled=False)
            u.bump(template["owner_id"])


def template_asset_snapshot(
    u: UnitOfWork,
    template_id: str | None,
    owner_id: str,
    *,
    role: str | None = None,
) -> tuple[TemplateAsset, ...]:
    """Read an owned or public template's fixed source references."""
    if template_id is None:
        return ()
    template = template_by_id(u, template_id, owner_id)
    return tuple(
        sorted(
            _asset_snapshot(u, template, row, owner_id)
            for row in u.rows("report_template_assets", template_id=template_id)
            if role is None or row["asset_role"] == role
        )
    )


def _asset_snapshot(
    u: UnitOfWork, template: dict, asset: dict, owner_id: str
) -> TemplateAsset:
    object_key = asset["object_key"]
    if template["owner_id"] is not None:
        require(
            object_key is None and asset["file_ref_id"] is not None,
            "INVALID_STATE",
            409,
        )
    else:
        require(
            object_key is not None and asset["file_ref_id"] is None,
            "INVALID_STATE",
            409,
        )
    if asset["file_ref_id"] is not None:
        require(template["owner_id"] == owner_id, "RESOURCE_NOT_FOUND", 404)
        ref = owned_file_ref(u, asset["file_ref_id"], owner_id)
        require(
            ref["kind"] == "report_template" and ref["resource_id"] == template["id"],
            "INVALID_STATE",
            409,
        )
        _, _, _, object_key, digest, size = ref_snapshot(u, ref)
        require(
            digest == asset["sha256"] and size == asset["size_bytes"],
            "INVALID_CONTENT",
            422,
        )
    require(object_key is not None, "INVALID_STATE", 409)
    return TemplateAsset(
        asset["asset_role"], object_key, asset["sha256"], asset["size_bytes"]
    )


def verify_template_assets(
    storage: ObjectStorage, assets: tuple[TemplateAsset, ...]
) -> dict[str, bytes]:
    """Return the exact verified originals to avoid reopening mutable storage."""
    require(
        {asset.role for asset in assets} == TEMPLATE_ASSETS.keys()
        and len(assets) == len(TEMPLATE_ASSETS),
        "INVALID_STATE",
        409,
        "검증된 보고서 양식 원본 두 개가 필요합니다.",
    )
    originals = {}
    for asset in assets:
        data = storage.read_if_exists(asset.object_key)
        require(data is not None, "INVALID_STATE", 409, "양식 원본을 찾을 수 없습니다.")
        require(
            len(data) == asset.size_bytes and sha(data) == asset.sha256,
            "INVALID_CONTENT",
            422,
            "양식 원본의 크기 또는 해시가 일치하지 않습니다.",
        )

        originals[asset.role] = data
    return originals
