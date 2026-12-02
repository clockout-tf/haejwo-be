"""Seed deterministic-format template originals for generation and PDF tests."""

from io import BytesIO
from uuid import uuid4

from docx import Document

from app.modules.settings.template_assets import TEMPLATE_ASSETS
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import ObjectStorage, object_key, sha


def seed_template_assets(
    u: UnitOfWork, storage: ObjectStorage, template_id: str | None = None
) -> str:
    if template_id is None:
        template_id = u.add(
            "report_templates",
            template_key=f"fixture-{uuid4()}",
            version=1,
            schema={"title": "테스트 양식", "sections": ["summary"]},
            enabled=True,
        )["id"]
    document = Document()
    document.add_paragraph("테스트 양식")
    docx = BytesIO()
    document.save(docx)
    originals = {"markdown": "테스트 작성 기준\n".encode(), "docx": docx.getvalue()}
    for role, original in originals.items():
        filename, media_type = TEMPLATE_ASSETS[role]
        key = object_key()
        storage.put(key, original)
        u.add(
            "report_template_assets",
            template_id=template_id,
            asset_role=role,
            object_key=key,
            filename=filename,
            media_type=media_type,
            sha256=sha(original),
            size_bytes=len(original),
        )
    return template_id
