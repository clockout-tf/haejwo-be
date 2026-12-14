"""확정 자료의 계산과 편집 표현 사이 경계를 확인한다."""

import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError

FIXTURES = Path(__file__).with_name("fixtures") / "reports"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_bytes())


def _editable(body: dict) -> dict:
    return {
        "body_format": "template_data_v2",
        "authored": deepcopy(body["data"]["authored"]),
        "authored_evidence": body["data"]["authored_evidence"],
        "layout_patch": body["layout_patch"],
        "followups": body["followups"],
    }


def test_문장_속_숫자와_작성값을_바꿔도_서버_사실과_근거는_그대로다():
    from app.modules.report.flow_body import merge_edit

    body, definition = _fixture("personal_fixture_body"), _fixture("personal_fixture")
    draft = _editable(body)
    draft["authored"]["analysis"] = "다음 보고는 13건을 예상합니다."
    merged = merge_edit(body, draft, definition)
    assert merged["data"]["facts"] == body["data"]["facts"]
    assert merged["data"]["provenance"] == body["data"]["provenance"]
    assert merged["data"]["authored"]["analysis"] == "다음 보고는 13건을 예상합니다."


def test_작성자가_사실값이나_허용되지_않은_근거를_제출하면_거절한다():
    from app.modules.report.flow_body import merge_edit

    body, definition = _fixture("personal_fixture_body"), _fixture("personal_fixture")
    draft = _editable(body)
    with pytest.raises(AppError) as forbidden:
        merge_edit(body, {**draft, "facts": {}}, definition)
    assert forbidden.value.status == 422
    draft["authored_evidence"] = {"analysis": ["not_from_the_report"]}
    with pytest.raises(AppError) as forbidden:
        merge_edit(body, draft, definition)
    assert forbidden.value.status == 422


def test_완료_시_계산_사실_표의_원본_행과_열을_유지한다():
    from app.modules.report.flow_body import _require_completion_fields

    table = {
        "id": "b_records",
        "kind": "table",
        "required_display": False,
        "row_source": {"origin": "facts", "field_id": "records"},
        "columns": [{"id": "published", "role": "fact"}],
    }
    definition = {"fields": [], "document_spec": {"blocks": [table]}}
    body = {
        "data": {
            "facts": {
                "records": {
                    "order": ["r1", "r2"],
                    "rows": {"r1": {}, "r2": {}},
                }
            }
        },
        "layout_patch": {
            "hidden_block_ids": [],
            "tables": [
                {
                    "table_id": "b_records",
                    "row_order": ["r1"],
                    "column_order": ["published"],
                }
            ],
        },
    }

    with pytest.raises(AppError) as omitted_row:
        _require_completion_fields(body, definition)
    assert omitted_row.value.status == 422

    body["layout_patch"]["tables"][0]["row_order"] = ["r1", "r2"]
    body["layout_patch"]["tables"][0]["column_order"] = []
    with pytest.raises(AppError) as omitted_column:
        _require_completion_fields(body, definition)
    assert omitted_column.value.status == 422


def test_동일_문서에서_계산은_잠기고_열람_응답은_작성_좌표를_노출하지_않는다():
    from app.modules.report.bound_document import bind

    body, definition = _fixture("personal_fixture_body"), _fixture("personal_fixture")
    ids = {"revision_id": str(uuid4()), "template_id": str(uuid4())}
    editor = bind(definition, body, **ids, editable=True)
    validate(SCHEMAS["BoundDocument"], editor)
    blocks = {block["id"]: block for block in editor["blocks"]}
    assert "80" in blocks["b_completion_rate"]["text"]
    assert blocks["b_completion_rate"]["content_role"] == "fact"
    assert blocks["b_analysis"]["content_role"] == "authored"
    assert blocks["b_analysis"]["editable"]
    assert blocks["b_completion_rate"]["edit_target"] is None
    assert blocks["b_analysis"]["edit_target"] == {
        "kind": "field",
        "field_id": "analysis",
    }
    viewer = bind(definition, body, **ids, editable=False, visible_groups={"summary"})
    validate(SCHEMAS["BoundDocument"], viewer)
    assert all("content_role" not in block for block in viewer["blocks"])
    assert viewer["document_digest"] != editor["document_digest"]
    assert all(
        not block["editable"] and block["edit_target"] is None
        for block in viewer["blocks"]
    )
    assert all(not block["evidence_ids"] for block in viewer["blocks"])


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("0", "#36856B"),
        ("24.99", "#36856B"),
        ("25", "#BF7621"),
        ("49.99", "#BF7621"),
        ("50", "#BC483D"),
        ("74.99", "#BC483D"),
        ("75", "#8C2D42"),
        ("100", "#8C2D42"),
    ],
)
def test_numeric_block_foreground_uses_raw_decimal_boundaries(raw_value, expected):
    from decimal import Decimal

    from app.modules.report.flow_print_layout import numeric_block_foreground

    profile = {
        "block_value_colors": {
            "risk": {
                "field_id": "risk",
                "ranges": [
                    {"min": 0, "max": 25, "color": "#36856B"},
                    {"min": 25, "max": 50, "color": "#BF7621"},
                    {"min": 50, "max": 75, "color": "#BC483D"},
                    {"min": 75, "max": None, "color": "#8C2D42"},
                ],
                "unavailable_color": "#8297A5",
            }
        }
    }
    facts = {
        "risk": {
            "value": Decimal(raw_value),
            "unit": "percent",
            "status": "available",
        }
    }
    original_facts = deepcopy(facts)

    assert numeric_block_foreground(profile, "risk", facts) == expected
    assert numeric_block_foreground({}, "risk", facts) is None
    assert numeric_block_foreground(profile, "undeclared", facts) is None
    assert facts == original_facts


