"""Keep AI-authored data separate from server facts and input provenance."""

import json
from copy import deepcopy
from typing import TYPE_CHECKING

from app.core.contracts import digest
from app.core.exceptions import AppError, require
from app.core.template_payload import FLOW_PRINT_LAYOUT
from app.modules.report import flow_body
from app.modules.report.public_calculations.initial_layout import (
    assemble_initial_layout,
    initial_writing_cells,
    seed_source_authored_rows,
)
from app.modules.report.public_print_layout import PUBLIC_LAYOUT_SOURCE_HASHES

if TYPE_CHECKING:
    from app.modules.report.calculations import CalculatedFacts


def writer_sources(
    sources: list[dict], calculated: "CalculatedFacts | None"
) -> list[dict]:
    if calculated is None or calculated.writer_locators is None:
        return sources
    return [row for row in sources if row["locator"] in calculated.writer_locators]


def writer_contract(
    definition: dict, sources: list[dict], facts: dict | None = None
) -> dict:
    # Template example content is intentionally omitted from provider inputs.
    from app.modules.report.flow_print_layout import inactive_writing_fields

    # ``x-user-authored-sections`` describes who edits these fields after the
    # initial draft. The first successful generation may draft them once.
    # Fields hidden by the current facts remain outside the writer contract.
    user_fields = inactive_writing_fields(definition, facts or {})
    editable_fields = {
        field["field_id"]
        for field in definition["fields"]
        if field["origin"] == "authored"
    }
    original_authored_schema = definition["authored_schema"]
    writer_properties = {
        key: spec
        for key, spec in original_authored_schema["properties"].items()
        if key in editable_fields and key not in user_fields and "const" not in spec
    }
    authored_schema = {
        **original_authored_schema,
        "properties": writer_properties,
    }
    if "required" in authored_schema:
        authored_schema["required"] = [
            key for key in authored_schema["required"] if key in writer_properties
        ]
    custom_fields = initial_writing_cells(definition, facts or {})
    if custom_fields:
        editable_fields.update(field["field_id"] for field in custom_fields)
        authored_schema = deepcopy(authored_schema)
        for field in custom_fields:
            authored_schema["properties"][field["field_id"]] = {
                "type": "string",
                "maxLength": 20000,
            }
    candidate_selection = {}
    if definition.get("calculation_plan", {}).get("module_key") == "d01-02":
        from app.modules.report.storyboard_sources import writer_candidate_selection

        candidate_selection = {
            field: ids
            for field, ids in writer_candidate_selection(facts or {}).items()
            if field not in user_fields
        }
    writer_facts = facts or {}
    if (
        definition.get("calculation_plan", {})
        .get("parameters", {})
        .get("writer_question_scope")
        == "middle_candidates"
    ):
        selected = {
            identity for ids in candidate_selection.values() for identity in ids
        }
        questions = writer_facts.get("source_questions", {"order": [], "rows": {}})
        writer_facts = {
            **writer_facts,
            "source_questions": {
                "order": [
                    identity for identity in questions["order"] if identity in selected
                ],
                "rows": {
                    identity: row
                    for identity, row in questions["rows"].items()
                    if identity in selected
                },
            },
        }
    return {
        **(
            {"authored_candidate_selection": candidate_selection}
            if candidate_selection
            else {}
        ),
        **(
            {"template_key": definition["template_key"]}
            if FLOW_PRINT_LAYOUT in definition
            else {}
        ),
        "definition_format": "flow_v2",
        "title": definition["title"],
        "authored_schema": authored_schema,
        "fields": [
            row
            for row in [*definition["fields"], *custom_fields]
            if row["origin"] == "authored"
            and row["field_id"] in editable_fields
            and row["field_id"] not in user_fields
        ],
        "writing_guide": definition["writing_guide"],
        "authored_row_sources": [
            {
                "field_id": binding["field_id"],
                "column_id": binding["column_id"],
                "row_source": block["row_source"]["field_id"],
            }
            for block in definition.get("document_spec", {}).get("blocks", [])
            if block.get("row_source", {}).get("origin") == "facts"
            for part in block.get("columns", []) + block.get("item_blocks", [])
            if (binding := part.get("binding", {})).get("kind") == "authored_overlay"
            and binding["field_id"] not in user_fields
        ],
        "facts": writer_facts,
        "evidence": {
            f"s{index}": {
                **{
                    field: source[field]
                    for field in ("kind", "version_id", "locator", "extraction_version")
                },
                "value_sha256": digest(source["text"]),
            }
            for index, source in enumerate(sources, 1)
        },
    }


