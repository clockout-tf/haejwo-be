"""Interpret supported personal PDF/DOCX originals without evaluating content."""

import re
from io import BytesIO
from zipfile import BadZipFile, ZipFile

import pdfplumber
from docx import Document
from docx.opc.exceptions import OpcError
from lxml.etree import XMLSyntaxError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError, require
from app.modules.document.extraction import (
    ExtractedDocument,
    docx_extract,
    from_blocks,
    pdfplumber_extract,
)
from app.modules.report.flow_body import BODY_FORMAT, empty_layout

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MAX_SOURCE_BYTES = 10_000_000
NESTED_TABLE = "NESTED_TABLE_REVIEW_REQUIRED"
CALCULATION_REQUIREMENT = re.compile(
    r"(?:계산|산출|집계|환산|추정)(?:하|해|한다|하여|할|식|값|공식|규칙|방식|결과)"
    r"|(?:공식|함수)\s*(?:로|를|에 따라)|(?:=|:=)\s*[A-Za-z가-힣0-9].*[+*/÷×]",
    re.IGNORECASE,
)
NEEDS_CONFIRMATION = {
    "id": "confirm_structure",
    "field_id": "structure",
    "prompt": "추출된 순서, 작성 항목과 표 머리글을 확인하세요. 원본 예시 숫자는 새 업무에 복사하지 않습니다.",
    "options": ["구조 확인"],
    "required": True,
}


def extract_original(content: bytes, media: str):
    require(0 < len(content) <= MAX_SOURCE_BYTES, "FILE_SIZE_LIMIT", 413)
    try:
        if media == DOCX:
            with ZipFile(BytesIO(content)) as archive:
                files = archive.infolist()
                require(
                    len(files) <= 1000
                    and sum(entry.file_size for entry in files) <= 50_000_000,
                    "INVALID_CONTENT",
                    422,
                )
                require(
                    not any(
                        "vbaproject" in file.filename.lower()
                        or file.filename.startswith("word/embeddings/")
                        for file in files
                    ),
                    "INVALID_CONTENT",
                    422,
                )
            extracted = docx_extract(content)
            paragraphs = Document(BytesIO(content)).paragraphs
            for block in extracted.blocks:
                if block["kind"] == "paragraph":
                    paragraph = paragraphs[block["paragraph"] - 1]
                    style = paragraph.style
                    block["document_title"] = (
                        style is not None and style.style_id == "Title"
                    )
            return extracted
        require(media == PDF, "INVALID_CONTENT", 422)
        pdf = PdfReader(BytesIO(content))
        require(
            not pdf.is_encrypted,
            "INVALID_CONTENT",
            422,
            "암호로 보호된 PDF입니다. 암호 보호를 해제한 원본을 새로 등록하세요.",
        )
        require(
            0 < len(pdf.pages) <= 30
            and not pdf.root_object.keys() & {"/OpenAction", "/AA", "/JavaScript"}
            and all("/AA" not in page for page in pdf.pages),
            "INVALID_CONTENT",
            422,
        )
        try:
            extracted = pdfplumber_extract(content)
        except AppError as error:
            if error.info["code"] != "EXTRACTION_FAILED":
                raise
            raise AppError(
                "EXTRACTION_FAILED",
                422,
                "PDF의 텍스트를 읽을 수 없습니다. 스캔 원본은 OCR을 적용하거나 텍스트가 포함된 PDF로 새로 등록하세요.",
            ) from error
        if any(block["kind"] == "page" for block in extracted.blocks):
            return _pdf_fallback(content, extracted)
        return extracted
    except (
        BadZipFile,
        OpcError,
        XMLSyntaxError,
        PdfReadError,
        ValueError,
        KeyError,
        OSError,
    ) as error:
        raise AppError(
            "INVALID_CONTENT", 422, "원본 양식 구조를 읽을 수 없습니다."
        ) from error


