import json
from copy import deepcopy
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader

from app.modules.report import bound_document
from app.modules.report.flow_pdf import render
from app.modules.report.renderer import PdfRenderer
from app.modules.report.service import _flow_output_snapshot


def _d11_01_definition():
    path = (
        Path(__file__).resolve().parents[1]
        / "app/data/default_catalog/public/D11-01.json"
    )
    return json.loads(path.read_text())


def _revision(definition, visible_groups, *, facts=None):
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
            "data": {
                "facts": facts if facts is not None else {},
                "authored": {},
                "authored_evidence": {},
            },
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


def _snapshot(monkeypatch, definition, groups, *, facts=None):
    # Exercise real projection with virtual catalog facts without weakening
    # the production BoundDocument contract.
    monkeypatch.setattr(bound_document, "validate", lambda schema, value: None)
    revision = _revision(definition, groups, facts=facts)
    return _flow_output_snapshot(revision, "가상 작성자", definition, "review")


def test_d11_01_정의는_네_그룹을_분리하고_서비스_구성을_함께_둔다():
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


def test_d11_01_요약과_프로젝트만_선택한_pdf에서_다른_그룹을_숨긴다(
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


def test_d11_01_서비스_pdf는_팀_비용을_숨기고_승인_pdf는_전체를_유지한다(
    monkeypatch,
):
    definition = _d11_01_definition()
    facts = deepcopy(definition["sample_data"]["facts"])
    facts["teams_points"]["rows"]["synthetic"]["label"]["value"] = (
        "수신자 비공개 팀 비용"
    )
    facts["teams_points"]["rows"]["synthetic"]["display_label"]["value"] = (
        "수신자 비공개 팀 비용 (100.0%)"
    )
    facts["teams_points"]["rows"]["synthetic"]["cost"]["value"] = "987654321"
    [_, approval], [_, recipient] = _snapshot(
        monkeypatch, definition, ["service_costs"], facts=facts
    )["projections"]

    visible_block_ids = {block["id"] for block in recipient["blocks"]}
    assert {"service_composition", "service_comparison"} <= visible_block_ids
    assert "teams" not in visible_block_ids
    assert "teams_heading" not in visible_block_ids
    assert "projects" not in visible_block_ids
    assert "environments" not in visible_block_ids

    renderer = PdfRenderer(
        "app/fonts/NotoSansKR-Regular.ttf", "app/fonts/NotoSansKR-Bold.ttf"
    )
    recipient_pdf = render(
        renderer,
        "가상 비용 개요",
        recipient,
        print_profile=None,
    )
    approval_pdf = render(
        renderer,
        "가상 비용 개요",
        approval,
        print_profile=None,
    )
    recipient_text = "\n".join(
        page.extract_text() or "" for page in PdfReader(BytesIO(recipient_pdf)).pages
    )
    approval_text = "\n".join(
        page.extract_text() or "" for page in PdfReader(BytesIO(approval_pdf)).pages
    )

    assert "서비스별 비용 구성" in recipient_text
    assert "서비스별 직전 달력월 증감" in recipient_text
    assert "팀별 비용 순위" not in recipient_text
    assert "수신자 비공개 팀 비용" not in recipient_text
    assert "987654321" not in recipient_text
    assert "환경별 비용" not in recipient_text
    assert "팀별 비용 순위" in approval_text
    assert "수신자 비공개 팀 비용" in approval_text
    assert "987654321" in approval_text
    assert "환경별 비용" in approval_text
