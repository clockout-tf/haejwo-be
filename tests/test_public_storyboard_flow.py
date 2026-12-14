"""D01-02 uses live question inputs and editable variable-length storyboards."""

import hashlib
import json
from copy import deepcopy
from datetime import datetime
from io import BytesIO
from os import environ
from pathlib import Path
from zipfile import ZipFile

import pytest
from pypdf import PdfReader

from app.core.exceptions import AppError
from app.core.template_payload import FLOW_PRINT_LAYOUT, USER_AUTHORED_SECTIONS
from app.modules.report import bound_document, flow_generation, storyboard_sources
from app.modules.report.calculations import PreparedInput
from app.modules.report.flow_pdf import render as render_flow_pdf
from app.modules.report.flow_print_layout import validate_profile
from app.modules.report.renderer import PdfRenderer
from app.use_cases.public_flow_templates import (
    _validate_user_authored_fields,
    register_verified,
)
from tests.fixtures.pdf_fonts import pdf_font_paths
from tests.test_poc_company import company_case
from tests.test_poc_registered_calculation import FIXTURES, _call
from tests.test_public_flow_template import PERIOD, _export, _generate_report

__all__ = ["company_case"]

DEFINITION_PATH = Path(
    environ.get(
        "HAEJWO_POC_D01_DEFINITION",
        FIXTURES / "D01-02-definition.json",
    )
)
DEFINITION = json.loads(DEFINITION_PATH.read_bytes())
D01_SOURCE_VERSION_ID = "00000000-0000-0000-0000-000000000003"
D01_REVISION_ID = "00000000-0000-0000-0000-000000000004"
D01_TEMPLATE_ID = "00000000-0000-0000-0000-000000000005"
D01_SCOPE_START = datetime.fromisoformat(PERIOD["period_start"])
D01_SCOPE_END = datetime.fromisoformat(PERIOD["period_end"])


def _example() -> list[dict]:
    return [
        {
            "id": f"edu-q-{index:02d}",
            "subject": "공학",
            "grade_level": "중1",
            "question_type": "개념 확인",
            "input_text": f"{index}번 표에서 값의 변화를 설명하세요.",
            "is_trap_question": index == 13,
        }
        for index in range(1, 16)
    ]


def _source_question_display_order(rows: list[dict]) -> list[str]:
    series_by_type = {
        "개념_설명": "A",
        "비교_분석": "B",
        "문제_풀이": "C",
        "요약_정리": "D",
    }
    first_by_series = {}
    for row in rows:
        if str(row["grade_level"]).startswith("중"):
            series = series_by_type.get(row["question_type"], "D")
            first_by_series.setdefault(series, row["id"])
    first_pass = [first_by_series[key] for key in "ABCD" if key in first_by_series]
    first_pass_set = set(first_pass)
    return [
        *first_pass,
        *(row["id"] for row in rows if row["id"] not in first_pass_set),
    ]


def test_source_display_facts_preserve_candidate_titles_and_storyboard_metadata():
    records = [
        {
            "id": "EDUBM-MA01",
            "subject": "수학",
            "grade_level": "중1",
            "question_type": "개념_설명",
            "input_text": "비례식의 뜻을 설명하세요.",
            "is_trap_question": False,
        },
        {
            "id": "EDUBM-MA02",
            "subject": "수학",
            "grade_level": "중2",
            "question_type": "개념_설명",
            "input_text": "비례식의 성질을 설명하세요.",
            "is_trap_question": False,
        },
        {
            "id": "EDUBM-SC01",
            "subject": "과학",
            "grade_level": "중1",
            "question_type": "비교_분석",
            "input_text": "두 상태를 비교하세요.",
            "is_trap_question": False,
        },
        {
            "id": "EDUBM-EN01",
            "subject": "영어",
            "grade_level": "중1",
            "question_type": "문제_풀이",
            "input_text": "시제의 차이를 설명하세요.",
            "is_trap_question": False,
        },
        {
            "id": "EDUBM-SS01",
            "subject": "역사",
            "grade_level": "중2",
            "question_type": "요약_정리",
            "input_text": "사건의 흐름을 정리하세요.",
            "is_trap_question": False,
        },
        {
            "id": "EDUBM-MA99",
            "subject": "수학",
            "grade_level": "중1",
            "question_type": "개념_설명",
            "input_text": "트랩 문항은 제외합니다.",
            "is_trap_question": True,
        },
    ]
    source = PreparedInput(
        role_id="benchmark_300",
        version_id=D01_SOURCE_VERSION_ID,
        format="json",
        content=json.dumps(records, ensure_ascii=False).encode(),
    )

    calculated = storyboard_sources.compute(
        DEFINITION, [source], D01_SCOPE_START, D01_SCOPE_END
    )
    facts = calculated.facts
    questions = facts["source_questions"]

    assert questions["order"] == [
        "EDUBM-MA01",
        "EDUBM-SC01",
        "EDUBM-EN01",
        "EDUBM-SS01",
        "EDUBM-MA02",
    ]
    series_summary = facts["series_summary"]["rows"]
    assert facts["series_summary"]["order"] == [
        f"series_slot_{index}" for index in range(1, 5)
    ]
    assert [
        series_summary[f"series_slot_{index}"]["source_count"]["value"]
        for index in range(1, 5)
    ] == [
        2,
        1,
        1,
        1,
    ]
    assert [
        series_summary[f"series_slot_{index}"]["representative"]["value"]
        for index in range(1, 5)
    ] == [
        "MA01 / 개념_설명",
        "SC01 / 비교_분석",
        "EN01 / 문제_풀이",
        "SS01 / 요약_정리",
    ]
    assert facts["candidate_page_3_title"]["value"] == "수학·과학 편성 후보 3개"
    assert facts["candidate_page_4_title"]["value"] == "영어·국어 편성 후보 1개"
    assert facts["candidate_page_5_title"]["value"] == "사회·역사 편성 후보 1개"
    assert "EDUBM-MA99" not in questions["rows"]
    first = questions["rows"]["EDUBM-MA01"]
    second = questions["rows"]["EDUBM-MA02"]
    assert first["storyboard_phase"]["value"] == "1차 제작 콘티"
    assert second["storyboard_phase"]["value"] == "후속 제작 콘티"
    assert first["storyboard_metadata"]["value"] == (
        "MA01 · 수학/중1 · A 유형 · 2분 제안 · 개념_설명 살펴보기"
    )
    proof_ids = set(first["storyboard_metadata"]["evidence_ids"])
    assert proof_ids <= calculated.provenance.keys()
    assert all(
        facts[key]["evidence_ids"] == first["storyboard_metadata"]["evidence_ids"]
        for key in (
            "candidate_page_3_title",
            "candidate_page_4_title",
            "candidate_page_5_title",
        )
    )


