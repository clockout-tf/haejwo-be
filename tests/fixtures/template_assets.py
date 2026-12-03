"""Seed deterministic-format template originals for generation and PDF tests."""

from functools import cache
from io import BytesIO
from uuid import uuid4

from docx import Document

from app.modules.settings.template_assets import TEMPLATE_ASSETS
from app.platform.database.store import UnitOfWork
from app.platform.docx_output import DOCX_MAPPING
from app.platform.storage.files import ObjectStorage, S3Storage, object_key, sha


def mapped_schema(schema: dict) -> dict:
    fields = [
        {
            "source": "section",
            "section_id": section if isinstance(section, str) else section["id"],
            "table": 1,
            "row": index,
            "column": 1,
        }
        for index, section in enumerate(schema["sections"], start=1)
    ]
    return {**schema, DOCX_MAPPING: {"fields": fields, "repeats": []}}


@cache
def template_docx(row_count: int = 1) -> bytes:
    document = Document()
    document.add_paragraph("테스트 양식")
    document.add_table(rows=row_count, cols=1)
    docx = BytesIO()
    document.save(docx)
    return docx.getvalue()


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
    schema = u.get("report_templates", template_id)["schema"]
    u.change("report_templates", {"id": template_id}, schema=mapped_schema(schema))
    originals = {
        "markdown": "테스트 작성 기준\n".encode(),
        "docx": template_docx(len(schema["sections"])),
    }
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


def s3_with_failed_reads(error: Exception) -> S3Storage:
    class FailingClient:
        def get_object(self, *, Bucket: str, Key: str) -> dict:
            raise error

    storage = S3Storage.__new__(S3Storage)
    storage.bucket = "synthetic-template-bucket"
    storage.client = FailingClient()
    return storage
