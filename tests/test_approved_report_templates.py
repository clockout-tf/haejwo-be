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
TEMPLATE_VERSIONS = {
    "weekly_report": 2,
    "periodic_report": 1,
    "meeting_minutes": 1,
    "expense_approval": 1,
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
        assert definition["version"] == TEMPLATE_VERSIONS[template_key]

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


def test_승인된_양식은_실제값과_반복행을_정확한_DOCX_위치에_출력한다():
    for template_key, source_stem in TEMPLATE_SOURCES.items():
        definition = json.loads(
            (TEMPLATE_DIRECTORY / "definitions" / f"{template_key}.json").read_text(
                encoding="utf-8"
            )
        )
        schema = definition["schema"]
        mapping_definition = schema["x-docx-mapping"]
        repeats = mapping_definition["repeats"]
        repeat_by_section = {
            repeat["section_id"]: repeat
            for repeat in repeats
            if repeat.get("section_id") is not None
        }
        section_values = {
            section["id"]: f"값-{template_key}-{section['id']}"
            for section in schema["sections"]
        }
        section_tables = {}
        for section_id, repeat in repeat_by_section.items():
            if repeat.get("expense_totals"):
                rows = [
                    [
                        "2026-12-01",
                        "거래처-1",
                        "항목-1",
                        "계정-1",
                        "내역-1",
                        "10000",
                        "1000",
                        "11000",
                    ],
                    [
                        "2026-12-02",
                        "거래처-2",
                        "항목-2",
                        "계정-2",
                        "내역-2",
                        "20000",
                        "2000",
                        "22000",
                    ],
                ]
            else:
                rows = [
                    [
                        f"값-{template_key}-{section_id}-행{row_number}-열{column_number}"
                        for column_number in range(1, len(repeat["headers"]) + 1)
                    ]
                    for row_number in (1, 2)
                ]
            section_tables[section_id] = {
                "headers": repeat["headers"],
                "rows": rows,
            }

        body_sections = [
            {
                "id": section["id"],
                "order": order,
                "title": section["title"],
                "text": section_values[section["id"]],
                "source_refs": [],
                "tables": (
                    [section_tables[section["id"]]]
                    if section["id"] in section_tables
                    else []
                ),
            }
            for order, section in enumerate(schema["sections"], start=1)
        ]
        followups = [
            {
                "description": f"후속-{number}-설명",
                "assignee_name": f"후속-{number}-담당",
                "deadline_at": f"2026-12-{number + 10:02d}",
                "locations": [],
            }
            for number in (1, 2)
        ]
        body = formal_template_body(
            {
                "sections": body_sections,
                "followups": followups
                if any(r.get("from_followups") for r in repeats)
                else [],
            },
            schema,
        )
        values = {
            "author": "작성자-확인값",
            "created_date": "2026-12-09",
            "period": "보고기간-확인값",
            "period_start": "시작일-확인값",
            "period_end": "종료일-확인값",
        }
        document = open_docx((TEMPLATE_DIRECTORY / f"{source_stem}.docx").read_bytes())
        mapping = DocxMapping.model_validate(mapping_definition)
        fill_docx(document, mapping, body, values)

        rendered = BytesIO()
        document.save(rendered)
        saved_document = open_docx(rendered.getvalue())

        for field in mapping_definition["fields"]:
            expected = (
                section_values[field["section_id"]]
                if field["source"] == "section"
                else values[field["source"]]
            )
            cell = (
                saved_document.tables[field["table"] - 1]
                .rows[field["row"] - 1]
                .cells[field["column"] - 1]
            )
            assert cell.text == expected

        assert saved_document.tables[0].rows[1].cells[1].text == ""

        for repeat in repeats:
            table = saved_document.tables[repeat["table"] - 1]
            if repeat.get("from_followups"):
                expected_rows = [
                    [
                        f"후속-{number}-설명",
                        f"후속-{number}-담당",
                        f"2026-12-{number + 10:02d}",
                    ]
                    for number in (1, 2)
                ]
            else:
                expected_rows = section_tables[repeat["section_id"]]["rows"]
                if repeat.get("expense_totals"):
                    expected_rows = [
                        [*row[:7], f"{int(row[5]) + int(row[6]):,}"]
                        for row in expected_rows
                    ]
            for row_number, expected_row in enumerate(
                expected_rows, start=repeat["first_row"] - 1
            ):
                assert [
                    cell.text for cell in table.rows[row_number].cells
                ] == expected_row

            if repeat.get("expense_totals"):
                totals = repeat["expense_totals"]
                total_row = table.rows[repeat["first_row"] - 1 + len(expected_rows)]
                assert [
                    total_row.cells[column - 1].text
                    for column in (
                        totals["supply_column"],
                        totals["tax_column"],
                        totals["amount_column"],
                    )
                ] == ["30,000", "3,000", "33,000"]

        if template_key == "weekly_report":
            assert (
                saved_document.tables[4].cell(0, 0).text
                == section_values["next_week_plan"]
            )
            assert (
                saved_document.tables[5].cell(0, 0).text
                == section_values["author_note"]
            )