def test_storyboard_repeat_binds_locked_source_and_editable_overlays_by_question_id():
    definition = deepcopy(DEFINITION)
    profile = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "app/use_cases/print_layouts/D01-02.json"
        ).read_bytes()
    )["print_layout"]
    definition[FLOW_PRINT_LAYOUT] = profile
    records = _example()[:2]
    source = PreparedInput(
        role_id="benchmark_300",
        version_id=D01_SOURCE_VERSION_ID,
        format="json",
        content=json.dumps(records, ensure_ascii=False).encode(),
    )
    calculated = storyboard_sources.compute(
        definition, [source], D01_SCOPE_START, D01_SCOPE_END
    )
    question_ids = calculated.facts["source_questions"]["order"]
    authored_rows = {
        identity: {
            "objective": f"목표 {index}",
            "material": f"소재 {index}",
            "quiz": f"확인 {index}",
            "review": f"검수 {index}",
        }
        for index, identity in enumerate(question_ids, start=1)
    }
    step_rows = {
        f"step-{index}": {
            "story_id": identity,
            "timecode": "00:00–00:12",
            "screen": "원문 질문 제시",
            "narration": f"내레이션 {index}",
        }
        for index, identity in enumerate(question_ids, start=1)
    }
    result = {
        "values": [
            {
                "field_id": field_id,
                "value_json": json.dumps(
                    {"order": list(rows), "rows": rows}, ensure_ascii=False
                ),
                "evidence_keys": [],
            }
            for field_id, rows in (
                ("storyboards", authored_rows),
                ("story_steps", step_rows),
            )
        ]
    }
    body = flow_generation.generated_body(
        definition,
        [],
        result,
        facts=calculated.facts,
        provenance=calculated.provenance,
    )
    document = bound_document.bind(
        definition,
        body,
        revision_id=D01_REVISION_ID,
        template_id=D01_TEMPLATE_ID,
        editable=True,
    )
    repeat = next(block for block in document["blocks"] if block["id"] == "storyboards")

    assert repeat["children"] == []
    assert [item["id"] for item in repeat["repeat_items"]] == question_ids
    child_table_ids = []
    for index, item in enumerate(repeat["repeat_items"], start=1):
        blocks = item["blocks"]
        question = next(
            block
            for block in blocks
            if block["text"] == records[index - 1]["input_text"]
        )
        objective = next(block for block in blocks if block["text"] == f"목표 {index}")
        steps = next(block for block in blocks if block["kind"] == "table")
        child_table_ids.append(steps["id"])
        assert steps["source_block_id"] == "story_steps"
        assert steps["repeat_block_id"] == "storyboards"
        assert question["content_role"] == "fact"
        assert question["editable"] is False
        assert question["edit_target"] is None
        assert question["evidence_ids"]
        assert objective["content_role"] == "authored"
        assert objective["edit_target"] == {
            "kind": "row_cell",
            "field_id": "storyboards",
            "row_id": question_ids[index - 1],
            "cell_field_id": "objective",
        }
        assert len(steps["row_ids"]) == 1
        assert steps["row_ids"][0] == f"step-{index}"
        assert all(
            body["data"]["authored"]["story_steps"]["rows"][row_id]["story_id"]
            == question_ids[index - 1]
            for row_id in steps["row_ids"]
        )
        assert all(
            cell["edit_target"]["row_id"] in steps["row_ids"] for cell in steps["cells"]
        )
    assert len(child_table_ids) == len(set(child_table_ids))
    readonly = bound_document.bind(
        definition,
        body,
        revision_id=D01_REVISION_ID,
        template_id=D01_TEMPLATE_ID,
        editable=False,
    )
    readonly_repeat = next(
        block for block in readonly["blocks"] if block["id"] == "storyboards"
    )
    for item in readonly_repeat["repeat_items"]:
        table = next(block for block in item["blocks"] if block["kind"] == "table")
        # The source key places the read-only table in its authored print region.
        # It is presentation metadata; row and cell edit targets remain disabled.
        assert table["source_block_id"] == "story_steps"
        assert "repeat_block_id" not in table
        assert table["editable"] is False
        assert table["edit_target"] is None
        assert all(
            cell["editable"] is False and cell["edit_target"] is None
            for cell in table["cells"]
        )
    series_table = next(
        block for block in document["blocks"] if block["id"] == "b_series"
    )
    assert all(
        cell["role"] == "fact"
        and cell["editable"] is False
        and cell["edit_target"] is None
        for cell in series_table["cells"]
        if cell["column_id"] in {"source_count", "example"}
    )


