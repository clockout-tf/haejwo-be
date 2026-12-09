"""Seed deterministic-format template originals for generation and PDF tests."""

from functools import cache
from io import BytesIO
from uuid import uuid4

from docx import Document

from app.modules.settings.template_assets import TEMPLATE_ASSETS
from app.platform.database.store import UnitOfWork
from app.platform.docx_output import DOCX_MAPPING
from app.platform.storage.files import ObjectStorage, S3Storage, object_key, sha

TEST_TEMPLATE_WRITING_GUIDE = """# 보고서 작성 기준

- 양식의 각 필수 항목에 제공 자료로 확인할 수 있는 주요 내용과 결과를 작성한다.
- 사실과 부정 표현을 그대로 보존하고, 근거가 부족한 필수 내용은 `확인 필요`로 표시한다.
- 제공 자료의 출처만 인용하며, 자료에 없는 담당자·승인·수신자·확정 조건을 만들지 않는다.
- 표가 정의된 항목은 양식의 열 순서에 맞춰 확인 가능한 행을 작성한다.
- 사용자 직접 작성 항목은 `user_authored_section_ids`에 지정된 항목뿐이며, 그 목록이 비어 있으면 해당 항목이 없다.
- 자료에 근거한 후속 업무 후보가 있으면 설명을 작성하고, 후보가 없으면 빈 배열을 반환한다.
"""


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
        "markdown": TEST_TEMPLATE_WRITING_GUIDE.encode(),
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