def _blank_authored(definition: dict) -> dict:
    properties = definition["authored_schema"]["properties"]
    authored = {}
    sample = definition["sample_data"]["authored"]
    for field_id, schema in properties.items():
        if "const" in schema:
            authored[field_id] = deepcopy(schema["const"])
            continue
        if "default" in schema:
            authored[field_id] = deepcopy(schema["default"])
            continue
        if schema.get("type") == "string":
            authored[field_id] = ""
        elif schema.get("type") == "object" and "rows" in schema.get("properties", {}):
            rows = schema["properties"]["rows"].get("properties", {})
            # Preserve only pinned row labels from the schema, not example cells.
            authored[field_id] = {
                "order": list(rows),
                "rows": {
                    key: {
                        name: deepcopy(
                            property_.get("const", property_.get("default", ""))
                        )
                        for name, property_ in spec["properties"].items()
                    }
                    for key, spec in rows.items()
                },
            }
        elif field_id not in definition["authored_schema"].get("required", []):
            continue
        elif field_id in sample and not isinstance(sample[field_id], (str, list, dict)):
            # The generator must fill required numeric/typed fields. A sample number is never used.
            continue
    return authored


def _is_empty_rowset(value: object) -> bool:
    return (
        isinstance(value, dict) and value.get("order") == [] and value.get("rows") == {}
    )


def _has_seeded_rows(value: object) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("order"), list)
        and bool(value["order"])
        and isinstance(value.get("rows"), dict)
    )


def _seed_native_rows(definition: dict, authored: dict) -> None:
    if not (
        definition.get("owner") == {"kind": "public"}
        and definition.get("render_spec", {}).get("renderer_key")
        == "approved-native-flow"
    ):
        return
    for field_id, schema in definition["authored_schema"]["properties"].items():
        seed = schema.get("default")
        rows = authored.get(field_id)
        if not (_has_seeded_rows(seed) and isinstance(rows, dict)):
            continue
        order, values = rows.get("order"), rows.get("rows")
        if not isinstance(order, list) or not isinstance(values, dict):
            continue
        for row_id in seed["order"]:
            if len(order) >= len(seed["order"]):
                break
            if row_id not in values and row_id not in order:
                order.append(row_id)
                values[row_id] = deepcopy(seed["rows"][row_id])


def _seed_native_expense_layout(definition: dict, facts: dict, layout: dict) -> dict:
    if not (
        definition.get("owner") == {"kind": "public"}
        and definition.get("template_key") == "expense_approval"
        and definition.get("render_spec", {}).get("renderer_key")
        == "approved-native-flow"
    ):
        return layout
    seed = (
        definition.get("facts_schema", {})
        .get("properties", {})
        .get("expense_details", {})
        .get("properties", {})
        .get("order", {})
        .get("default")
    )
    source = facts.get("expense_details")
    table = next(
        (
            block
            for block in definition["document_spec"]["blocks"]
            if block["id"] == "expense_items" and block["kind"] == "table"
        ),
        None,
    )
    if not (isinstance(seed, list) and isinstance(source, dict) and table):
        return layout
    order = source.get("order")
    if not isinstance(order, list) or len(order) >= len(seed):
        return layout
    added = []
    used = set(order)
    for index in range(len(seed) - len(order)):
        base = seed[index]
        candidate = base
        suffix = 1
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        added.append(candidate)
        used.add(candidate)
    layout = deepcopy(layout)
    layout["tables"].append(
        {
            "table_id": table["id"],
            "row_order": [*order, *added],
            "column_order": [column["id"] for column in table["columns"]],
            "added_row_ids": added,
            "added_columns": [],
            "custom_cells": [],
        }
    )
    return layout


def _initial_campaign_edits(definition: dict, schedule: dict) -> dict:
    # Older versions use the authored rows themselves as the printed schedule.
    # The merged table already prints the source text in its locked columns.
    if not any(
        block["id"] == "campaign_schedule"
        and block.get("row_source")
        == {"origin": "facts", "field_id": "source_campaign_schedule"}
        for block in definition["document_spec"]["blocks"]
    ):
        return schedule
    return {
        "order": schedule["order"],
        "rows": {key: dict.fromkeys(row, "") for key, row in schedule["rows"].items()},
    }