def test_generation_preserves_only_generated_story_steps():
    definition = deepcopy(DEFINITION)
    records = _example()[:2]
    source = PreparedInput(
        role_id="benchmark_300",
        version_id=D01_SOURCE_VERSION_ID,
        format="json",
        content=json.dumps(records, ensure_ascii=False).encode(),
    )
    calculated = storyboard_sources.compute(
        definition, [source], D01_SCOPE_START, D01_SCOPE_END
    )
    question_ids = calculated.facts["source_questions"]["order"]
    original_row = {
        "story_id": question_ids[0],
        "timecode": "00:10–00:20",
        "screen": "작성된 화면",
        "narration": "작성된 내레이션",
    }
    story_steps = {"order": ["writer-row"], "rows": {"writer-row": original_row}}

    def generate_body(rowset):
        return flow_generation.generated_body(
            definition,
            [],
            {
                "values": [
                    {
                        "field_id": "story_steps",
                        "value_json": json.dumps(rowset, ensure_ascii=False),
                        "evidence_keys": [],
                    }
                ]
            },
            facts=calculated.facts,
            provenance=calculated.provenance,
        )

    body = generate_body(story_steps)
    seeded = body["data"]["authored"]["story_steps"]
    assert seeded == story_steps
    assert body["data"]["facts"] == calculated.facts
    assert body["data"]["provenance"] == calculated.provenance

    rerun = generate_body(seeded)
    for key, values in body["layout_patch"].items():
        assert values is not rerun["layout_patch"][key], key
    rerun_rows = rerun["data"]["authored"]["story_steps"]
    assert rerun_rows == seeded


def test_story_step_seeding_leaves_historical_500_row_definitions_unchanged():
    definition = deepcopy(DEFINITION)
    story_step_properties = definition["authored_schema"]["properties"]["story_steps"][
        "properties"
    ]
    story_step_properties["order"]["maxItems"] = 500
    story_step_properties["rows"]["maxProperties"] = 500
    source = PreparedInput(
        role_id="benchmark_300",
        version_id=D01_SOURCE_VERSION_ID,
        format="json",
        content=json.dumps(_example()[:1], ensure_ascii=False).encode(),
    )
    calculated = storyboard_sources.compute(
        definition, [source], D01_SCOPE_START, D01_SCOPE_END
    )
    rowset = {
        "order": ["legacy-row"],
        "rows": {
            "legacy-row": {
                "story_id": calculated.facts["source_questions"]["order"][0],
                "timecode": "00:00–00:10",
                "screen": "기존 값",
                "narration": "기존 내레이션",
            }
        },
    }
    body = flow_generation.generated_body(
        definition,
        [],
        {
            "values": [
                {
                    "field_id": "story_steps",
                    "value_json": json.dumps(rowset, ensure_ascii=False),
                    "evidence_keys": [],
                }
            ]
        },
        facts=calculated.facts,
        provenance=calculated.provenance,
    )
    assert body["data"]["authored"]["story_steps"] == rowset