@pytest.mark.parametrize(
    "facts",
    [
        {"risk": {"value": None, "unit": "percent", "status": "not_observed"}},
        {"risk": {"value": None, "unit": "percent", "status": "missing"}},
        {},
    ],
)
def test_numeric_block_foreground_uses_unavailable_color_without_fact_values(facts):
    from app.modules.report.flow_print_layout import numeric_block_foreground

    profile = {
        "block_value_colors": {
            "risk": {
                "field_id": "risk",
                "ranges": [{"min": 0, "max": None, "color": "#36856B"}],
                "unavailable_color": "#8297A5",
            }
        }
    }
    original_facts = deepcopy(facts)

    assert numeric_block_foreground(profile, "risk", facts) == "#8297A5"
    assert facts == original_facts


def test_numeric_block_foreground_is_base_style_and_user_style_wins():
    from app.core.template_payload import FLOW_PRINT_LAYOUT
    from app.modules.report.bound_document import bind

    body, definition = _fixture("personal_fixture_body"), _fixture("personal_fixture")
    profile = {
        "version": 1,
        "block_value_colors": {
            "b_completion_rate": {
                "field_id": "completion_rate",
                "ranges": [
                    {"min": 0, "max": 25, "color": "#36856B"},
                    {"min": 25, "max": 50, "color": "#BF7621"},
                    {"min": 50, "max": 75, "color": "#BC483D"},
                    {"min": 75, "max": None, "color": "#8C2D42"},
                ],
                "unavailable_color": "#8297A5",
            }
        },
    }
    definition[FLOW_PRINT_LAYOUT] = profile
    facts_before = deepcopy(body["data"]["facts"])
    provenance_before = deepcopy(body["data"].get("provenance"))
    ids = {"revision_id": str(uuid4()), "template_id": str(uuid4())}

    base = bind(definition, body, **ids, editable=True)
    base_blocks = {block["id"]: block for block in base["blocks"]}
    assert base_blocks["b_completion_rate"]["style"]["foreground"] == "#8C2D42"
    assert "block_value_colors" not in base["print_layout"]

    body["layout_patch"]["styles"] = [
        {
            "target": {"kind": "block", "block_id": "b_completion_rate"},
            "style": {"foreground": "#123456"},
        }
    ]
    edited = bind(definition, body, **ids, editable=True)
    edited_blocks = {block["id"]: block for block in edited["blocks"]}
    assert edited_blocks["b_completion_rate"]["style"]["foreground"] == "#123456"
    assert body["data"]["facts"] == facts_before
    assert body["data"].get("provenance") == provenance_before


def test_bound_document_without_numeric_palette_keeps_legacy_style_projection():
    from app.modules.report.bound_document import bind

    body, definition = _fixture("personal_fixture_body"), _fixture("personal_fixture")
    ids = {"revision_id": str(uuid4()), "template_id": str(uuid4())}
    document = bind(definition, body, **ids, editable=True)
    blocks = {block["id"]: block for block in document["blocks"]}
    completion_spec = next(
        block
        for block in definition["document_spec"]["blocks"]
        if block["id"] == "b_completion_rate"
    )

    assert "print_layout" not in document
    assert blocks["b_completion_rate"]["style"] == {
        **definition["document_spec"].get("default_style", {}),
        **completion_spec["style"],
    }
