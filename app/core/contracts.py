import hashlib
import json
from pathlib import Path
from threading import Lock

import yaml
from fastapi.encoders import jsonable_encoder
from jsonschema import Draft202012Validator, FormatChecker, validators

from app.core.exceptions import AppError, require

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = yaml.safe_load((ROOT / "docs/openapi.yaml").read_text())
SCHEMAS = CONTRACT["components"]["schemas"]


def resolve(schema: dict) -> dict:
    if "$ref" in schema:
        value = CONTRACT
        for key in schema["$ref"].removeprefix("#/").split("/"):
            value = value[key]
        return value
    return schema


_validated_templates: dict[bytes, None] = {}
_validation_lock = Lock()
_TEMPLATE_CACHE_LIMIT = 128


def _dashboard_reference(validator, reference, instance, schema):
    check = Draft202012Validator.VALIDATORS["$ref"]
    if reference != "#/components/schemas/Template":
        yield from check(validator, reference, instance, schema)
        return

    # 응답 전체가 동일할 때만 성공을 재사용한다. 개인 자료는 저장하지 않는다.
    key = hashlib.sha256(json.dumps(instance, ensure_ascii=False).encode()).digest()
    with _validation_lock:
        if key in _validated_templates:
            return
    for error in check(validator, reference, instance, schema):
        yield error
        return
    with _validation_lock:
        if len(_validated_templates) >= _TEMPLATE_CACHE_LIMIT:
            _validated_templates.pop(next(iter(_validated_templates)))
        _validated_templates[key] = None


_DashboardValidator = validators.extend(
    Draft202012Validator, {"$ref": _dashboard_reference}
)


def _revision_page_validator() -> type:
    section = SCHEMAS["ReportSection"]
    # Only the type of free text affects validity. New constraints disable this shortcut.
    plain_text = (
        section.keys()
        <= {"type", "properties", "required", "additionalProperties", "description"}
        and section["properties"]["text"].keys() <= {"type", "description"}
        and section["properties"]["text"]["type"] == "string"
    )
    # Keep successful keys local to the response.
    checked: set[str] = set()
    check = Draft202012Validator.VALIDATORS["$ref"]

    def validate_section(validator, reference, instance, schema):
        if reference != "#/components/schemas/ReportSection":
            yield from check(validator, reference, instance, schema)
            return
        fields = instance
        if (
            plain_text
            and isinstance(instance, dict)
            and isinstance(instance.get("text"), str)
        ):
            fields = {**instance, "text": ""}
        key = json.dumps(fields, ensure_ascii=False)
        if key in checked:
            return
        for error in check(validator, reference, instance, schema):
            yield error
            return
        if len(checked) < 128:
            checked.add(key)

    return validators.extend(Draft202012Validator, {"$ref": validate_section})


def validate(
    schema: dict, value: object, *, dashboard: bool = False, revision_page: bool = False
) -> None:
    spec = {**schema, "components": CONTRACT["components"]}
    validator = _DashboardValidator if dashboard else Draft202012Validator
    if revision_page:
        validator = _revision_page_validator()
    error = next(
        validator(spec, format_checker=FormatChecker()).iter_errors(value),
        None,
    )
    if error:
        import logging

        logging.getLogger("haejwo").debug("schema mismatch")
        raise AppError(
            "VALIDATION_ERROR",
            422,
            "계약의 입력 형식 또는 필드를 확인하세요.",
            origin="client",
        )


def validate_recipients(recipients: list[dict], limit: int | None = None) -> None:
    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["email"],
            "properties": {"email": SCHEMAS["RecipientInput"]["properties"]["email"]},
        },
    }
    if limit is not None:
        require(type(limit) is int and limit >= 0, "VALIDATION_ERROR", 422)
        schema["maxItems"] = limit
    validate(schema, recipients)


def dto(name: str, row: dict, **extra: object) -> dict:
    values = {**row, **extra}
    schema = SCHEMAS[name]
    return jsonable_encoder(
        {
            k: values.get(k)
            for k in schema.get("properties", {})
            if values.get(k) is not None or k in schema.get("required", [])
        }
    )


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            jsonable_encoder(value),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def page(items: list, query: dict, *, key: str = "id", max_limit: int = 100) -> dict:
    # ponytail: 권한 필터·업무별 정렬 이후 메모리 ID 커서, 대량 조회 부하/정렬 계약 검증 후 SQL 커서로 전환.
    limit = int(query.get("limit", 20))
    if not 1 <= limit <= max_limit:
        raise AppError("VALIDATION_ERROR", 422)
    cursor = query.get("cursor")
    if cursor:
        position = next(
            (i for i, item in enumerate(items) if item.get(key) == cursor), None
        )
        if position is None:
            raise AppError("VALIDATION_ERROR", 422)
        items = items[position + 1 :]
    return {
        "items": items[:limit],
        "next_cursor": items[limit - 1].get(key) if len(items) > limit else None,
    }
