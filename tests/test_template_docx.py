from io import BytesIO

import pytest
from docx import Document

from app.core.exceptions import AppError
from app.modules.settings.templates import register_template
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage


def _definition():
    return {
        "title": "업무 양식",
        "sections": ["summary", "items"],
        "x-docx-mapping": {
            "fields": [
                {
                    "source": "section",
                    "section_id": "summary",
                    "table": 1,
                    "row": 1,
                    "column": 2,
                }
            ],
            "repeats": [
                {
                    "section_id": "items",
                    "table": 2,
                    "first_row": 2,
                    "last_row": 3,
                    "headers": ["항목", "결과"],
                }
            ],
        },
    }


def _docx():
    document = Document()
    document.add_paragraph("승인된 원본 양식 제목", style="Title")
    document.add_table(rows=1, cols=2).cell(0, 0).text = "원본 요약 칸"
    table = document.add_table(rows=4, cols=2)
    table.cell(0, 0).text = "항목"
    table.cell(0, 1).text = "결과"
    table.cell(3, 0).merge(table.cell(3, 1)).text = "정적 하단 행"
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def _register(unit_of_work, storage, definition):
    return register_template(
        unit_of_work,
        "mapped_report",
        1,
        definition,
        markdown_data="# 작성 기준".encode(),
        docx_data=_docx(),
        storage=storage,
    )


def test_기존_양식에_승인_원본을_최초_연결하고_공개_조회에서_매핑을_숨긴다(
    postgres_database_url, tmp_path
):
    definition = _definition()
    public_schema = {key: definition[key] for key in ("title", "sections")}
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            original = unit_of_work.add(
                "report_templates",
                template_key="mapped_report",
                version=1,
                schema=definition,
                enabled=True,
            )
            result = _register(unit_of_work, LocalStorage(tmp_path), definition)
            assert result["id"] == original["id"]
            assert result["schema"] == public_schema
            assert (
                unit_of_work.get("report_templates", original["id"])["schema"]
                == definition
            )
            definition["x-docx-mapping"]["repeats"][0]["source_table"] = 2
            with pytest.raises(AppError) as conflict:
                _register(unit_of_work, LocalStorage(tmp_path), definition)
            assert conflict.value.info["code"] == "IDEMPOTENCY_CONFLICT"
    finally:
        engine.dispose()


def test_등록된_양식_버전은_Docx_매핑_변경을_거부한다(postgres_database_url, tmp_path):
    definition = _definition()
    public_schema = {key: definition[key] for key in ("title", "sections")}
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            original = unit_of_work.add(
                "report_templates",
                template_key="mapped_report",
                version=1,
                schema=public_schema,
                enabled=True,
            )
            with pytest.raises(AppError) as conflict:
                _register(unit_of_work, storage, definition)
            assert conflict.value.info["code"] == "IDEMPOTENCY_CONFLICT"
            assert unit_of_work.get("report_templates", original["id"])["schema"] == (
                public_schema
            )
            assert (
                unit_of_work.rows("report_template_assets", template_id=original["id"])
                == []
            )
            assert (
                storage.read_if_exists(
                    "system/templates/mapped_report/v1/template.docx"
                )
                is None
            )
    finally:
        engine.dispose()
