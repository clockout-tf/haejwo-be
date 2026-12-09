"""승인된 공용 보고서 양식 원본과 등록 정의를 검증한다."""

import json
from io import BytesIO
from pathlib import Path

from app.modules.report.docx_output import fill_docx
from app.modules.report.template_body import (
    formal_template_body,
    validate_generated_content,
)
from app.modules.settings.templates import validate_template_registration
from app.platform.docx_output import DocxMapping, open_docx
from app.platform.storage.files import LocalStorage

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIRECTORY = ROOT / "docs" / "approved_report_templates"
TEMPLATE_SOURCES = {
    "weekly_report": "01_weekly_report",
    "periodic_report": "02_periodic_report",
    "meeting_minutes": "03_meeting_minutes",
    "expense_approval": "04_expense_approval",
}
EMPTY_ALLOWED_SECTIONS = {
    "weekly_report": {
        "previous_period",
        "current_period",
        "previous_week_tasks",
        "current_week_tasks",
        "next_week_plan",
        "author_note",
    },
    "periodic_report": {
        "major_work_results",
        "work_status",
        "period_changes",
        "issues",
        "responses",
        "future_plans",
        "requests",
        "budget",
        "attachments",
    },
    "meeting_minutes": {"next_meeting", "attachments"},
    "expense_approval": {"payment_method", "payment_due_date", "evidence"},
}


def test_승인된_공용_양식_원본과_DOCX_매핑을_모두_검증한다(tmp_path):
    storage = LocalStorage(tmp_path)

    for template_key, source_stem in TEMPLATE_SOURCES.items():
        definition = json.loads(
            (TEMPLATE_DIRECTORY / "definitions" / f"{template_key}.json").read_text(
                encoding="utf-8"
            )
        )
        assert definition["template_key"] == template_key
        assert definition["version"] == 1

        markdown_data = (TEMPLATE_DIRECTORY / f"{source_stem}.md").read_bytes()
        docx_data = (TEMPLATE_DIRECTORY / f"{source_stem}.docx").read_bytes()
        assert validate_template_registration(
            template_key,
            definition["version"],
            definition["schema"],
            markdown_data=markdown_data,
            docx_data=docx_data,
            storage=storage,
        )


def test_승인된_양식은_근거없는_영역을_비워도_DOCX_출력할수있다():
    for template_key, source_stem in TEMPLATE_SOURCES.items():
        definition = json.loads(
            (TEMPLATE_DIRECTORY / "definitions" / f"{template_key}.json").read_text(
                encoding="utf-8"
            )
        )
        schema = definition["schema"]
        mapping_definition = schema["x-docx-mapping"]
        repeats = {
            item["section_id"]: item
            for item in mapping_definition["repeats"]
            if item.get("section_id") is not None
        }
        body_sections = []
        for order, section in enumerate(schema["sections"], start=1):
            section_id = section["id"]
            table_definition = repeats.get(section_id)
            tables = []
            if (
                table_definition
                and section_id not in EMPTY_ALLOWED_SECTIONS[template_key]
            ):
                headers = table_definition["headers"]
                row = ["확인 필요"] * len(headers)
                if table_definition.get("expense_totals"):
                    row[5:8] = ["10000", "1000", "11000"]
                tables = [{"headers": headers, "rows": [row]}]
            text = (
                ""
                if section_id in EMPTY_ALLOWED_SECTIONS[template_key]
                else "확인 필요"
            )
            body_sections.append(
                {
                    "id": section_id,
                    "order": order,
                    "title": section["title"],
                    "text": text,
                    "source_refs": [],
                    "tables": tables,
                }
            )

        body = formal_template_body(
            {"sections": body_sections, "followups": []}, schema
        )
        validate_generated_content(body, schema)
        mapping = DocxMapping.model_validate(mapping_definition)
        document = open_docx((TEMPLATE_DIRECTORY / f"{source_stem}.docx").read_bytes())
        remaining = fill_docx(
            document,
            mapping,
            body,
            {
                "author": "검증 사용자",
                "created_date": "2026-12-09",
                "period": "2026-12-01 ~ 2026-12-07",
            },
        )
        rendered = BytesIO()
        document.save(rendered)
        saved_document = open_docx(rendered.getvalue())

        assert saved_document.tables[0].rows[1].cells[0].text == "검증 사용자"
        for field in mapping_definition["fields"]:
            if (
                field.get("source") == "section"
                and field["section_id"] in EMPTY_ALLOWED_SECTIONS[template_key]
            ):
                cell = (
                    saved_document.tables[field["table"] - 1]
                    .rows[field["row"] - 1]
                    .cells[field["column"] - 1]
                )
                assert not cell.text.strip()

        for repeat in mapping_definition["repeats"]:
            if repeat.get("section_id") not in EMPTY_ALLOWED_SECTIONS[template_key]:
                continue
            blank_row = saved_document.tables[repeat["table"] - 1].rows[
                repeat["first_row"] - 1
            ]
            assert all(not cell.text.strip() for cell in blank_row.cells)

        assert not any(
            section["id"] in EMPTY_ALLOWED_SECTIONS[template_key]
            for section in remaining["sections"]
        )
