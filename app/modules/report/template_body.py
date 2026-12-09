"""Normalize and validate data for a fixed report template version."""

import re

from jsonschema import Draft202012Validator, FormatChecker

from app.core.exceptions import require
from app.modules.settings import (
    REPORT_APPROVAL_SCHEMA,
    REPORT_BODY_SCHEMA,
    USER_AUTHORED_SECTIONS,
)
from app.platform.docx_output import DOCX_MAPPING, DocxMapping, ExpenseTotals


def formal_template_body(body: dict, schema: dict) -> dict:
    definition = schema.get(DOCX_MAPPING)
    if definition is None:
        return body
    mapping = DocxMapping.model_validate(definition)
    sections = {section["id"]: section for section in body["sections"]}
    required = {
        section if isinstance(section, str) else section["id"]
        for section in schema["sections"]
    }
    require(
        required <= sections.keys(),
        "INVALID_CONTENT",
        422,
        "필수 양식 항목이 누락되었습니다.",
    )
    replacements = {}
    for repeat in mapping.repeats:
        if repeat.from_followups:
            continue
        group = sections[repeat.section_id]
        table_index = repeat.source_table - 1
        tables = replacements.get(repeat.section_id, group.get("tables", []))
        if table_index >= len(tables):
            continue
        table = tables[table_index]
        require(
            table["headers"] == repeat.headers,
            "INVALID_CONTENT",
            422,
            "보고서 표의 열이 양식 정의와 일치하지 않습니다.",
        )
        if repeat.expense_totals:
            rule = repeat.expense_totals
            rows = [list(row) for row in table["rows"]]
            for row in rows:
                amount = _expense_row_total(row, rule)
                row[rule.amount_column - 1] = (
                    "확인 필요" if amount is None else f"{amount:,}"
                )
            tables = list(tables)
            tables[table_index] = {**table, "rows": rows}
            replacements[repeat.section_id] = tables
    normalized = {
        **body,
        "sections": [
            {**section, "tables": replacements[section["id"]]}
            if section["id"] in replacements
            else section
            for section in body["sections"]
        ],
    }
    rules = schema.get(REPORT_BODY_SCHEMA)
    if rules is not None:
        require(
            Draft202012Validator(rules, format_checker=FormatChecker()).is_valid(
                normalized
            ),
            "INVALID_CONTENT",
            422,
            "보고서 본문이 고정한 양식 버전의 검증 규칙과 일치하지 않습니다.",
        )
    return normalized


def require_confirmed_template_fields(body: dict, schema: dict) -> None:
    """Reject approval when the pinned template still has required unconfirmed values."""
    rules = schema.get(REPORT_APPROVAL_SCHEMA)
    if rules is not None:
        require(
            Draft202012Validator(rules, format_checker=FormatChecker()).is_valid(body),
            "REQUIRED_FIELDS_UNCONFIRMED",
            422,
            "양식에서 승인에 필요한 값을 확인하세요.",
        )

    definition = schema.get(DOCX_MAPPING)
    if definition is None:
        return
    sections = {section["id"]: section for section in body["sections"]}
    for repeat in DocxMapping.model_validate(definition).repeats:
        if not repeat.expense_totals:
            continue
        tables = sections.get(repeat.section_id, {}).get("tables", [])
        index = repeat.source_table - 1
        require(
            index < len(tables)
            and tables[index]["headers"] == repeat.headers
            and bool(tables[index]["rows"])
            and all(
                len(row) == len(repeat.headers)
                and _confirmed_expense_row(row, repeat.expense_totals)
                for row in tables[index]["rows"]
            ),
            "REQUIRED_FIELDS_UNCONFIRMED",
            422,
            "지출 내역의 공급가액과 부가세를 확인한 뒤 승인하세요.",
        )


def _confirmed_expense_row(row: list[str], rule: ExpenseTotals) -> bool:
    amount = _expense_row_total(row, rule)
    return amount is not None and won(row[rule.amount_column - 1]) == amount


