"""Generate a blank form from report structure without reading content values."""

from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING

from docx import Document

from app.core.exceptions import require
from app.modules.auth import authorize_company
from app.modules.report import flow_body, flow_definition, report_by_id, revision_by_id
from app.modules.settings import template_by_id
from app.platform.database.store import UnitOfWork
from app.use_cases.template_registrations import fork_original

if TYPE_CHECKING:
    from app.bootstrap import Runtime


@dataclass(frozen=True)
class FormPart:
    label: str
    columns: tuple[str, ...] = ()


def _table_columns(block: dict, patch: dict) -> tuple[str, ...]:
    columns = {
        column["id"]: column["title"]
        for column in block["columns"]
        if column["role"] in {"authored", "static"}
    }
    columns.update(
        {column["id"]: column["title"] for column in patch.get("added_columns", [])}
    )
    return tuple(
        columns[key] for key in patch.get("column_order") or columns if key in columns
    )


def _flow_structure(definition: dict, layout: dict) -> list[FormPart]:
    blocks = {block["id"]: block for block in definition["document_spec"]["blocks"]}
    hidden = set(layout["hidden_block_ids"])
    patches = {item["table_id"]: item for item in layout["tables"]}
    structure = []
    for key in layout["block_order"] or blocks:
        if key in hidden:
            continue
        block = blocks[key]
        kind = block["kind"]
        if kind == "field" and block["binding"]["origin"] == "authored":
            structure.append(FormPart(block["label"]))
        if kind == "table" and block["row_source"]["origin"] == "authored":
            if columns := _table_columns(block, patches.get(key, {})):
                structure.append(FormPart(block["title"], columns))
        if kind == "repeat" and block["row_source"]["origin"] == "authored":
            for item in block["item_blocks"]:
                if item["kind"] == "field":
                    structure.append(FormPart(item["label"]))
                elif item["row_source"]["origin"] == "authored":
                    if columns := _table_columns(item, {}):
                        structure.append(FormPart(item["title"], columns))
    return structure


def _legacy_structure(u: UnitOfWork, revision: dict) -> list[FormPart]:
    if revision["template_id"]:
        template = template_by_id(
            u,
            revision["template_id"],
            revision["owner_id"],
            company_id=revision["owner_company_id"],
        )
        if sections := template["schema"].get("sections"):
            return [
                FormPart(
                    (section.get("title") if isinstance(section, dict) else None)
                    or f"항목 {index}"
                )
                for index, section in enumerate(sections, 1)
            ]
    return [
        FormPart(f"항목 {index}")
        for index, _ in enumerate(revision["body"].get("sections", []), 1)
    ]


def _blank_document(title: str, structure: list[FormPart]) -> bytes:
    require(structure, "INVALID_CONTENT", 422, "복제할 작성 구조가 없습니다.")
    document = Document()
    document.add_heading(title, level=0)
    for part in structure:
        if not part.columns:
            document.add_paragraph(part.label)
        else:
            table = document.add_table(rows=3, cols=len(part.columns))
            table.rows[0].cells[0].merge(table.rows[0].cells[-1]).text = part.label
            for cell, label in zip(table.rows[1].cells, part.columns, strict=True):
                cell.text = label
    content = BytesIO()
    document.save(content)
    return content.getvalue()


def fork(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: "Runtime"
) -> dict:
    revision = revision_by_id(u, body["revision_id"])
    owner = body["owner"]
    destination = owner.get("company_id")
    if existing_company := revision["owner_company_id"]:
        require(destination == existing_company, "RESOURCE_NOT_FOUND", 404)
    else:
        require(revision["owner_id"] == actor, "RESOURCE_NOT_FOUND", 404)
        if destination:
            require(body["confirm_company_copy"], "INVALID_STATE")
    if destination:
        authorize_company(u, destination, actor, admin=True, write=True)
    else:
        require(owner == {"kind": "user", "user_id": actor}, "RESOURCE_NOT_FOUND", 404)
    report = report_by_id(u, revision["report_id"], lock=True)
    require(
        revision["id"] == body["expected_revision_id"] == report["latest_revision_id"],
        "REVISION_CONFLICT",
    )
    title = body["title"].strip()
    require(title, "INVALID_CONTENT", 422)
    if flow_body.is_flow(revision["body"]):
        structure = _flow_structure(
            flow_definition(u, revision), revision["body"]["layout_patch"]
        )
    else:
        structure = _legacy_structure(u, revision)
    return fork_original(
        u,
        app,
        actor,
        destination,
        title,
        _blank_document(title, structure),
        revision["expires_at"],
    )
