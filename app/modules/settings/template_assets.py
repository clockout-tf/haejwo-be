"""Pin and verify the originals used for new report generation and output."""

from typing import NamedTuple

from app.core.exceptions import AppError, require
from app.modules.settings.service import template_by_id
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import ObjectStorage, sha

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


def template_asset_snapshot(
    u: UnitOfWork, template_id: str | None, owner_id: str
) -> tuple[TemplateAsset, ...]:
    """Read an owned or public template's fixed source references."""
    if template_id is None:
        return ()
    template_by_id(u, template_id, owner_id)
    return tuple(
        sorted(
            TemplateAsset(
                row["asset_role"], row["object_key"], row["sha256"], row["size_bytes"]
            )
            for row in u.rows("report_template_assets", template_id=template_id)
        )
    )


def verify_template_assets(
    storage: ObjectStorage, assets: tuple[TemplateAsset, ...]
) -> None:
    """Reject new work unless both pinned originals are readable and unchanged."""
    require(
        {asset.role for asset in assets} == TEMPLATE_ASSETS.keys()
        and len(assets) == len(TEMPLATE_ASSETS),
        "INVALID_STATE",
        409,
        "검증된 보고서 양식 원본 두 개가 필요합니다.",
    )
    for asset in assets:
        try:
            data = storage.read(asset.object_key)
        except FileNotFoundError:
            raise AppError(
                "INVALID_STATE", 409, "양식 원본을 찾을 수 없습니다."
            ) from None
        require(
            len(data) == asset.size_bytes and sha(data) == asset.sha256,
            "INVALID_CONTENT",
            422,
            "양식 원본의 크기 또는 해시가 일치하지 않습니다.",
        )