def test_d01_story_step_schema_supports_300_source_questions():
    source_records = _example()
    records = [
        {
            **source_records[index % len(source_records)],
            "id": f"edu-q-{index:03d}",
            "is_trap_question": False,
        }
        for index in range(1, 301)
    ]
    source = PreparedInput(
        role_id="benchmark_300",
        version_id=D01_SOURCE_VERSION_ID,
        format="json",
        content=json.dumps(records, ensure_ascii=False).encode(),
    )
    calculated = storyboard_sources.compute(
        DEFINITION, [source], D01_SCOPE_START, D01_SCOPE_END
    )
    body = flow_generation.generated_body(
        DEFINITION,
        [],
        {
            "values": [
                {
                    "field_id": "story_steps",
                    "value_json": json.dumps(
                        {"order": [], "rows": {}}, ensure_ascii=False
                    ),
                    "evidence_keys": [],
                }
            ]
        },
        facts=calculated.facts,
        provenance=calculated.provenance,
    )
    steps = body["data"]["authored"]["story_steps"]
    assert len(calculated.facts["source_questions"]["order"]) == 300
    assert steps == {"order": [], "rows": {}}


def _assert_candidate_blueprints(revision):
    expected = {
        "candidates": (
            "b_candidates_math_science",
            [f"candidates_slot_{index}" for index in range(1, 28)],
        ),
        "candidates_english_korean": (
            "b_candidates_english_korean",
            [f"candidate_{index}" for index in range(27, 44)],
        ),
        "candidates_social_history": (
            "b_candidates_social_history",
            [f"candidate_{index}" for index in range(44, 55)],
        ),
    }
    assert sum(len(row_ids) for _, row_ids in expected.values()) == 55
    authored = revision["body"]["data"]["authored"]
    blocks = revision["document"]["blocks"]
    for field_id, (block_id, row_ids) in expected.items():
        table = authored[field_id]
        assert table["order"] == row_ids
        assert list(table["rows"]) == row_ids
        assert all(not any(row.values()) for row in table["rows"].values())
        block = next(block for block in blocks if block["id"] == block_id)
        assert block["row_ids"] == row_ids
        assert len(block["cells"]) == len(row_ids) * 5
        assert all(
            cell["text"] == ""
            and cell["editable"]
            and cell["edit_target"]["kind"] == "row_cell"
            for cell in block["cells"]
        )