def _pdf_fallback(content: bytes, extracted):
    """Keep detected tables as candidates even when exact character coverage is uncertain."""
    fallback_pages = {
        block["page"] for block in extracted.blocks if block["kind"] == "page"
    }
    result = []
    issues = list(extracted.limitations)
    with pdfplumber.open(BytesIO(content)) as document:
        for page_index, page in enumerate(document.pages, 1):
            previous = [
                block for block in extracted.blocks if block.get("page") == page_index
            ]
            if page_index not in fallback_pages:
                result.extend(previous)
                continue
            tables = sorted(page.find_tables(), key=lambda table: table.bbox[1])
            if not tables:
                result.extend(
                    {"kind": "paragraph", "text": text}
                    for block in previous
                    for text in block["text"].splitlines()
                )
                continue
            start = 0

            def text_band(top, bottom):
                if bottom > top:
                    text = page.crop((0, top, page.width, bottom)).extract_text() or ""
                    return [
                        {"kind": "paragraph", "text": line}
                        for line in text.splitlines()
                    ]
                return []

            for index, table in enumerate(tables, 1):
                result.extend(text_band(start, table.bbox[1]))
                grid = table.extract()
                for row, values in enumerate(grid, 1):
                    for col, value in enumerate(values, 1):
                        if value is None:
                            continue
                        end = col
                        while end < len(values) and values[end] is None:
                            end += 1
                        result.append(
                            {
                                "kind": "cell",
                                "table": index,
                                "page": page_index,
                                "row": row,
                                "column": col,
                                "row_span": 1,
                                "column_span": end - col + 1,
                                "text": value,
                                "locator": f"page:{page_index}/table:{index}/row:{row}/column:{col}",
                            }
                        )
                start = max(start, table.bbox[3])
            result.extend(text_band(start, page.height))
    return from_blocks(result, issues)


def _issue(
    code: str, field_id: str | None, message: str, *, blocking: bool = False
) -> dict:
    return {
        "code": code,
        "field_id": field_id,
        "message": message,
        "blocking": blocking,
    }


def _label(value: str) -> str:
    value = value.strip().rstrip(":：")
    if (
        0 < len(value) <= 35
        and not any(char.isdigit() for char in value)
        and not value.startswith(("예시", "예제", "샘플"))
        and not any(char in value for char in ".!?。！？")
    ):
        return value
    return ""


def _field(field_id: str, label: str, *, kind: str = "text") -> dict:
    return {
        "field_id": field_id,
        "origin": "authored",
        "meaning": label,
        "value_type": kind,
        "unit": "none",
        "required_for_completion": False,
    }


def _block(id: str) -> dict:
    return {
        "id": id,
        "visibility_group": "report",
        "required_display": True,
        "style": {},
    }


def _table(id: str, cells: list[dict]) -> tuple[dict, dict, dict, list[dict]]:
    width = max(cell["column"] + cell.get("column_span", 1) - 1 for cell in cells)
    require(1 <= width <= 12, "INVALID_CONTENT", 422)
    rows = max(cell["row"] for cell in cells)
    require(rows <= 200, "INVALID_CONTENT", 422)
    spans = [
        c for c in cells if c.get("row_span", 1) > 1 or c.get("column_span", 1) > 1
    ]
    merged_title = next(
        (
            c
            for c in spans
            if c["row"] == c["column"] == 1
            and c.get("column_span") == width
            and c.get("row_span", 1) == 1
        ),
        None,
    )
    issues = []
    for cell in spans:
        top = cell["row"]
        left = cell["column"]
        bottom = top + cell.get("row_span", 1) - 1
        right = left + cell.get("column_span", 1) - 1
        scope = f"행 {top}~{bottom}, 열 {left}~{right}"
        if cell is merged_title:
            issues.append(
                _issue(
                    "MERGED_HEADER_REFLOW",
                    id,
                    f"병합 머리글({scope})을 표 제목으로 옮겼습니다.",
                )
            )
        else:
            issues.append(
                _issue(
                    "MERGED_CELL_REVIEW_REQUIRED",
                    id,
                    f"병합 셀({scope})을 가변 표에서 덮어쓰지 않도록 재구성해야 합니다.",
                    blocking=True,
                )
            )
    header_row = 2 if merged_title else 1
    title = (merged_title["text"].strip() if merged_title else "") or "작성 표"
    headers = {
        cell["column"]: _label(cell["text"])
        for cell in cells
        if cell["row"] == header_row and _label(cell["text"])
    }
    labeled_rows = (
        width == 2
        and headers.get(1) in {"항목", "구분"}
        and headers.get(2) in {"값", "내용"}
    )
    columns = [
        {
            "id": f"c{n}",
            "title": headers.get(n, f"항목 {n}"),
            "binding": {"kind": "row", "field_id": f"c{n}"},
            "style": {},
            "role": "fixed" if labeled_rows and n == 1 else "authored",
        }
        for n in range(1, width + 1)
    ]
    properties = {
        column["id"]: {"type": "string", "maxLength": 20000} for column in columns
    }
    row_schema = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    row_properties = {}
    row_values = {}
    canonical_rows = range(header_row + 1, max(rows, header_row + 1) + 1)
    label_cells = {
        cell["row"]: _label(cell["text"])
        for cell in cells
        if cell["column"] == 1 and cell["row"] > header_row
    }
    for number in canonical_rows:
        row_id = f"{id}_r{number}"
        label = label_cells.get(number, "") if labeled_rows else ""
        row_values[row_id] = {**dict.fromkeys(properties, ""), "c1": label}
        if label:
            row_properties[row_id] = {
                **row_schema,
                "properties": {**properties, "c1": {"const": label}},
                "required": ["c1"],
            }
    layout = {
        **_block(id),
        "kind": "table",
        "title": title,
        "row_source": {"origin": "authored", "field_id": id},
        "columns": columns,
        "repeat_header": True,
        "empty_policy": "empty_message",
        "group_by_field": None,
    }
    field_schema = {
        "type": "object",
        "properties": {
            "order": {
                "type": "array",
                "items": {"type": "string"},
                "uniqueItems": True,
            },
            "rows": {
                "type": "object",
                "properties": row_properties,
                "additionalProperties": row_schema,
            },
        },
        "required": ["order", "rows"],
        "additionalProperties": False,
    }
    return layout, field_schema, {"order": list(row_values), "rows": row_values}, issues


