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

# Published exclusions in the v3 handoff catalog policy. A company or a user
# may have a separate template with the same key.
EXCLUDED_PUBLIC_TEMPLATES = frozenset(
    {"D01-01", "D01-03", "D02-01", "D04-06", "D12-01"}
)


def new_template_allowed(template: dict, *, enforce_catalog: bool) -> bool:
    return not (
        enforce_catalog
        and template["owner_id"] is None
        and template["owner_company_id"] is None
        and (
            template["template_key"] in EXCLUDED_PUBLIC_TEMPLATES
            or template.get("catalog_visibility") == "excluded"
        )
    )


class TemplateAsset(NamedTuple):
    role: str
    object_key: str
    sha256: str
    size_bytes: int


def template_by_id(
    u: UnitOfWork, template_id: str, owner_id: str, *, company_id: str | None = None
) -> dict:
    """사용자가 접근할 수 있는 공용 또는 본인 양식을 조회한다."""
    template = u.one("report_templates", id=template_id)
    require(
        template is not None and template_in_scope(template, owner_id, company_id),
        "RESOURCE_NOT_FOUND",
        404,
    )
    return template


def template_in_scope(
    template: dict, owner_id: str | None, company_id: str | None
) -> bool:
    if template["owner_company_id"] is not None:
        return template["owner_company_id"] == company_id
    if company_id is not None:
        return template["owner_id"] is None
    return template["owner_id"] in {None, owner_id}


def template_assets_for_file_ref(u: UnitOfWork, file_ref_id: str) -> list[dict]:
    """만료된 개인 파일 참조를 사용하는 양식 원본을 반환한다."""
    return u.rows("report_template_assets", file_ref_id=file_ref_id, live=False)


def has_personal_template_originals(u: UnitOfWork, template: dict) -> bool:
    """개인 양식의 두 원본 참조가 현재 사용 가능한지 확인한다."""
    assets = u.rows("report_template_assets", template_id=template["id"])
    if template["schema"].get("definition_format") == "flow_v2":
        if len(assets) != 1 or assets[0]["asset_role"] != "source":
            return False
        source = (
            file_ref_record(u, assets[0]["file_ref_id"])
            if assets[0]["file_ref_id"]
            else None
        )
        available = bool(
            source
            and source["owner_id"] == template["owner_id"]
            and source["owner_company_id"] == template["owner_company_id"]
            and source["access_state"] == "active"
            and source["expires_at"] > max(u.timestamp, u.clock())
        )
        if not available:
            return False
        try:
            _asset_snapshot(u, template, assets[0], template["owner_id"])
        except AppError as error:
            if error.info["code"] not in {
                "RESOURCE_NOT_FOUND",
                "INVALID_STATE",
                "INVALID_CONTENT",
            }:
                raise
            return False
        return True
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
        if (
            template
            and (template["owner_id"] or template["owner_company_id"])
            and template["enabled"]
        ):
            u.change("report_templates", {"id": template["id"]}, enabled=False)
            if template["owner_id"]:
                u.bump(template["owner_id"])


def template_asset_snapshot(
    u: UnitOfWork,
    template_id: str | None,
    owner_id: str,
    *,
    role: str | None = None,
    company_id: str | None = None,
) -> tuple[TemplateAsset, ...]:
    """Read an owned or public template's fixed source references."""
    if template_id is None:
        return ()
    template = template_by_id(u, template_id, owner_id, company_id=company_id)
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
    if template["owner_id"] is not None or template["owner_company_id"] is not None:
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
        if company_id := template["owner_company_id"]:
            ref = file_ref_record(u, asset["file_ref_id"], live=True)
            require(
                ref and ref["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404
            )
        else:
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
    storage: ObjectStorage, assets: tuple[TemplateAsset, ...], *, flow: bool = False
) -> dict[str, bytes]:
    """Return the exact verified originals to avoid reopening mutable storage."""
    required = {"source"} if flow else set(TEMPLATE_ASSETS)
    require(
        {asset.role for asset in assets} == required and len(assets) == len(required),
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
