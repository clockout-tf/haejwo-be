"""Completion must check the authored cells associated with source rows."""

import json
from pathlib import Path

import pytest

from app.core.exceptions import AppError
from app.modules.report.flow_body import (
    _required_public_rows,
    _validate_storyboard_sources,
)
from app.modules.report.flow_generation import generated_body


def definition(template_key):
    path = (
        Path(__file__).parent / "fixtures/reports" / f"{template_key}-definition.json"
    )
    template = json.loads(path.read_bytes())
    for field in template["fields"]:
        if field["origin"] == "authored":
            field["required_for_completion"] = True
    return template


def test_repeat_requires_each_mapped_column_even_when_another_cell_has_text():
    data = {
        "facts": {"source_reference_cards": {"order": ["doc"]}},
        "authored": {
            "morning_notes_heading": {"rows": {"doc": {"heading": "관측"}}},
            "morning_notes_interpretation": {
                "rows": {"doc": {"interpretation": "검토"}}
            },
            "morning_notes_check": {"rows": {"doc": {"other": "확인"}}},
        },
    }
    with pytest.raises(AppError):
        _required_public_rows(definition("D04-01"), data)
    data["authored"]["morning_notes_check"]["rows"]["doc"] = {"check": "근거 대조"}
    _required_public_rows(definition("D04-01"), data)


def test_weekly_review_checks_each_document_but_accepts_zero_documents():
    data = {"facts": {"documents": {"order": []}}, "authored": {}}
    assert _required_public_rows(definition("D04-02"), data) == {"document_analysis"}
    data["facts"]["documents"]["order"] = ["doc-1"]
    with pytest.raises(AppError):
        _required_public_rows(definition("D04-02"), data)
    data["authored"]["document_analysis"] = {
        "rows": {"doc-1": {"theme": "시장", "judgment": " "}}
    }
    with pytest.raises(AppError):
        _required_public_rows(definition("D04-02"), data)
    data["authored"]["document_analysis"]["rows"]["doc-1"]["judgment"] = "검토"
    _required_public_rows(definition("D04-02"), data)


def test_programming_requires_cells_for_each_source_row():
    data = {
        "facts": {"programming_rows": {"order": ["a"]}, "plan_basis": {"order": []}},
        "authored": {"programming_directions": {"rows": {"a": {"direction": ""}}}},
    }
    with pytest.raises(AppError):
        _required_public_rows(definition("D09-01"), data)
    data["authored"]["programming_directions"]["rows"]["a"]["direction"] = "확대"
    _required_public_rows(definition("D09-01"), data)


@pytest.mark.parametrize("template_key", ["D04-02", "D08-01", "D05-05"])
def test_empty_generation_fails_but_registration_can_check_structure(
    monkeypatch, template_key
):
    from app.modules.report import flow_generation

    monkeypatch.setattr(flow_generation.flow_body, "validate_body", lambda *_: None)
    template = {
        "owner": {"kind": "public"},
        "template_key": template_key,
        "calculation_plan": {"mode": "none"},
        "title": "보고서",
        "fields": [
            {
                "origin": "authored",
                "field_id": "summary",
                "required_for_completion": True,
            }
        ],
        "authored_schema": {"properties": {"summary": {"type": "string"}}},
        "sample_data": {"authored": {}},
        "writing_guide": "",
    }
    with pytest.raises(AppError):
        generated_body(template, [], {"values": []})
    generated_body(template, [], {"values": []}, structure_only=True)
    with pytest.raises(AppError):
        generated_body(
            template,
            [],
            {
                "values": [
                    {"field_id": "summary", "value_json": '" "', "evidence_keys": []}
                ]
            },
        )


def test_storyboard_selection_rejects_ids_outside_actual_sources():
    template = {
        "template_key": "D01-02",
        "document_spec": {
            "blocks": [
                {
                    "id": "storyboards",
                    "row_source": {"origin": "authored", "field_id": "storyboards"},
                }
            ]
        },
    }
    facts = {"source_questions": {"order": ["question-1"]}}
    authored = {
        "storyboards": {"order": ["question-1"]},
        "story_steps": {"rows": {"step": {"story_id": "question-1"}}},
    }
    _validate_storyboard_sources(template, facts, authored)
    authored["storyboards"]["order"] = ["unknown"]
    with pytest.raises(AppError):
        _validate_storyboard_sources(template, facts, authored)
    authored["storyboards"]["order"] = ["question-1"]
    authored["story_steps"]["rows"]["step"]["story_id"] = "unknown"
    with pytest.raises(AppError):
        _validate_storyboard_sources(template, facts, authored)