def build_candidate(
    registration: dict, content: bytes, media: str
) -> tuple[dict, list[dict]]:
    return build_from_extraction(registration, extract_original(content, media))


def build_from_extraction(
    registration: dict, extracted: ExtractedDocument
) -> tuple[dict, list[dict]]:
    require(extracted.blocks and len(extracted.blocks) <= 2000, "INVALID_CONTENT", 422)
    groups = {}
    ordered = []
    for item in extracted.blocks:
        if item["kind"] == "paragraph" and not item["text"].strip():
            continue
        if item["kind"] == "cell":
            table_key = (item.get("page"), item["table"])
            at = groups.get(table_key)
            if at is None:
                at = groups[table_key] = []
                ordered.append(at)
            at.append(item)
        else:
            ordered.append(item)
    require(0 < len(ordered) <= 80, "INVALID_CONTENT", 422)
    title = registration["title"]
    first = ordered[0]
    is_title = not isinstance(first, list) and (
        first.get("document_title") or first["text"].strip() == title
    )
    original_title = _label(first["text"]) if is_title else ""
    if is_title and original_title:
        ordered = ordered[1:]
    issues = []
    for limitation in extracted.limitations[:12]:
        if "nested table" in limitation:
            locator = limitation.removesuffix(": nested table structure unavailable")
            issues.append(
                _issue(
                    NESTED_TABLE,
                    None,
                    f"{locator}의 중첩 표를 별도 표로 재구성하세요.",
                    blocking=True,
                )
            )
        else:
            issues.append(
                _issue(
                    "EXTRACTION_LIMITATION",
                    None,
                    limitation,
                    blocking="without OCR" in limitation,
                )
            )
    if any(
        CALCULATION_REQUIREMENT.search(line.strip())
        and not line.strip().startswith(("예시", "예제", "샘플"))
        for line in extracted.text.splitlines()
    ):
        issues.append(
            _issue(
                "CALCULATION_PLAN_REQUIRED",
                None,
                "원본에서 계산 요구를 찾았습니다. 필요한 입력과 계산 규칙을 지원하는 등록 연산에서 검증하기 전에는 양식을 활성화할 수 없습니다.",
                blocking=True,
            )
        )
    specs = [{**_block("title"), "kind": "fixed", "text": title, "level": "heading"}]
    properties, authored, fields = {}, {}, []
    for number, item in enumerate(ordered, 1):
        field_id = f"entry_{number}"
        if isinstance(item, list):
            block, field_schema, value, table_issues = _table(field_id, item)
            issues.extend(table_issues)
            fields.append(_field(field_id, block["title"], kind="rows"))
        else:
            label = _label(item["text"])
            if not label and fields:
                continue
            label = label or "작성 내용"
            block = {
                **_block(field_id),
                "kind": "field",
                "label": label,
                "binding": {"origin": "authored", "field_id": field_id},
                "level": "paragraph",
            }
            field_schema, value = {"type": "string", "maxLength": 20000}, ""
            fields.append(_field(field_id, label))
        authored[field_id], properties[field_id] = value, field_schema
        specs.append(block)
    require(fields, "INVALID_CONTENT", 422)
    candidate = {
        "definition_format": "flow_v2",
        "template_key": f"{'company' if registration.get('owner_company_id') else 'personal'}_{registration['id'].replace('-', '')}",
        "title": title,
        "catalog_visibility": "template_only",
        "owner": (
            {"kind": "company", "company_id": registration["owner_company_id"]}
            if registration.get("owner_company_id")
            else {"kind": "user", "user_id": registration["owner_id"]}
        ),
        "facts_schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "authored_schema": {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        },
        "scope_schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "fields": fields,
        "writing_guide": "입력 자료로 각 작성 항목을 채웁니다. 원본 양식의 예시 값은 사용하지 않습니다.",
        "calculation_plan": {"mode": "none", "input_roles": [], "outputs": []},
        "document_spec": {
            "page": {
                "size": "A4",
                "orientation": "portrait",
                "margin_pt": 42,
                "header": original_title,
                "footer": "",
                "page_numbers": True,
            },
            "groups": [{"id": "report", "title": title}],
            "blocks": specs,
            "default_style": {
                "font_size_pt": 10,
                "line_height": 1.4,
                "text_align": "left",
            },
        },
        "sample_data": {"facts": {}, "authored": authored, "label": "빈 양식 검증"},
        "asset_keys": [],
        "render_spec": {
            "renderer_key": "flow_html_print_v1",
            "font_manifest_sha256": None,
            "layout_version": 1,
        },
        "source_definition_digest": None,
    }
    validate(SCHEMAS["TemplateDefinition"], candidate)
    return candidate, issues