def test_authored_blank_blueprints_seed_editable_rows_without_prompting_the_writer(
    monkeypatch,
):
    definition = deepcopy(DEFINITION)
    table_columns = {
        "series": ("name", "promise"),
        "production": ("group", "source", "method", "reason"),
        "production_steps": ("step", "owner", "criteria"),
        "pilot_metrics": ("metric", "method"),
    }
    candidate_rows = {
        "candidates": [f"candidates_slot_{index}" for index in range(1, 28)],
        "candidates_english_korean": [f"candidate_{index}" for index in range(27, 44)],
        "candidates_social_history": [f"candidate_{index}" for index in range(44, 55)],
    }
    candidate_columns = {"source_grade", "type", "title", "length", "screen"}
    for field_id, column_ids in table_columns.items():
        row_schema = definition["authored_schema"]["properties"][field_id][
            "properties"
        ]["rows"]
        assert list(row_schema["properties"]) == [
            f"{field_id}_slot_{index}" for index in range(1, 5)
        ]
        assert all(
            set(row_schema["properties"][row_id]["properties"]) == set(column_ids)
            for row_id in row_schema["properties"]
        )
        assert all(
            "const" not in cell_schema
            for row in row_schema["properties"].values()
            for cell_schema in row["properties"].values()
        )
    assert set(table_columns) | set(candidate_rows) <= set(
        definition[USER_AUTHORED_SECTIONS]
    )
    assert (
        _validate_user_authored_fields(definition) == definition[USER_AUTHORED_SECTIONS]
    )
    invalid_private_fields = deepcopy(definition)
    invalid_private_fields[USER_AUTHORED_SECTIONS] = ["missing_field"]
    with pytest.raises(AppError, match="INVALID_CONTENT"):
        _validate_user_authored_fields(invalid_private_fields)
    guidance = next(
        block
        for block in definition["document_spec"]["blocks"]
        if block["id"] == "b_approval_guidance"
    )
    assert guidance["text"] == (
        "기존 원픽짤강의 질문형 콘텐츠 편성·제작을 검토한다. 질문 → 이유/비교/오류/핵심 → "
        "확인 문제의 편집 구조를 적용하고, 동일 강좌가 있으면 재활용 또는 편집 보완으로 대체한다."
    )
    source_copy = {
        block["id"]: block.get("text")
        for block in definition["document_spec"]["blocks"]
        if block["kind"] == "fixed"
    }
    assert source_copy["b_approval_input_prompt"] == (
        "[대상 학생·학습 목표·제작 요청 회차·편수·승인 요청 내용]"
    )
    assert source_copy["b_existing_course_prompt"] == (
        "[기존 강좌 조사 결과 / 신규 제작과 재활용 판단 근거]"
    )
    assert source_copy["b_scope_note"] == (
        "[전체·일반·중학 검토 문항 수 / 질문 유형별 건수]. "
        "합성 질문의 분포이며 실제 학생 질문 빈도나 수요를 뜻하지 않는다."
    )
    profile = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "app/use_cases/print_layouts/D01-02.json"
        ).read_bytes()
    )["print_layout"]
    validate_profile(profile, definition["document_spec"])
    definition[FLOW_PRINT_LAYOUT] = profile
    authored = flow_generation._blank_authored(definition)
    prompt_contract = flow_generation.writer_contract(definition, [], {})
    monkeypatch.setattr(bound_document, "validate", lambda *_args, **_kwargs: None)

    document = bound_document.bind(
        definition,
        {
            "layout_patch": flow_generation.flow_body.empty_layout(),
            "data": {
                "facts": {
                    "series_summary": {
                        "order": [f"series_slot_{index}" for index in range(1, 5)],
                        "rows": {
                            f"series_slot_{index}": {
                                "source_count": {
                                    "value": index,
                                    "unit": "count",
                                    "status": "available",
                                    "verification": "aggregate_reconciled",
                                    "evidence_ids": ["e_series_source_display"],
                                },
                                "representative": {
                                    "value": f"대표 {index}",
                                    "unit": "none",
                                    "status": "available",
                                    "verification": "aggregate_reconciled",
                                    "evidence_ids": ["e_series_source_display"],
                                },
                            }
                            for index in range(1, 5)
                        },
                    }
                },
                "authored": authored,
                "authored_evidence": {},
            },
        },
        revision_id="revision-1",
        template_id="template-1",
        editable=True,
    )

    prompt_fields = set(prompt_contract["authored_schema"]["properties"])
    assert prompt_fields.isdisjoint(set(table_columns) | set(candidate_rows))
    for field_id in table_columns:
        block = next(
            block for block in document["blocks"] if block["id"] == f"b_{field_id}"
        )
        expected_row_ids = [f"{field_id}_slot_{index}" for index in range(1, 5)]
        assert block["row_ids"] == expected_row_ids
        editable_columns = (
            {"name", "promise"}
            if field_id == "series"
            else set(table_columns[field_id])
        )
        seeded_cells = {
            ("series_slot_1", "name"): "A. 왜 그런 건데?",
            ("series_slot_1", "source_count"): "1",
            ("series_slot_1", "promise"): "이유·인과관계 설명",
            ("series_slot_1", "example"): "대표 1",
            ("series_slot_2", "name"): "B. 뭐가 다른데?",
            ("series_slot_2", "source_count"): "2",
            ("series_slot_2", "promise"): "헷갈리는 개념 대조",
            ("series_slot_2", "example"): "대표 2",
            ("series_slot_3", "name"): "C. 이렇게 풀면 틀려!",
            ("series_slot_3", "source_count"): "3",
            ("series_slot_3", "promise"): "예상 오류를 보여주고 고침",
            ("series_slot_3", "example"): "대표 3",
            ("series_slot_4", "name"): "D. 시험 전 핵심 정리",
            ("series_slot_4", "source_count"): "4",
            ("series_slot_4", "promise"): "시험 전 한 개념 회상",
            ("series_slot_4", "example"): "대표 4",
            ("production_steps_slot_1", "step"): "중복 확인",
            ("production_steps_slot_1", "owner"): "편성·교과 담당",
            (
                "production_steps_slot_1",
                "criteria",
            ): "동일 학습 목표·설명·퀴즈 확인. 재활용 / 편집 / 신규 판단 및 근거 기록.",
            ("production_steps_slot_2", "step"): "교과 검수",
            ("production_steps_slot_2", "owner"): "교과 편집 담당",
            (
                "production_steps_slot_2",
                "criteria",
            ): "원본 학년·판본·개념·수식/예문·확인 문제 승인.",
            ("production_steps_slot_3", "step"): "제작",
            ("production_steps_slot_3", "owner"): "영상 PD·디자인",
            (
                "production_steps_slot_3",
                "criteria",
            ): "대본·콘티 승인 후 편집·CG·녹음, 원본 ID와 소재 버전 기록.",
            ("production_steps_slot_4", "step"): "시사·편성",
            ("production_steps_slot_4", "owner"): "운영·검수 담당",
            (
                "production_steps_slot_4",
                "criteria",
            ): "실제 플레이어 자막·수식·오디오·시간·퀴즈 대기, 중복·권리 확인.",
            ("pilot_metrics_slot_1", "metric"): "핵심 학습 효과",
            (
                "pilot_metrics_slot_1",
                "method",
            ): "동일 난이도 전이 문항 첫 응답 정답률 / 시청 전후 및 회상 비교",
            ("pilot_metrics_slot_2", "metric"): "시청 지표",
            (
                "pilot_metrics_slot_2",
                "method",
            ): "시작 사용자 중 90% 도달 비율 / 중복·자동재생 제외",
            ("pilot_metrics_slot_3", "metric"): "제작 효율",
            (
                "pilot_metrics_slot_3",
                "method",
            ): "승인 영상당 기획·검수·편집·수정 공수",
            ("pilot_metrics_slot_4", "metric"): "추가 편성 결정",
        }
        assert all(
            cell["text"] == seeded_cells.get((cell["row_id"], cell["column_id"]), "")
            and cell["editable"] == (cell["column_id"] in editable_columns)
            for cell in block["cells"]
        )
        assert all(
            cell["edit_target"] and cell["edit_target"]["kind"] == "row_cell"
            if cell["editable"]
            else cell["edit_target"] is None and cell["role"] == "fact"
            for cell in block["cells"]
        )
    assert authored["series_name"] == "시리즈명"
    candidate_block_ids = {
        "candidates": "b_candidates_math_science",
        "candidates_english_korean": "b_candidates_english_korean",
        "candidates_social_history": "b_candidates_social_history",
    }
    for field_id, row_ids in candidate_rows.items():
        block = next(
            block
            for block in document["blocks"]
            if block["id"] == candidate_block_ids[field_id]
        )
        assert block["row_ids"] == row_ids
        row_schemas = definition["authored_schema"]["properties"][field_id][
            "properties"
        ]["rows"]["properties"]
        assert all(
            set(row_schema["properties"]) == candidate_columns
            for row_schema in row_schemas.values()
        )
        assert all(not cell["text"] and cell["editable"] for cell in block["cells"])
        assert all(cell["edit_target"]["kind"] == "row_cell" for cell in block["cells"])


