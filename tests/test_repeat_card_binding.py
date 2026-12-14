"""Bind explicitly styled repeat-card values without changing their authority."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from app.core.exceptions import AppError
from app.modules.report.bound_document import bind
from app.modules.report.flow_body import editable_body, merge_edit
from app.modules.report.flow_print_layout import (
    validate_profile,
    validate_row_cell_bindings,
)

REVISION_ID = "00000000-0000-0000-0000-000000000001"
TEMPLATE_ID = "00000000-0000-0000-0000-000000000002"


def _row_schema(properties):
    return {
        "type": "object",
        "properties": {
            "order": {"type": "array", "items": {"type": "string"}},
            "rows": {
                "type": "object",
                "patternProperties": {
                    "^record-": {
                        "type": "object",
                        "properties": properties,
                        "additionalProperties": False,
                    }
                },
                "additionalProperties": False,
            },
        },
        "required": ["order", "rows"],
        "additionalProperties": False,
    }


def _fact_schema():
    return {
        "type": "object",
        "properties": {
            "value": {"type": "string"},
            "unit": {"type": "string"},
            "status": {"type": "string"},
            "verification": {"type": "string"},
            "evidence_ids": {"type": "array", "items": {"type": "string"}},
        },
    }


def _fact(value, evidence_id):
    return {
        "value": value,
        "unit": "none",
        "status": "available",
        "verification": "source_quoted",
        "evidence_ids": [evidence_id],
    }


def _definition(item_blocks):
    repeat = {
        "id": "cards",
        "kind": "repeat",
        "title": "조치 카드",
        "visibility_group": "main",
        "required_display": True,
        "style": {},
        "row_source": {"origin": "facts", "field_id": "records"},
        "item_blocks": item_blocks,
    }
    return {
        "facts_schema": {
            "type": "object",
            "properties": {
                "records": _row_schema(
                    {
                        "company": _fact_schema(),
                        "status": _fact_schema(),
                    }
                ),
                "overall_status": _fact_schema(),
            },
        },
        "authored_schema": {
            "type": "object",
            "properties": {"judgments": _row_schema({"judgment": {"type": "string"}})},
        },
        "fields": [],
        "document_spec": {
            "page": {
                "size": "A4",
                "orientation": "portrait",
                "margin_pt": 42,
                "header": "",
                "footer": "",
                "page_numbers": False,
            },
            "groups": [{"id": "main", "title": "주요 내용"}],
            "blocks": [repeat],
            "default_style": {},
        },
    }


def _body(*, records=None, judgments=None, overall_status="확인"):
    return {
        "layout_patch": {
            "block_order": [],
            "hidden_block_ids": [],
            "tables": [],
            "styles": [],
        },
        "data": {
            "facts": {
                "records": records or {"order": [], "rows": {}},
                "overall_status": _fact(overall_status, "evidence-status"),
            },
            "authored": {"judgments": judgments or {"order": [], "rows": {}}},
            "provenance": {
                "evidence-company": {
                    "kind": "direct",
                    "refs": [
                        {
                            "kind": "document",
                            "version_id": "00000000-0000-0000-0000-000000000003",
                            "extraction_version": "test-1",
                            "locator": "page-1/company",
                        }
                    ],
                    "value_sha256": "0" * 64,
                },
                "evidence-status": {
                    "kind": "direct",
                    "refs": [
                        {
                            "kind": "document",
                            "version_id": "00000000-0000-0000-0000-000000000003",
                            "extraction_version": "test-1",
                            "locator": "page-1/status",
                        }
                    ],
                    "value_sha256": "1" * 64,
                },
            },
            "authored_evidence": {},
        },
        "body_format": "template_data_v2",
        "followups": [],
    }


def test_repeat_row_and_overlay_bind_with_locked_facts_and_row_edit_target():
    definition = _definition(
        [
            {
                "kind": "field",
                "id": "company",
                "label": "기업명",
                "level": "heading",
                "binding": {"kind": "row", "field_id": "company"},
                "role": "fact",
            },
            {
                "kind": "field",
                "id": "judgment",
                "label": "판단",
                "level": "paragraph",
                "binding": {
                    "kind": "authored_overlay",
                    "field_id": "judgments",
                    "column_id": "judgment",
                },
                "role": "authored",
            },
            {
                "kind": "field",
                "id": "status",
                "label": "현황",
                "level": "caption",
                "binding": {
                    "kind": "field",
                    "ref": {"origin": "facts", "field_id": "overall_status"},
                },
                "role": "fact",
            },
            {
                "kind": "field",
                "id": "note",
                "label": "안내",
                "level": "caption",
                "binding": {"kind": "fixed", "text": "검토 후 저장"},
                "role": "fixed",
            },
        ]
    )
    record_id = "record-1"
    body = _body(
        records={
            "order": [record_id],
            "rows": {
                record_id: {
                    "company": {
                        **_fact("가람기업", "evidence-company"),
                    }
                }
            },
        },
        judgments={"order": [record_id], "rows": {record_id: {"judgment": "유지"}}},
    )

    document = bind(
        definition,
        body,
        revision_id=REVISION_ID,
        template_id=TEMPLATE_ID,
        editable=True,
    )
    repeat = document["blocks"][0]
    assert repeat["children"] == []
    assert [item["id"] for item in repeat["repeat_items"]] == [record_id]
    company, judgment, status, note = repeat["repeat_items"][0]["blocks"]
    assert (company["text"], company["content_role"]) == ("가람기업", "fact")
    assert company["editable"] is False
    assert company["edit_target"] is None
    assert company["evidence_ids"] == ["evidence-company"]
    assert (judgment["text"], judgment["content_role"]) == ("유지", "authored")
    assert judgment["edit_target"] == {
        "kind": "row_cell",
        "field_id": "judgments",
        "row_id": record_id,
        "cell_field_id": "judgment",
    }
    assert judgment["editable"] is True
    assert (status["text"], status["content_role"]) == ("확인", "fact")
    assert status["editable"] is False
    assert (note["text"], note["content_role"]) == ("검토 후 저장", "fixed")
    editable = editable_body(
        {
            "body_format": "template_data_v2",
            "data": body["data"],
            "layout_patch": body["layout_patch"],
            "followups": [],
        }
    )
    assert "facts" not in editable
    assert "가람기업" not in str(editable)


@pytest.mark.parametrize(
    "status,color", [("priority", "#B75C2F"), ("normal", "#007E78")]
)
def test_fact_condition_styles_authored_card_without_changing_edit_authority(
    status, color
):
    definition = _definition(
        [
            {
                "kind": "field",
                "id": "judgment",
                "label": "판단",
                "level": "heading",
                "binding": {
                    "kind": "authored_overlay",
                    "field_id": "judgments",
                    "column_id": "judgment",
                },
                "role": "authored",
                "style": {"foreground": "#007E78", "font_size_pt": 9},
                "style_when": {
                    "fact_field_id": "status",
                    "equals": "priority",
                    "style": {"foreground": "#B75C2F"},
                },
            }
        ]
    )
    body = _body(
        records={
            "order": ["record-1"],
            "rows": {"record-1": {"status": _fact(status, "evidence-status")}},
        },
        judgments={
            "order": ["record-1"],
            "rows": {"record-1": {"judgment": "작성자가 숫자 47까지 수정"}},
        },
    )
    document = bind(
        definition,
        body,
        revision_id=REVISION_ID,
        template_id=TEMPLATE_ID,
        editable=True,
    )
    heading = document["blocks"][0]["repeat_items"][0]["blocks"][0]
    assert heading["style"]["foreground"] == color
    assert heading["text"] == "작성자가 숫자 47까지 수정"
    assert heading["editable"] is True
    assert heading["content_role"] == "authored"
    assert heading["edit_target"] == {
        "kind": "row_cell",
        "field_id": "judgments",
        "row_id": "record-1",
        "cell_field_id": "judgment",
    }
    assert (
        body["data"]["facts"]["records"]["rows"]["record-1"]["status"]["value"]
        == status
    )


def test_repeat_card_fact_values_are_rebuilt_from_the_base_when_saving():
    definition = _definition(
        [
            {
                "kind": "field",
                "id": "company",
                "label": "기업명",
                "level": "heading",
                "binding": {"kind": "row", "field_id": "company"},
                "role": "fact",
            }
        ]
    )
    record_id = "record-1"
    base = _body(
        records={
            "order": [record_id],
            "rows": {record_id: {"company": _fact("가람기업", "evidence-company")}},
        }
    )
    draft = editable_body(base)

    saved = merge_edit(base, draft, definition)
    assert saved["data"]["facts"] == base["data"]["facts"]
    assert (
        saved["data"]["facts"]["records"]["rows"][record_id]["company"]["value"]
        == "가람기업"
    )

    forged_draft = deepcopy(draft)
    forged_draft["facts"] = {"records": {"order": [record_id], "rows": {record_id: {}}}}
    with pytest.raises(AppError) as raised:
        merge_edit(base, forged_draft, definition)
    assert raised.value.info["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize(
    "binding,role",
    [
        ({"kind": "row", "field_id": "company"}, "authored"),
        ({"kind": "row", "field_id": "missing"}, "fact"),
        ({"kind": "unknown"}, "authored"),
        ({"kind": "fixed", "text": "잠금"}, "fact"),
        (
            {"kind": "field", "ref": {"origin": "facts", "field_id": "missing"}},
            "fact",
        ),
        (
            {
                "kind": "authored_overlay",
                "field_id": "judgments",
                "column_id": "missing",
            },
            "authored",
        ),
    ],
)
def test_repeat_binding_rejects_wrong_role_or_undeclared_reference(binding, role):
    definition = _definition(
        [
            {
                "kind": "field",
                "id": "item",
                "label": "값",
                "level": "paragraph",
                "binding": binding,
                "role": role,
            }
        ]
    )
    with pytest.raises(AppError) as raised:
        bind(
            definition,
            _body(),
            revision_id=REVISION_ID,
            template_id=TEMPLATE_ID,
            editable=True,
        )
    assert raised.value.info["code"] == "INVALID_CONTENT"


def test_repeat_style_must_name_repeat_and_is_projected_only_when_visible():
    definition = _definition(
        [
            {
                "kind": "field",
                "id": "company",
                "label": "기업명",
                "level": "paragraph",
                "field_id": "company",
            }
        ]
    )
    profile = {
        "version": 1,
        "rows": [
            {
                "rule_before": {"color": "#CBD2D9", "width_pt": 0.5},
                "regions": [{"width_pct": 100, "block_ids": ["cards"]}],
            }
        ],
        "repeat_styles": {
            "cards": {
                "background": "#F7F9FC",
                "padding_pt": 10,
                "gap_pt": 8,
                "separator_color": "#CBD2D9",
                "separator_width_pt": 0.5,
            }
        },
    }
    validate_profile(profile, definition["document_spec"])
    definition["_flow_print_layout"] = profile
    document = bind(
        definition,
        _body(records={"order": ["record-1"], "rows": {"record-1": {"company": "A"}}}),
        revision_id=REVISION_ID,
        template_id=TEMPLATE_ID,
        editable=False,
    )
    assert document["print_layout"]["repeat_styles"] == profile["repeat_styles"]
    assert document["print_layout"]["rows"][0]["rule_before"] == {
        "color": "#CBD2D9",
        "width_pt": 0.5,
    }
    hidden_document = bind(
        definition,
        _body(records={"order": ["record-1"], "rows": {"record-1": {"company": "A"}}}),
        revision_id=REVISION_ID,
        template_id=TEMPLATE_ID,
        editable=False,
        visible_groups=set(),
    )
    assert hidden_document["blocks"] == []
    assert "repeat_styles" not in hidden_document["print_layout"]

    invalid_profile = deepcopy(profile)
    invalid_profile["repeat_styles"] = {"not-a-repeat": {"gap_pt": 4}}
    with pytest.raises(AppError) as raised:
        validate_profile(invalid_profile, definition["document_spec"])
    assert raised.value.info["code"] == "INVALID_CONTENT"


def test_repeat_child_chart_filters_facts_and_projects_policy_per_parent():
    chart = {
        "kind": "child_chart",
        "id": "amount-chart",
        "title": "일별 금액",
        "style": {},
        "chart_kind": "bar",
        "row_source": {"origin": "facts", "field_id": "points"},
        "x_field": "day",
        "y_fields": ["amount"],
        "size_field": None,
        "series_field": None,
        "x_label": "날짜",
        "y_label": "금액",
        "empty_policy": "empty_message",
        "parent_field_id": "parent_id",
    }
    definition = _definition([chart])
    definition["facts_schema"]["properties"]["points"] = _row_schema(
        {
            "parent_id": _fact_schema(),
            "day": _fact_schema(),
            "amount": _fact_schema(),
        }
    )
    definition["facts_schema"]["properties"]["service_comparison_available"] = {
        "type": "object",
        "properties": {
            "value": {"type": ["boolean", "null"]},
            "unit": {"const": "none"},
            "status": {"type": "string"},
        },
    }
    definition["fields"] = [
        {
            "field_id": "service_comparison_available",
            "origin": "facts",
            "value_type": "boolean",
        }
    ]
    profile = {
        "version": 1,
        "rows": [{"regions": [{"width_pct": 100, "block_ids": ["cards"]}]}],
        "block_styles": {"amount-chart": {"foreground": "#123456"}},
        "charts": {
            "amount-chart": {
                "render_mode": "magnitude_track",
                "value_sign_colors": {"positive": "#007E78", "negative": "#B75C2F"},
                "zero_line": {"color": "#A4AFBA", "width_pt": 0.6},
                "zero_line_binding": "service_comparison_available",
            }
        },
        "repeat_styles": {
            "cards": {
                "rows": [
                    {"regions": [{"width_pct": 100, "block_ids": ["amount-chart"]}]}
                ]
            }
        },
    }
    validate_profile(profile, definition["document_spec"])
    definition["_flow_print_layout"] = profile
    body = _body(
        records={
            "order": ["record-2", "record-1"],
            "rows": {"record-1": {}, "record-2": {}},
        }
    )
    body["data"]["facts"]["points"] = {
        "order": ["point-1a", "point-2a", "point-1b"],
        "rows": {
            "point-1a": {
                "parent_id": _fact("record-1", "evidence-company"),
                "day": _fact("2026-12-01", "evidence-status"),
                "amount": _fact("12", "evidence-status"),
            },
            "point-2a": {
                "parent_id": _fact("record-2", "evidence-company"),
                "day": _fact("2026-12-02", "evidence-status"),
                "amount": _fact("7", "evidence-status"),
            },
            "point-1b": {
                "parent_id": _fact("record-1", "evidence-company"),
                "day": _fact("2026-12-03", "evidence-status"),
                "amount": _fact("19", "evidence-status"),
            },
        },
    }
    body["data"]["facts"]["service_comparison_available"] = _fact(
        True, "evidence-status"
    )

    document = bind(
        definition,
        body,
        revision_id=REVISION_ID,
        template_id=TEMPLATE_ID,
        editable=True,
    )

    repeat = document["blocks"][0]
    assert [item["id"] for item in repeat["repeat_items"]] == [
        "record-2",
        "record-1",
    ]
    first_chart = repeat["repeat_items"][0]["blocks"][0]
    second_chart = repeat["repeat_items"][1]["blocks"][0]
    assert first_chart["kind"] == second_chart["kind"] == "chart"
    assert (
        first_chart["source_block_id"] == second_chart["source_block_id"] == chart["id"]
    )
    assert first_chart["content_role"] == second_chart["content_role"] == "fact"
    assert first_chart["editable"] is second_chart["editable"] is False
    assert first_chart["edit_target"] is second_chart["edit_target"] is None
    assert [point["id"] for point in first_chart["points"]] == ["point-2a"]
    assert [point["id"] for point in second_chart["points"]] == [
        "point-1a",
        "point-1b",
    ]
    assert [point["ys"] for point in second_chart["points"]] == [["12"], ["19"]]
    assert document["print_layout"]["charts"][first_chart["id"]]["point_colors"] == {
        "point-2a": "#007E78"
    }
    assert document["print_layout"]["charts"][first_chart["id"]]["zero_line"] == {
        "color": "#A4AFBA",
        "width_pt": 0.6,
    }
    assert (
        "zero_line_binding" not in document["print_layout"]["charts"][first_chart["id"]]
    )
    assert (
        document["print_layout"]["block_styles"][second_chart["id"]]["foreground"]
        == "#123456"
    )
    assert document["print_layout"]["repeat_styles"]["cards"]["rows"][0]["regions"][0][
        "block_ids"
    ] == ["amount-chart"]

    false_body = deepcopy(body)
    false_body["data"]["facts"]["service_comparison_available"] = _fact(
        False, "evidence-status"
    )
    false_document = bind(
        definition,
        false_body,
        revision_id=REVISION_ID,
        template_id=TEMPLATE_ID,
        editable=False,
    )
    false_chart = false_document["blocks"][0]["repeat_items"][0]["blocks"][0]
    assert (
        "zero_line" not in false_document["print_layout"]["charts"][false_chart["id"]]
    )

    unavailable_body = deepcopy(body)
    unavailable_body["data"]["facts"]["service_comparison_available"] = {
        "value": None,
        "unit": "none",
        "status": "not_observed",
        "verification": "source_quoted",
        "evidence_ids": ["evidence-status"],
    }
    with pytest.raises(AppError) as raised:
        bind(
            definition,
            unavailable_body,
            revision_id=REVISION_ID,
            template_id=TEMPLATE_ID,
            editable=False,
        )
    assert raised.value.info["code"] == "INVALID_CONTENT"


def test_repeat_child_chart_requires_locked_text_parent_key():
    chart = {
        "kind": "child_chart",
        "id": "amount-chart",
        "title": "일별 금액",
        "style": {},
        "chart_kind": "bar",
        "row_source": {"origin": "facts", "field_id": "points"},
        "x_field": "day",
        "y_fields": ["amount"],
        "size_field": None,
        "series_field": None,
        "x_label": "날짜",
        "y_label": "금액",
        "empty_policy": "empty_message",
        "parent_field_id": "missing_parent_id",
    }
    definition = _definition([chart])
    definition["facts_schema"]["properties"]["points"] = _row_schema(
        {"day": _fact_schema(), "amount": _fact_schema()}
    )

    with pytest.raises(AppError) as raised:
        validate_row_cell_bindings(definition)

    assert raised.value.info["code"] == "INVALID_CONTENT"


@pytest.mark.parametrize("template_key", ["D04-01", "D04-04", "D04-05"])
def test_source_card_definitions_and_profiles_validate_the_shared_contract(
    template_key,
):
    root = Path(__file__).resolve().parents[1]
    definition = json.loads(
        (root / f"tests/fixtures/reports/{template_key}-definition.json").read_bytes()
    )
    profile_data = json.loads(
        (root / f"app/use_cases/print_layouts/{template_key}.json").read_bytes()
    )

    validate_row_cell_bindings(definition)
    validate_profile(profile_data["print_layout"], definition["document_spec"])