def generated_body(
    definition: dict,
    sources: list[dict],
    result: dict,
    *,
    facts: dict | None = None,
    provenance: dict | None = None,
    structure_only: bool = False,
) -> dict:
    contract = writer_contract(definition, sources, facts)
    evidence = contract["evidence"]
    authored = _blank_authored(definition)
    layout = flow_body.empty_layout()
    if (
        definition.get("owner") == {"kind": "public"}
        and definition["calculation_plan"]["mode"] == "domain"
    ):
        from app.modules.report.public_calculations.calculation import (
            MODULES,
            definition_binding,
        )

        template_key = definition["template_key"]
        if template_key in MODULES:
            mapping = definition_binding(template_key)
            defaults = mapping["authored_initialization"]
            # A registered revision owns its editable row shape. Do not introduce
            # retired fields or seed an authored table from earlier locked columns.
            properties = definition["authored_schema"]["properties"]
            authored_tables = {
                block["row_source"]["field_id"]
                for block in definition["document_spec"]["blocks"]
                if block["kind"] == "table"
                and block.get("row_source", {}).get("origin") == "authored"
                and any(
                    field["field_id"] == block["row_source"]["field_id"]
                    and field["required_for_completion"]
                    for field in definition["fields"]
                )
            }
            authored.update(
                {
                    name: deepcopy(rule["default"])
                    for name, rule in defaults.items()
                    if name in properties and name not in authored_tables
                }
            )
            if template_key == "D09-02" and "campaign_schedule" in authored:
                authored["campaign_schedule"] = _initial_campaign_edits(
                    definition, authored["campaign_schedule"]
                )
            layout = assemble_initial_layout(definition, mapping, facts or {})
            seed_source_authored_rows(mapping, facts or {}, authored)
    authored_evidence = {}
    stable_provenance = dict(provenance or {})
    require(
        isinstance(result, dict) and result.keys() == {"values"}, "INVALID_CONTENT", 422
    )
    require(
        isinstance(result["values"], list) and len(result["values"]) <= 500,
        "INVALID_CONTENT",
        422,
    )
    required_writer_fields = {
        field["field_id"]
        for field in contract["fields"]
        if field["origin"] == "authored"
        and field["required_for_completion"]
        and field["field_id"] in contract["authored_schema"]["properties"]
    }
    if (
        definition.get("owner") != {"kind": "public"}
        or definition.get("template_key") not in PUBLIC_LAYOUT_SOURCE_HASHES
    ):
        required_writer_fields = set()
    if required_writer_fields and not structure_only:
        require(bool(result["values"]), "REQUIRED_FIELDS_UNCONFIRMED", 422)
    seen = set()
    written_fields = set()
    for entry in result["values"]:
        require(
            isinstance(entry, dict)
            and entry.keys() == {"field_id", "value_json", "evidence_keys"},
            "INVALID_CONTENT",
            422,
        )
        key = entry["field_id"]
        require(
            isinstance(key, str)
            and key in contract["authored_schema"]["properties"]
            and key not in seen,
            "INVALID_CONTENT",
            422,
        )
        require(
            isinstance(entry["value_json"], str)
            and len(entry["value_json"]) <= 400_000,
            "INVALID_CONTENT",
            422,
        )
        try:
            generated_value = json.loads(entry["value_json"])
        except (ValueError, RecursionError) as error:
            raise AppError(
                "INVALID_CONTENT", 422, "작성 결과가 등록한 필드 형식에 맞지 않습니다."
            ) from error
        if _contains_writing(generated_value):
            written_fields.add(key)
        seeded_value = authored.get(key)
        if not (_is_empty_rowset(generated_value) and _has_seeded_rows(seeded_value)):
            authored[key] = generated_value
        require(
            isinstance(entry["evidence_keys"], list)
            and all(
                isinstance(e, str) and e in evidence for e in entry["evidence_keys"]
            ),
            "INVALID_CONTENT",
            422,
        )
        keys = []
        for ref_id in dict.fromkeys(entry["evidence_keys"]):
            ref = evidence[ref_id]
            stable = "e_" + digest(ref)
            stable_provenance[stable] = {
                "kind": "direct",
                "refs": [
                    {
                        field: ref[field]
                        for field in (
                            "kind",
                            "version_id",
                            "locator",
                            "extraction_version",
                        )
                    }
                ],
                "value_sha256": ref["value_sha256"],
            }
            keys.append(stable)
        if keys:
            authored_evidence[key] = keys
        seen.add(key)
    if required_writer_fields and not structure_only:
        require(
            bool(required_writer_fields & written_fields),
            "REQUIRED_FIELDS_UNCONFIRMED",
            422,
        )
    _seed_native_rows(definition, authored)
    layout = _seed_native_expense_layout(definition, facts or {}, layout)
    body = {
        "body_format": flow_body.BODY_FORMAT,
        "data": {
            "facts": facts or {},
            "authored": authored,
            "provenance": stable_provenance,
            "authored_evidence": authored_evidence,
        },
        "layout_patch": layout,
        "followups": [],
    }
    flow_body.validate_body(body, definition)
    return body


def _contains_writing(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        if "rows" in value and "order" in value:
            return any(_contains_writing(row) for row in value["rows"].values())
        return any(
            _contains_writing(item) for key, item in value.items() if key != "story_id"
        )
    if isinstance(value, list):
        return any(_contains_writing(item) for item in value)
    return value is not None


def review_view(body: dict) -> dict:
    """Give the existing inspector and safety scanner authored field identities."""
    if not flow_body.is_flow(body):
        return body
    data = body["data"]
    sections = []
    for key, value in data["authored"].items():
        refs = [
            ref
            for evidence_id in data["authored_evidence"].get(key, [])
            for ref in data["provenance"][evidence_id].get("refs", [])
        ]
        sections.append(
            {
                "id": key,
                "title": key,
                "text": value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False),
                "source_refs": refs,
                "tables": [],
            }
        )
    return {
        "sections": sections,
        "facts": data["facts"],
        "followups": body["followups"],
    }