def test_candidate_tables_seed_all_55_source_slots_without_sample_values(monkeypatch):
    definition = deepcopy(DEFINITION)
    expected_rows = {
        "candidates": [f"candidates_slot_{index}" for index in range(1, 28)],
        "candidates_english_korean": [f"candidate_{index}" for index in range(27, 44)],
        "candidates_social_history": [f"candidate_{index}" for index in range(44, 55)],
    }
    seed = flow_generation._blank_authored(definition)
    for field_id, row_ids in expected_rows.items():
        assert seed[field_id]["order"] == row_ids
        assert list(seed[field_id]["rows"]) == row_ids
        assert all(not any(row.values()) for row in seed[field_id]["rows"].values())
        assert field_id in definition[USER_AUTHORED_SECTIONS]

    monkeypatch.setattr(
        flow_generation.flow_body, "validate_body", lambda *_args, **_kwargs: None
    )
    empty_result = flow_generation.generated_body(
        definition,
        [],
        {"values": []},
    )
    assert all(
        empty_result["data"]["authored"][field_id] == seed[field_id]
        for field_id in expected_rows
    )


def test_d01_source_copy_and_three_candidate_pages_render_without_generic_table_titles():
    definition = deepcopy(DEFINITION)
    profile = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "app/use_cases/print_layouts/D01-02.json"
        ).read_bytes()
    )["print_layout"]
    definition[FLOW_PRINT_LAYOUT] = profile
    source = PreparedInput(
        role_id="benchmark_300",
        version_id=D01_SOURCE_VERSION_ID,
        format="json",
        content=json.dumps(
            [
                {
                    "id": "EDUBM-TRAP01",
                    "subject": "수학",
                    "grade_level": "중1",
                    "question_type": "개념_설명",
                    "input_text": "등록 문항이 아닌 트랩입니다.",
                    "is_trap_question": True,
                }
            ],
            ensure_ascii=False,
        ).encode(),
    )
    calculated = storyboard_sources.compute(
        definition, [source], D01_SCOPE_START, D01_SCOPE_END
    )
    authored = flow_generation._blank_authored(definition)
    document = bound_document.bind(
        definition,
        {
            "layout_patch": flow_generation.flow_body.empty_layout(),
            "data": {
                "facts": calculated.facts,
                "authored": authored,
                "authored_evidence": {},
                "provenance": calculated.provenance,
            },
        },
        revision_id="00000000-0000-0000-0000-000000000001",
        template_id="00000000-0000-0000-0000-000000000002",
        editable=True,
    )

    pdf = render_flow_pdf(PdfRenderer(*pdf_font_paths()), definition["title"], document)
    pages = [page.extract_text() or "" for page in PdfReader(BytesIO(pdf)).pages]
    assert len(pages) == 6
    assert "REPORT 02 / 콘텐츠팀 검토·의사결정 자료" in pages[0]
    assert "가칭 [시리즈명] · 기존 중학 원픽짤강 내 편성 제안" in pages[0]
    compact_page_one = "".join(pages[0].split())
    assert "3.[회차]차제작대상:[편수]편,서로다른설명형식" in compact_page_one
    assert "[회차차]" not in compact_page_one
    assert "2. 전수 검토 범위와 4개 시리즈" in pages[0]
    assert "[전체·일반·중학 검토 문항 수 / 질문 유형별 건수]" in pages[0]
    assert "수학·과학 편성 후보 0개" in pages[2]
    assert "영어·국어 편성 후보 0개" in pages[3]
    assert "사회·역사 편성 후보 0개" in pages[4]
    assert (
        pages[2].index("수학·과학 편성 후보 0개")
        < pages[2].index("A 이유 / B 비교 / C 오류 교정")
        < pages[2].index("ID·학년 유형")
    )
    assert profile["show_section_rule"] is True
    assert profile["title_block_id"] == "b_report_title"
    assert all("가칭 시리즈명" not in page for page in pages)


