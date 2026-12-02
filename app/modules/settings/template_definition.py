"""Registration rules for private report template configuration."""

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from app.core.exceptions import AppError, require
from app.platform.docx_output import DOCX_MAPPING

REPORT_BODY_SCHEMA = "x-report-body-schema"
REPORT_APPROVAL_SCHEMA = "x-report-approval-schema"
USER_AUTHORED_SECTIONS = "x-user-authored-sections"
PRIVATE_TEMPLATE_KEYS = {
    DOCX_MAPPING,
    REPORT_BODY_SCHEMA,
    REPORT_APPROVAL_SCHEMA,
    USER_AUTHORED_SECTIONS,
}


def validate_template_definition(schema: dict, section_ids: set[str]) -> None:
    user_sections = schema.get(USER_AUTHORED_SECTIONS, [])
    require(
        isinstance(user_sections, list)
        and all(isinstance(item, str) and item in section_ids for item in user_sections)
        and len(set(user_sections)) == len(user_sections),
        "VALIDATION_ERROR",
        422,
        "직접 작성 항목은 양식에 정의된 항목 ID여야 합니다.",
    )
    for name in (REPORT_BODY_SCHEMA, REPORT_APPROVAL_SCHEMA):
        if name in schema:
            _validate_inline_schema(schema[name])


def _validate_inline_schema(body_schema: object) -> None:
    require(isinstance(body_schema, dict), "VALIDATION_ERROR", 422)
    try:
        Draft202012Validator.check_schema(body_schema)
    except SchemaError:
        raise AppError(
            "VALIDATION_ERROR", 422, "보고서 검증 스키마를 확인하세요."
        ) from None
    pending = [body_schema]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            require(
                not {"$ref", "$dynamicRef", "$recursiveRef"} & node.keys(),
                "VALIDATION_ERROR",
                422,
                "보고서 검증 스키마는 참조 없이 등록해야 합니다.",
            )
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)


def template_writing_guide(original: bytes) -> str:
    try:
        guide = original.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise AppError(
            "INVALID_CONTENT", 422, "MD 작성 기준은 UTF-8이어야 합니다."
        ) from None
    require(
        bool(guide.strip()), "INVALID_CONTENT", 422, "MD 작성 기준이 비어 있습니다."
    )
    return guide
