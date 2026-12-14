"""Source instructions stay distinct from editable campaign inputs."""

import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from app.core.contracts import SCHEMAS, validate
from app.core.template_payload import FLOW_PRINT_LAYOUT, public_template_schema
from app.modules.report.bound_document import bind
from app.modules.report.flow_body import empty_layout
from app.modules.report.flow_generation import _initial_campaign_edits
from app.modules.report.flow_print_layout import validate_profile
from app.modules.report.public_calculations.calculation import definition_binding


def test_source_guidance_keeps_campaign_rows_and_user_trial_inputs():
    root = Path(__file__).resolve().parents[1]
    definition = json.loads(
        (root / "tests/fixtures/reports/D09-02-definition.json").read_text()
    )
    validate(SCHEMAS["TemplateDefinition"], public_template_schema(definition))
    profile = json.loads(
        (root / "app/use_cases/print_layouts/D09-02.json").read_text()
    )["print_layout"]
    validate_profile(profile, definition["document_spec"])
    definition[FLOW_PRINT_LAYOUT] = profile
    body = {"layout_patch": empty_layout(), "data": deepcopy(definition["sample_data"])}
    body["data"]["authored_evidence"] = {}
    body["data"]["authored"]["trial_plan"]["rows"]["primary"]["plan"] = "목표 2%p"
    default_schedule = definition_binding("D09-02")["authored_initialization"][
        "campaign_schedule"
    ]["default"]
    assert (
        _initial_campaign_edits({"document_spec": {"blocks": []}}, default_schedule)
        == default_schedule
    )
    assert (
        _initial_campaign_edits(definition, default_schedule)
        == body["data"]["authored"]["campaign_schedule"]
    )
    body["data"]["authored"]["campaign_schedule"]["rows"]["d0"]["plan"] = (
        "오전 10시 안내"
    )
    before = deepcopy(body)
    document = bind(
        definition,
        body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=True,
    )
    assert body == before
    blocks = {block["id"]: block for block in document["blocks"]}
    for key, label in (("proposal", "핵심 제안"), ("message_draft", "안내 예시")):
        assert blocks[key]["title"] == label and blocks[key]["editable"]
        assert blocks[key]["text"] == ""
    assert blocks["learners"]["text"].endswith(" 명")
    assert blocks["incomplete"]["text"].endswith(" 건")
    assert "최근 활동자 제외" in blocks["source_p01_t0007"]["text"]
    assert (
        "실제 연락 가능 여부와 수강 의무는 미확인입니다."
        in blocks["consent_note"]["text"]
    )
    for field in ("campaign_note", "backtest_note"):
        assert blocks[field]["content_role"] == "fact"
        assert not blocks[field]["editable"]
    support = [
        cell
        for cell in blocks["candidate_cohorts"]["cells"]
        if cell["column_id"] == "support"
    ]
    assert [cell["text"] for cell in support] == [
        "이어하기 링크 1개 제공",
        "짧은 다음 모듈·상담 선택",
        "첫 단계 학습 가이드",
    ]
    assert not any(cell["editable"] for cell in support)
    assert "source_campaign_schedule" not in blocks
    schedule = blocks["campaign_schedule"]
    assert schedule["row_ids"] == ["before", "d0", "d3", "d7_to_30"]
    assert (
        next(
            cell
            for cell in schedule["cells"]
            if cell["row_id"] == "d7_to_30" and cell["column_id"] == "source_stage"
        )["text"]
        == "D7~30"
    )
    trial = blocks["trial_plan"]
    guidance = next(
        cell
        for cell in trial["cells"]
        if cell["row_id"] == "primary" and cell["column_id"] == "guidance"
    )
    entered = next(
        cell
        for cell in trial["cells"]
        if cell["row_id"] == "primary" and cell["column_id"] == "plan"
    )
    assert guidance["text"] == "7일 내 선정 강의 재개율" and not guidance["editable"]
    assert entered["text"] == "목표 2%p" and entered["editable"]
    assert profile["tables"]["trial_plan"]["column_groups"][1]["column_ids"] == [
        "guidance",
        "plan",
    ]
    cells = {
        cell["column_id"]: cell for cell in schedule["cells"] if cell["row_id"] == "d0"
    }
    assert not cells["source_plan"]["editable"]
    assert cells["source_plan"]["text"] == default_schedule["rows"]["d0"]["plan"]
    assert cells["plan"]["editable"] and cells["plan"]["text"] == "오전 10시 안내"
    assert len(profile["tables"]["campaign_schedule"]["column_groups"]) == 3