@pytest.mark.parametrize(
    "bundled",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                "HAEJWO_POC_D01_HANDOFF" not in environ,
                reason="handoff dataset is opt-in",
            ),
            id="handoff",
        ),
    ],
)
def test_실제_교과_문항에서_3개와_12개_콘티를_생성_편집하고_PDF로_출력한다(
    company_case, tmp_path, bundled
):
    request, _, runtime = company_case
    records = _example()
    original = (FIXTURES / "blank-weekly.pdf").read_bytes()
    catalog = {
        "templates": [
            {
                "template_key": "D01-02",
                "catalog_visibility": "official",
                "pdf_sha256": hashlib.sha256(original).hexdigest(),
            }
        ]
    }
    if bundled:
        handoff = Path(environ["HAEJWO_POC_D01_HANDOFF"])
        with ZipFile(handoff / "reference/datasets.zip") as archive:
            records = json.loads(archive.read("D01/benchmark_300.json"))
        original = (handoff / "templates/reference/D01-02/original.pdf").read_bytes()
        catalog = json.loads((handoff / "templates/catalog_policy.json").read_bytes())
    selected = [row for row in records if not row["is_trap_question"]]
    trapped = [row for row in records if row["is_trap_question"]]
    (tmp_path / "dataset.json").write_text(json.dumps(records, ensure_ascii=False))
    (tmp_path / "traps.json").write_text(json.dumps(trapped, ensure_ascii=False))
    case_file = tmp_path / "cases.json"
    case_file.write_text(
        json.dumps(
            [
                {
                    "id": "regular",
                    "scope_values": {},
                    **PERIOD,
                    "source": "dataset.json",
                    "expected": {
                        "question_count": len(selected),
                        "question_ids": _source_question_display_order(selected),
                    },
                },
                {
                    "id": "only_traps",
                    "scope_values": {},
                    **PERIOD,
                    "source": "traps.json",
                    "expected": {"question_count": 0, "question_ids": []},
                },
            ]
        )
    )
    template = register_verified(
        runtime,
        DEFINITION,
        original,
        catalog,
        case_file,
        version=1,
        reference_layout=bundled,
    )
    changed_private_definition = deepcopy(DEFINITION)
    changed_private_definition[USER_AUTHORED_SECTIONS] = ["series"]
    with pytest.raises(AppError, match="IDEMPOTENCY_CONFLICT"):
        register_verified(
            runtime,
            changed_private_definition,
            original,
            catalog,
            case_file,
            version=1,
            reference_layout=bundled,
        )
    results = []
    counts = [3, 12, 13]
    if bundled:
        counts.append(len(selected))
    for count in counts:
        inputs = selected[:count] + trapped[:1]
        raw = json.dumps(inputs, ensure_ascii=False).encode()
        report_id, run_id, revision = _generate_report(
            request,
            runtime,
            template["id"],
            raw,
            scope={},
            role="benchmark_300",
            filename="benchmark.json",
        )
        data = revision["body"]["data"]
        if bundled:
            _assert_candidate_blueprints(revision)
        facts = data["facts"]["source_questions"]
        order = data["authored"]["storyboards"]["order"]
        for field_id, column_ids in (
            ("series", ("name", "promise")),
            ("production", ("group", "source", "method", "reason")),
        ):
            rows = data["authored"][field_id]
            expected_rows = [f"{field_id}_slot_{index}" for index in range(1, 5)]
            assert rows["order"] == expected_rows
            if field_id == "series":
                expected_guidance = (
                    ("A. 왜 그런 건데?", "이유·인과관계 설명"),
                    ("B. 뭐가 다른데?", "헷갈리는 개념 대조"),
                    ("C. 이렇게 풀면 틀려!", "예상 오류를 보여주고 고침"),
                    ("D. 시험 전 핵심 정리", "시험 전 한 개념 회상"),
                )
                for row_id, (name, promise) in zip(
                    expected_rows, expected_guidance, strict=True
                ):
                    assert rows["rows"][row_id] == {
                        "name": name,
                        "promise": promise,
                    }
            else:
                assert all(
                    all(row[column_id] == "" for column_id in column_ids)
                    for row in rows["rows"].values()
                )
        expected_ids = {item["id"] for item in selected[:count]}
        assert len(facts["order"]) == count
        assert set(facts["order"]) == expected_ids
        first_pass_ids = [
            question_id
            for question_id in facts["order"]
            if facts["rows"][question_id]["storyboard_phase"]["value"]
            == "1차 제작 콘티"
        ]
        followup_ids = [
            question_id
            for question_id in facts["order"]
            if facts["rows"][question_id]["storyboard_phase"]["value"]
            == "후속 제작 콘티"
        ]
        assert facts["order"] == [*first_pass_ids, *followup_ids]
        assert len(order) == count and trapped[0]["id"] not in order
        repeat = next(
            block
            for block in revision["document"]["blocks"]
            if block["id"] == "storyboards"
        )
        guidance = next(
            block
            for block in revision["document"]["blocks"]
            if block["id"] == "b_approval_guidance"
        )
        assert "기존 원픽짤강의 질문형 콘텐츠 편성·제작을 검토한다." in guidance["text"]
        assert repeat["children"] == []
        repeat_order = [item["id"] for item in repeat["repeat_items"]]
        assert repeat_order == facts["order"]
        assert set(repeat_order) == set(order)
        assert all(
            len({block["id"] for block in item["blocks"]}) == len(item["blocks"])
            for item in repeat["repeat_items"]
        )
        if bundled and count == len(selected):
            for item in repeat["repeat_items"]:
                step_tables = [
                    block for block in item["blocks"] if block["kind"] == "table"
                ]
                assert len(step_tables) == 1
                expected_steps = [
                    step_id
                    for step_id in data["authored"]["story_steps"]["order"]
                    if data["authored"]["story_steps"]["rows"][step_id]["story_id"]
                    == item["id"]
                ]
                assert len(expected_steps) >= 4
                assert step_tables[0]["row_ids"] == expected_steps
                assert all(
                    cell["edit_target"]["field_id"] == "story_steps"
                    and cell["edit_target"]["row_id"] in step_tables[0]["row_ids"]
                    for cell in step_tables[0]["cells"]
                )
        if bundled and count == len(selected):
            assert "\u2082" in json.dumps(revision["document"], ensure_ascii=False)
        revised_id, edited_candidate_text = _edit_story(
            request, report_id, revision, final_id=order[-1]
        )
        pdf, digest = _export(request, runtime, report_id, run_id, revised_id)
        document = PdfReader(BytesIO(pdf))
        text = "\n".join(page.extract_text() for page in document.pages)
        assert "편집한내레이션을실제PDF로확인합니다." in "".join(text.split())
        assert "".join(edited_candidate_text.split()) in "".join(text.split())
        if bundled:
            assert "기존 원픽짤강의 질문형 콘텐츠 편성·제작을 검토한다." in text
        if bundled and count == len(selected):
            assert "log28+log24" in "".join(text.split())
            assert "log₂" not in text
        assert hashlib.sha256(pdf).hexdigest() == digest
        results.append(
            {"storyboards": count, "pages": len(document.pages), "pdf_sha256": digest}
        )
        if bundled and "HAEJWO_POC_D01_EVIDENCE" in environ:
            evidence = Path(environ["HAEJWO_POC_D01_EVIDENCE"])
            evidence.mkdir(parents=True, exist_ok=True)
            (evidence / f"storyboards-{count}.pdf").write_bytes(pdf)
            (evidence / "runs.json").write_text(
                json.dumps(results, ensure_ascii=False, indent=2)
            )
    assert results[1]["pages"] > results[0]["pages"]
    assert results[2]["pages"] >= results[1]["pages"]
    if bundled:
        assert results[-1]["storyboards"] == len(selected)
        assert results[-1]["pages"] > results[2]["pages"]