def _expense_row_total(row: list[str], rule: ExpenseTotals) -> int | None:
    supply = won(row[rule.supply_column - 1])
    tax = won(row[rule.tax_column - 1])
    return None if supply is None or tax is None else supply + tax


def keep_user_sections_blank(body: dict, definition: dict) -> dict:
    """Begin fields reserved for the author with no generated or inferred values."""
    manual = set(definition.get(USER_AUTHORED_SECTIONS, []))
    if not manual:
        return body
    sections = [section for section in body["sections"] if section["id"] not in manual]
    for order, section in enumerate(definition["sections"], start=1):
        section_id = section if isinstance(section, str) else section["id"]
        if section_id in manual:
            title = section if isinstance(section, str) else section["title"]
            sections.append(
                {
                    "id": section_id,
                    "order": order,
                    "title": title,
                    "text": "",
                    "source_refs": [],
                    "tables": [],
                }
            )
    return {**body, "sections": sorted(sections, key=lambda section: section["order"])}


def validate_generated_content(body: dict, definition: dict) -> None:
    """Require content for AI-written required fields in the pinned template."""
    user_authored = set(definition.get(USER_AUTHORED_SECTIONS, []))
    required_ids = {
        section if isinstance(section, str) else section["id"]
        for section in definition["sections"]
    } - user_authored
    sections = {section["id"]: section for section in body["sections"]}
    mapping_definition = definition.get(DOCX_MAPPING)
    mapping = (
        DocxMapping.model_validate(mapping_definition)
        if mapping_definition is not None
        else None
    )
    body_validator = (
        Draft202012Validator(
            definition[REPORT_BODY_SCHEMA], format_checker=FormatChecker()
        )
        if REPORT_BODY_SCHEMA in definition
        else None
    )

    for section_id in required_ids:
        section = sections[section_id]
        require(
            bool(section["text"].strip())
            or _has_generated_table_data(section, section_id, mapping)
            or (
                body_validator is not None
                and _template_schema_allows_blank_section(
                    body,
                    section_id,
                    body_validator,
                )
            ),
            "INVALID_CONTENT",
            422,
            "필수 AI 작성 항목에 본문이나 유효한 표 데이터가 없습니다.",
        )

    require(
        all(followup["description"].strip() for followup in body["followups"]),
        "INVALID_CONTENT",
        422,
        "후속 업무 후보 설명은 비워 둘 수 없습니다.",
    )


def _has_generated_table_data(
    section: dict, section_id: str, mapping: DocxMapping | None
) -> bool:
    if mapping is None:
        return False
    for repeat in mapping.repeats:
        if repeat.from_followups or repeat.section_id != section_id:
            continue
        table_index = repeat.source_table - 1
        tables = section.get("tables", [])
        if table_index >= len(tables):
            continue
        table = tables[table_index]
        if table["headers"] != repeat.headers:
            continue
        if (
            all(header.strip() for header in repeat.headers)
            and table["rows"]
            and all(len(row) == len(repeat.headers) for row in table["rows"])
            and any(cell.strip() for row in table["rows"] for cell in row)
        ):
            return True
    return False


def _template_schema_allows_blank_section(
    body: dict,
    section_id: str,
    body_validator: Draft202012Validator,
) -> bool:
    """Use the pinned body schema to distinguish optional content from required content."""
    candidate_sections = [
        {
            **section,
            "text": "",
            "tables": [],
            "source_refs": [],
        }
        if section["id"] == section_id
        else section
        for section in body["sections"]
    ]
    return body_validator.is_valid({**body, "sections": candidate_sections})


def won(value: str) -> int | None:
    """Read a confirmed whole-won value without substituting zero for missing amounts."""
    number = value.strip().removesuffix("원").strip()
    if not re.fullmatch(r"[+-]?(?:[0-9]{1,18}|[0-9]{1,3}(?:,[0-9]{3}){1,5})", number):
        return None
    return int(number.replace(",", ""))