def reconstruction_requirements(extracted: ExtractedDocument, candidate: dict) -> dict:
    if not extracted.nested_table_headings:
        return {}
    return {
        "headings": [
            sorted({_label(value) for value in headers} - {""})
            for headers in extracted.nested_table_headings
        ],
        "initial_tables": [
            block["id"]
            for block in candidate["document_spec"]["blocks"]
            if block["kind"] == "table"
        ],
    }


def nested_tables_reconstructed(candidate: dict, requirements: dict) -> bool:
    if not requirements:
        return False
    allowed_tables = {
        block["id"]: {block["title"], *(column["title"] for column in block["columns"])}
        for block in candidate["document_spec"]["blocks"]
        if block["kind"] == "table"
        and block["id"] not in requirements["initial_tables"]
        and block["row_source"]["origin"] == "authored"
    }
    # More specific headers must claim a replacement before single-header tables.
    for headings in sorted(
        requirements["headings"], key=lambda values: (-len(values), values)
    ):
        if not headings:
            return False
        replacement = next(
            (
                table_id
                for table_id, labels in allowed_tables.items()
                if set(headings) <= labels
            ),
            None,
        )
        if replacement is None:
            return False
        del allowed_tables[replacement]
    return True


def sample_body(candidate: dict) -> dict:
    return {
        "body_format": BODY_FORMAT,
        "data": {
            "facts": candidate["sample_data"]["facts"],
            "authored": candidate["sample_data"]["authored"],
            "provenance": {},
            "authored_evidence": {},
        },
        "layout_patch": empty_layout(),
        "followups": [],
    }


MANUAL_VALUE = "작성값으로 직접 입력"
CALCULATED_VALUE = "분자·분모와 자료로 계산"


def confirmation_questions(candidate: dict) -> list[dict]:
    """A rate label is not a definition of what should count in its denominator."""
    from app.core.contracts import digest

    labels = [(field["field_id"], field["meaning"]) for field in candidate["fields"]]
    for block in candidate["document_spec"]["blocks"]:
        if block["kind"] != "table" or block["row_source"]["origin"] != "authored":
            continue
        field_id = block["row_source"]["field_id"]
        fixed_columns = {
            column["binding"]["field_id"]
            for column in block["columns"]
            if column["role"] == "fixed" and column["binding"]["kind"] == "row"
        }
        table = candidate["sample_data"]["authored"].get(field_id, {})
        for row in table.get("rows", {}).values():
            labels.extend(
                (field_id, row[column])
                for column in fixed_columns
                if isinstance(row.get(column), str)
            )
    questions = [NEEDS_CONFIRMATION]
    seen = set()
    calculation = candidate["calculation_plan"]
    for field_id, label in labels:
        if calculation["mode"] == "declarative" and field_id in calculation["outputs"]:
            continue
        if (field_id, label) in seen or not (
            label.endswith(("율", "률")) or "비율" in label
        ):
            continue
        seen.add((field_id, label))
        questions.append(
            {
                "id": "ratio_" + digest([field_id, label])[:24],
                "field_id": field_id,
                "prompt": f"‘{label}’을 직접 작성할지 또는 분자·분모와 원자료를 지정해 계산할지 선택하세요.",
                "options": [MANUAL_VALUE, CALCULATED_VALUE],
                "required": True,
            }
        )
    require(len(questions) <= 200, "INVALID_CONTENT", 422)
    return questions
