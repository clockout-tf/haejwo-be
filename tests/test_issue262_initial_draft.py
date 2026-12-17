import pytest

from app.core.exceptions import AppError
from app.core.template_payload import FLOW_PRINT_LAYOUT, USER_AUTHORED_SECTIONS
from app.modules.report import flow_generation
from app.use_cases.default_catalog import _read_public_catalog


def _definition() -> dict:
    return {
        "definition_format": "flow_v2",
        "template_key": "test_initial_draft",
        "title": "테스트 보고서",
        "owner": {"kind": "private"},
        USER_AUTHORED_SECTIONS: ["author_note"],
        "authored_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "author_note": {"type": "string"},
                "locked_label": {"const": "서버 고정 라벨"},
            },
            "required": ["summary", "author_note", "locked_label"],
            "additionalProperties": False,
        },
        "facts_schema": {
            "type": "object",
            "properties": {
                "show_detail": {
                    "type": "object",
                    "properties": {
                        "status": {"const": "available"},
                        "value": {"type": "boolean"},
                    },
                    "required": ["status", "value"],
                    "additionalProperties": False,
                }
            },
            "additionalProperties": False,
        },
        "fields": [
            {
                "field_id": field_id,
                "origin": "authored",
                "meaning": field_id,
                "required_for_completion": False,
            }
            for field_id in ("summary", "author_note", "locked_label")
        ],
        "sample_data": {"authored": {"summary": "예시", "author_note": "예시"}},
        "writing_guide": "근거가 부족하면 확인 필요라고 씁니다.",
        "document_spec": {"blocks": []},
    }


def test_first_generation_includes_editable_user_authored_fields_only():
    definition = _definition()

    contract = flow_generation.writer_contract(definition, [])

    assert "summary" in contract["authored_schema"]["properties"]
    assert "author_note" in contract["authored_schema"]["properties"]
    assert "author_note" in {field["field_id"] for field in contract["fields"]}
    assert "locked_label" not in contract["authored_schema"]["properties"]
    assert "locked_label" not in contract["authored_schema"]["required"]


def test_approved_flow_definitions_expose_all_nonconstant_authored_fields():
    definitions = [
        definition
        for definition, *_ in _read_public_catalog()[1]
        if definition["definition_format"] == "flow_v2"
    ]

    assert definitions
    for definition in definitions:
        contract = flow_generation.writer_contract(definition, [])
        expected = {
            field["field_id"]
            for field in definition["fields"]
            if field["origin"] == "authored"
            and "const"
            not in definition["authored_schema"]["properties"][field["field_id"]]
        }
        assert set(contract["authored_schema"]["properties"]) == expected
        assert {field["field_id"] for field in contract["fields"]} == expected


def test_d07_sizing_proposal_is_editable_narrative_not_a_server_calculation():
    definitions = {
        definition["template_key"]: definition
        for definition, *_ in _read_public_catalog()[1]
    }
    definition = definitions["D07-02"]
    proposal_field = next(
        field for field in definition["fields"] if field["field_id"] == "sizing_formula"
    )
    block = next(
        block
        for block in definition["document_spec"]["blocks"]
        if block.get("binding", {}).get("field_id") == "sizing_formula"
    )

    contract = flow_generation.writer_contract(definition, [])

    assert proposal_field["origin"] == "authored"
    assert proposal_field["meaning"] == "산정 원칙 (제안)"
    assert (
        definition["authored_schema"]["properties"]["sizing_formula"]["type"]
        == "string"
    )
    assert block["binding"] == {"origin": "authored", "field_id": "sizing_formula"}
    assert "sizing_formula" in contract["authored_schema"]["properties"]
    assert "sizing_formula" not in definition["facts_schema"]["properties"]


def test_inactive_editable_fields_stay_out_of_writer_contract():
    definition = _definition()
    definition["document_spec"]["blocks"] = [
        {
            "id": "detail_block",
            "binding": {"origin": "authored", "field_id": "author_note"},
        }
    ]
    definition[FLOW_PRINT_LAYOUT] = {
        "conditional_visibility": [
            {"field_id": "show_detail", "equals": True, "block_ids": ["detail_block"]}
        ]
    }

    contract = flow_generation.writer_contract(
        definition, [], {"show_detail": {"status": "available", "value": False}}
    )

    assert "author_note" not in contract["authored_schema"]["properties"]


def test_first_generation_stores_authored_draft_and_confirmation_marker():
    definition = _definition()
    result = {
        "values": [
            {
                "field_id": "author_note",
                "value_json": '"확인 필요"',
                "evidence_keys": [],
            },
            {
                "field_id": "summary",
                "value_json": '"자료 기반 초안"',
                "evidence_keys": [],
            },
        ]
    }

    body = flow_generation.generated_body(definition, [], result)

    assert body["data"]["authored"]["author_note"] == "확인 필요"
    assert body["data"]["authored"]["summary"] == "자료 기반 초안"
    assert body["data"]["authored"]["locked_label"] == "서버 고정 라벨"
    assert body["data"]["authored_evidence"] == {}


def test_provider_cannot_write_protected_constant():
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        flow_generation.generated_body(
            _definition(),
            [],
            {
                "values": [
                    {
                        "field_id": "locked_label",
                        "value_json": '"바뀐 라벨"',
                        "evidence_keys": [],
                    }
                ]
            },
        )
