"""Load source layouts only for verified public templates in the local registry."""

import json
from pathlib import Path

from app.core.contracts import digest
from app.core.exceptions import AppError, require
from app.core.template_payload import (
    FLOW_PRINT_LAYOUT,
    FLOW_VERIFICATION_METADATA,
    public_template_schema,
)
from app.modules.report.flow_print_layout import (
    validate_chart_reference_bindings,
    validate_profile,
)

_LAYOUT_DIRECTORY = Path(__file__).resolve().parents[2] / "use_cases" / "print_layouts"
_SOURCES = json.loads((_LAYOUT_DIRECTORY / "sources.json").read_text(encoding="utf-8"))
PUBLIC_LAYOUT_SOURCE_HASHES = {
    key: source["pdf_sha256"] for key, source in _SOURCES.items()
}
PUBLIC_LAYOUT_FORM_HASHES = {
    key: source["form_sha256"] for key, source in _SOURCES.items()
}


def load_profile(definition: dict) -> dict | None:
    owner = definition.get("owner")
    if not isinstance(owner, dict) or owner.get("kind") != "public":
        return None

    template_key = definition.get("template_key")
    if not isinstance(template_key, str):
        return None
    source_sha256 = PUBLIC_LAYOUT_SOURCE_HASHES.get(template_key)
    if source_sha256 is None:
        return None

    verification = definition.get(FLOW_VERIFICATION_METADATA)
    if (
        not isinstance(verification, dict)
        or verification.get("source_sha256") != source_sha256
    ):
        return None
    public_definition_sha256 = verification.get(
        "public_definition_sha256", verification.get("definition_sha256")
    )
    require(
        public_definition_sha256 == digest(public_template_schema(definition)),
        "INVALID_STATE",
        409,
        "검증된 공용 양식 정의가 변경되었습니다.",
    )

    path = _LAYOUT_DIRECTORY / f"{template_key}.json"
    try:
        restored = path.parent / "restored" / path.name
        if restored.is_file():
            candidate = json.loads(restored.read_text(encoding="utf-8"))
            if candidate.get("definition_sha256") == public_definition_sha256:
                path = restored
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise AppError(
            "INVALID_STATE", 409, "공용 인쇄 profile을 읽을 수 없습니다."
        ) from error

    require(
        isinstance(data, dict)
        and data.get("source_sha256") == source_sha256
        and isinstance(data.get("print_layout"), dict),
        "INVALID_STATE",
        409,
        "검증된 원본과 공용 인쇄 profile이 일치하지 않습니다.",
    )
    specification = definition.get("document_spec")
    require(
        isinstance(specification, dict),
        "INVALID_STATE",
        409,
        "검증된 공용 양식 구조를 찾을 수 없습니다.",
    )
    try:
        validate_profile(data["print_layout"], specification)
        validate_chart_reference_bindings(
            {**definition, FLOW_PRINT_LAYOUT: data["print_layout"]}
        )
    except AppError as error:
        raise AppError(
            "INVALID_STATE", 409, "공용 인쇄 profile이 양식 구조와 일치하지 않습니다."
        ) from error
    return data["print_layout"]
