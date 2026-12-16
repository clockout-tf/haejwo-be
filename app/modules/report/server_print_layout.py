"""Resolve private, source-verified PDF layout policies."""

import json
from dataclasses import dataclass
from pathlib import Path

from app.core.exceptions import AppError, require
from app.core.template_payload import FLOW_VERIFICATION_METADATA
from app.modules.report.public_print_layout import PUBLIC_LAYOUT_SOURCE_HASHES

_LAYOUT_DIRECTORY = Path(__file__).with_name("server_print_layouts")
_PUBLIC_LAYOUT_REGISTRY = {
    "D04-02": {
        "file_name": "D04-02.json",
        "source_sha256": PUBLIC_LAYOUT_SOURCE_HASHES["D04-02"],
    },
}


@dataclass(frozen=True)
class PrintLayoutProfile:
    source_sha256: str
    hidden_columns: dict[str, tuple[str, ...]]

    def contract(self) -> dict:
        return {
            "source_sha256": self.source_sha256,
            "hidden_columns": {
                key: list(columns)
                for key, columns in sorted(self.hidden_columns.items())
            },
        }


def load_profile(definition: dict) -> PrintLayoutProfile | None:
    owner = definition.get("owner")
    if not isinstance(owner, dict) or owner.get("kind") != "public":
        return None

    template_key = definition.get("template_key")
    if not isinstance(template_key, str):
        return None
    registry_entry = _PUBLIC_LAYOUT_REGISTRY.get(template_key)
    if registry_entry is None:
        return None

    verification = definition.get(FLOW_VERIFICATION_METADATA)
    if (
        not isinstance(verification, dict)
        or verification.get("source_sha256") != registry_entry["source_sha256"]
    ):
        return None

    path = _LAYOUT_DIRECTORY / registry_entry["file_name"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise AppError(
            "INVALID_STATE", 409, "PDF 출력 profile을 읽을 수 없습니다."
        ) from error

    require(
        isinstance(data, dict)
        and data.get("source_sha256") == registry_entry["source_sha256"],
        "INVALID_STATE",
        409,
        "검증된 원본과 PDF 출력 profile이 일치하지 않습니다.",
    )
    specification = definition.get("document_spec")
    require(
        isinstance(specification, dict)
        and isinstance(specification.get("blocks"), list),
        "INVALID_STATE",
        409,
        "검증된 양식 구조를 찾을 수 없습니다.",
    )
    table_specs = {
        block["id"]: block
        for block in specification["blocks"]
        if isinstance(block, dict)
        and isinstance(block.get("id"), str)
        and block.get("kind") == "table"
    }
    hidden_columns = data.get("hidden_columns", {})
    require(isinstance(hidden_columns, dict), "INVALID_STATE", 409)
    normalized: dict[str, tuple[str, ...]] = {}
    for block_id, column_ids in hidden_columns.items():
        table = table_specs.get(block_id)
        columns = table.get("columns", []) if table else []
        available = {
            column.get("id")
            for column in columns
            if isinstance(column, dict) and isinstance(column.get("id"), str)
        }
        require(
            isinstance(block_id, str)
            and table is not None
            and isinstance(column_ids, list)
            and all(isinstance(column_id, str) for column_id in column_ids)
            and set(column_ids) <= available,
            "INVALID_STATE",
            409,
            "PDF 출력 profile에 없는 표 열을 숨길 수 없습니다.",
        )
        normalized[block_id] = tuple(sorted(set(column_ids)))
    return PrintLayoutProfile(registry_entry["source_sha256"], normalized)


def project_printable_document(
    document: dict, profile: PrintLayoutProfile | None
) -> dict:
    hidden_columns = {
        key: set(columns)
        for key, columns in (profile.hidden_columns.items() if profile else ())
    }
    for block_id, policy in document.get("print_layout", {}).get("tables", {}).items():
        if isinstance(policy, dict):
            hidden_columns.setdefault(block_id, set()).update(
                policy.get("hidden_column_ids", ())
            )
    if not hidden_columns:
        return document

    def project(block: dict) -> dict:
        columns_to_hide = hidden_columns.get(block["id"], set())
        children = block.get("children")
        result = (
            {**block, "children": [project(child) for child in children]}
            if children
            else dict(block)
        )
        if repeat_items := block.get("repeat_items"):
            result["repeat_items"] = [
                {**item, "blocks": [project(child) for child in item["blocks"]]}
                for item in repeat_items
            ]
        if block["kind"] != "table" or not columns_to_hide:
            return result

        visible_column_ids = {
            column["id"]
            for column in block["columns"]
            if column["id"] not in columns_to_hide
        }
        result["columns"] = [
            column for column in block["columns"] if column["id"] in visible_column_ids
        ]
        result["cells"] = [
            cell for cell in block["cells"] if cell["column_id"] in visible_column_ids
        ]
        return result

    return {**document, "blocks": [project(block) for block in document["blocks"]]}