def _edit_story(request, report_id, revision, *, final_id):
    edit = _call(
        request,
        "POST",
        f"/reports/{report_id}/edits",
        201,
        json={
            "expected_revision_id": revision["id"],
            "observed_review_id": None,
            "observed_approval_id": None,
        },
    )
    draft_body = edit["draft"]["body"]
    steps = draft_body["authored"]["story_steps"]
    last = next(row for row in steps["rows"].values() if row["story_id"] == final_id)
    last.update(
        timecode="00:12–00:30", narration="편집한 내레이션을 실제 PDF로 확인합니다."
    )
    draft_body["authored"]["storyboards"]["rows"][final_id]["objective"] = (
        "원본 문항의 핵심 개념 확인"
    )
    candidate_rows = draft_body["authored"]["candidates"]
    candidate_row_id = candidate_rows["order"][0]
    edited_candidate_text = "사용자 편집 후보 행 검증"
    candidate_rows["rows"][candidate_row_id]["title"] = edited_candidate_text
    draft = _call(
        request,
        "PUT",
        f"/edits/{edit['id']}/draft",
        200,
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": edit["draft_version"],
            "draft": {
                "title": revision["title"],
                "body": draft_body,
                "delivery_config": revision["delivery_config"],
            },
        },
    )
    result = _call(
        request,
        "POST",
        f"/edits/{edit['id']}/commit",
        201,
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": draft["draft_version"],
        },
    )
    assert result["body"]["data"]["facts"] == revision["body"]["data"]["facts"]
    assert (
        result["body"]["data"]["provenance"] == revision["body"]["data"]["provenance"]
    )
    assert (
        result["body"]["data"]["authored"]["candidates"]["rows"][candidate_row_id][
            "title"
        ]
        == edited_candidate_text
    )
    return result["id"], edited_candidate_text
