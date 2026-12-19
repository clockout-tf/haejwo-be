import json
from pathlib import Path

from app.modules.report import bound_document
from app.modules.report.service import _flow_output_snapshot


def _d11_01_definition():
    path = (
        Path(__file__).resolve().parents[1]
        / "app/data/default_catalog/public/D11-01.json"
    )
    return json.loads(path.read_text())


def _revision(definition, visible_groups):
    return {
        "id": "revision-1",
        "version_no": 1,
        "template_id": "template-1",
        "template_key": "D11-01",
        "title": "가상 비용 개요",
        "owner_id": "owner-1",
        "owner_company_id": None,
        "expires_at": None,
        "body": {
            "body_format": "template_data_v2",
            "data": {"facts": {}, "authored": {}, "authored_evidence": {}},
            "layout_patch": {
                "block_order": [],
                "hidden_block_ids": [],
                "tables": [],
                "styles": [],
            },
            "followups": [],
        },
        "delivery_config": {
            "recipients": [
                {
                    "email": "recipient@example.test",
                    "visible_section_ids": visible_groups,
                }
            ]
        },
    }


def _snapshot(monkeypatch, definition, groups):
    # The fixture has empty facts; exercise real block projection without
    # weakening the production BoundDocument contract.
    monkeypatch.setattr(bound_document, "validate", lambda schema, value: None)
    return _flow_output_snapshot(
        _revision(definition, groups), "가상 작성자", definition, "review"
    )


def test_d11_01_definition_has_four_independent_groups_and_keeps_service_content_together():
    definition = _d11_01_definition()
    groups = {group["id"] for group in definition["document_spec"]["groups"]}
    blocks = {block["id"]: block for block in definition["document_spec"]["blocks"]}

    assert groups == {
        "overall_cost_summary",
        "project_costs",
        "service_costs",
        "other_details",
    }
    assert blocks["service_composition"]["visibility_group"] == "service_costs"
    assert blocks["service_comparison"]["visibility_group"] == "service_costs"
    assert blocks["teams_heading"]["visibility_group"] == "other_details"
    assert blocks["teams"]["visibility_group"] == "other_details"
    assert blocks["projects"]["visibility_group"] == "project_costs"


def test_d11_01_flow_pdf_projects_summary_and_projects_without_other_groups(
    monkeypatch,
):
    definition = _d11_01_definition()
    [_, approval], [_, recipient] = _snapshot(
        monkeypatch,
        definition,
        ["overall_cost_summary", "project_costs"],
    )["projections"]

    approval_groups = {group["id"] for group in approval["groups"]}
    recipient_groups = {group["id"] for group in recipient["groups"]}
    recipient_block_groups = {
        block["visibility_group"] for block in recipient["blocks"]
    }

    assert approval_groups == {
        "overall_cost_summary",
        "project_costs",
        "service_costs",
        "other_details",
    }
    assert recipient_groups == {"overall_cost_summary", "project_costs"}
    assert recipient_block_groups == {"overall_cost_summary", "project_costs"}
    assert "projects" in {block["id"] for block in recipient["blocks"]}
    assert "service_composition" not in {block["id"] for block in recipient["blocks"]}
    assert "teams" not in {block["id"] for block in recipient["blocks"]}


def test_d11_01_service_group_keeps_composition_rank_and_comparison_together(
    monkeypatch,
):
    definition = _d11_01_definition()
    [_, _approval], [_, recipient] = _snapshot(
        monkeypatch, definition, ["service_costs"]
    )["projections"]

    visible_block_ids = {block["id"] for block in recipient["blocks"]}
    assert {"service_composition", "service_comparison"} <= visible_block_ids
    assert "teams" not in visible_block_ids
    assert "teams_heading" not in visible_block_ids
    assert "projects" not in visible_block_ids
    assert "environments" not in visible_block_ids
