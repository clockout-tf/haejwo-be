"""Company-update masthead values use only the selected company and source scope."""

import json
from copy import deepcopy
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.core.contracts import SCHEMAS, validate
from app.core.template_payload import FLOW_PRINT_LAYOUT, public_template_schema
from app.modules.report import bound_document, flow_generation, flow_pdf
from app.modules.report.calculations import PreparedInput
from app.modules.report.domain_calculations import compute
from app.modules.report.flow_print_layout import validate_profile
from app.modules.report.renderer import PdfRenderer

KST = ZoneInfo("Asia/Seoul")
DEFINITION_PATH = Path(__file__).parent / "fixtures/reports/D04-03-definition.json"


def _record(doc_id: str, theme: str) -> dict:
    return {
        "doc_id": doc_id,
        "publish_time": "2025-02-12T09:00:00+09:00",
        "title": "계산 검증 원자료",
        "pdf_filename": f"{doc_id}_삼성전자_{theme}.pdf",
        "raw_text": "투자 판단 측면에서는 '중립' 의견이 제시된다.",
        "summary_text": "선택된 원자료 요약",
    }


def _calculate_company_context(
    values: dict,
    records: list[dict],
    *,
    definition=None,
    filename: str | None = None,
):
    definition = definition or json.loads(DEFINITION_PATH.read_text())
    report_date = date.fromisoformat(values["report_date"])
    source = PreparedInput(
        "investment_documents_dataset",
        "00000000-0000-4000-8000-000000000001",
        "json",
        json.dumps(records, ensure_ascii=False).encode(),
        filename=filename,
    )
    return compute(
        definition,
        [source],
        values,
        datetime(report_date.year, 1, 1, tzinfo=KST),
        datetime.combine(report_date, time(8), KST),
    )


def test_declared_short_source_basis_keeps_full_summary_and_document_provenance():
    definition = json.loads(DEFINITION_PATH.read_text())
    rows = definition["facts_schema"]["properties"]["documents"]["properties"]["rows"]
    schemas = [
        *rows.get("patternProperties", {}).values(),
        rows.get("additionalProperties"),
    ]
    for schema in schemas:
        if isinstance(schema, dict):
            schema["properties"]["source_basis"] = deepcopy(
                schema["properties"]["source_summary"]
            )
    record = _record("DOC_0001", "반도체")
    record["summary_text"] = "전체 원자료 요약은 수정하지 않는다."
    record["raw_text"] = (
        "핵심 투자 포인트는 수요 회복, 신제품 출시로 정리할 수 있다. "
        "종합 의견은 '밸류에이션 부담은 일부 존재한다'로 정리된다. "
        "투자 판단 측면에서는 '중립' 의견이 제시된다."
    )
    result = _calculate_company_context(
        {"company": "삼성전자", "theme": "반도체", "report_date": "2025-02-20"},
        [record],
        definition=definition,
    )
    row = result.facts["documents"]["rows"]["DOC_0001"]
    assert row["source_summary"]["value"] == record["summary_text"]
    basis = row["source_basis"]
    assert basis["value"] == "수요 회복, 신제품 출시 | 밸류에이션 부담은 일부 존재한다"
    assert basis["verification"] == "source_quoted"
    proof = result.provenance[basis["evidence_ids"][0]]
    assert proof["refs"][0]["version_id"] == "00000000-0000-4000-8000-000000000001"


def test_company_context_uses_explicit_scope_and_calculation_provenance():
    result = _calculate_company_context(
        {"company": "삼성전자", "theme": "반도체", "report_date": "2025-02-20"},
        [_record("DOC_0001", "반도체"), _record("DOC_0002", "AI")],
    )

    assert result.facts["company_context"]["value"] == "삼성전자 | 반도체"
    assert result.facts["documents"]["order"] == ["DOC_0001"]
    fact = result.facts["company_context"]
    assert fact["verification"] == "raw_computed"
    assert fact["evidence_ids"] == [
        next(
            evidence_id
            for evidence_id, proof in result.provenance.items()
            if proof["kind"] == "calculation"
        )
    ]
    proof = result.provenance[fact["evidence_ids"][0]]
    assert proof["rule_key"] == "d04-03"
    assert proof["input_version_ids"] == ["00000000-0000-4000-8000-000000000001"]
    assert proof["counts"]["selected"] == 1
    assert set(result.facts) == {
        "report_date",
        "period_start",
        "period_end",
        "document_count",
        "documents",
        "judgment_change_count",
        "company_context",
        "comparisons",
        "scope_display",
        "document_year_caption",
        "latest_published_display",
        "judgment_change_display",
        "latest_judgment",
    }
    assert result.facts["comparisons"] == {"order": [], "rows": {}}
    assert result.facts["scope_display"]["value"] == (
        "작성일 2025-02-20  |  범위 2025-01-01 ~ 2025-02-20 08:00 직전"
    )
    assert result.facts["document_year_caption"]["value"] == "2025년 대상 문서"
    assert result.facts["latest_published_display"]["value"] == "2025.02.12 09:00:00"
    assert result.facts["judgment_change_display"]["value"] == "0회 / 1건"
    assert (
        result.facts["latest_judgment"]
        == result.facts["documents"]["rows"]["DOC_0001"]["source_judgment"]
    )


def test_masthead_reports_missing_latest_values_without_inventing_a_judgment():
    empty = _calculate_company_context(
        {"company": "삼성전자", "report_date": "2025-02-20"}, []
    )
    assert empty.facts["latest_published_display"]["status"] == "not_observed"
    assert empty.facts["latest_judgment"]["status"] == "not_observed"
    assert empty.facts["judgment_change_display"]["status"] == "not_observed"
    record = _record("DOC_0001", "반도체")
    record["raw_text"] = "판단 표현 없음"
    result = _calculate_company_context(
        {"company": "삼성전자", "report_date": "2025-02-20"}, [record]
    )
    assert result.facts["latest_judgment"]["status"] == "not_observed"
    assert result.facts["judgment_change_display"]["status"] == "not_observed"


def test_comparisons_use_adjacent_recent_documents_and_preserve_missing_judgments():
    records = [_record(f"DOC_{index:04}", "반도체") for index in range(1, 5)]
    for index, record in enumerate(records, 1):
        record["publish_time"] = f"2025-02-{index:02}T09:00:00+09:00"
    records[1]["raw_text"] = "판단 표현 없음"
    records[3]["raw_text"] = "투자 판단 측면에서는 '매수' 의견이 제시된다."

    result = _calculate_company_context(
        {"company": "삼성전자", "theme": "반도체", "report_date": "2025-02-20"},
        records,
    )

    comparisons = result.facts["comparisons"]
    assert comparisons["order"] == ["DOC_0003", "DOC_0004"]
    assert comparisons["rows"]["DOC_0003"]["period"]["value"] == (
        "2025.02.02 → 2025.02.03"
    )
    assert comparisons["rows"]["DOC_0003"]["change"]["status"] == "not_observed"
    assert comparisons["rows"]["DOC_0004"]["change"]["value"] == "중립 → 매수"
    assert all(
        cell["evidence_ids"][0] in result.provenance
        for row in comparisons["rows"].values()
        for cell in row.values()
    )


def test_comparison_table_binds_locked_facts_and_editable_task():
    definition = json.loads(DEFINITION_PATH.read_text())
    validate(SCHEMAS["TemplateDefinition"], public_template_schema(definition))
    records = [_record("DOC_0001", "반도체"), _record("DOC_0002", "반도체")]
    records[1]["publish_time"] = "2025-02-13T09:00:00+09:00"
    calculated = _calculate_company_context(
        {"company": "삼성전자", "report_date": "2025-02-20"}, records
    )
    profile_path = Path(__file__).parents[1] / "app/use_cases/print_layouts/D04-03.json"
    profile = json.loads(profile_path.read_text())["print_layout"]
    validate_profile(profile, definition["document_spec"])
    definition[FLOW_PRINT_LAYOUT] = profile
    result = {
        "values": [
            {
                "field_id": "comparison_tasks",
                "value_json": json.dumps(
                    {
                        "order": ["DOC_0002"],
                        "rows": {"DOC_0002": {"task": "사업 실적 대조"}},
                    },
                    ensure_ascii=False,
                ),
                "evidence_keys": [],
            }
        ]
    }
    body = flow_generation.generated_body(
        definition, [], result, facts=calculated.facts, provenance=calculated.provenance
    )
    document = bound_document.bind(
        definition,
        body,
        revision_id="00000000-0000-4000-8000-000000000002",
        template_id="00000000-0000-4000-8000-000000000003",
        editable=True,
    )
    by_id = {block["id"]: block for block in document["blocks"]}
    assert by_id["b_interpretation"]["editable"]
    assert by_id["b_interpretation"]["text"] == "원문 판단 변화와 실증 자료 확인"
    assert not by_id["scope_display"]["editable"]
    table = next(
        block for block in document["blocks"] if block["id"] == "b_comparisons"
    )
    assert [column["title"] for column in table["columns"]] == [
        "비교 구간",
        "변화",
        "실증 확인 과제",
    ]
    cells = table["cells"]
    assert [cell["role"] for cell in cells] == ["fact", "fact", "authored"]
    assert cells[0]["edit_target"] is None
    assert cells[1]["edit_target"] is None
    assert cells[2]["edit_target"]["field_id"] == "comparison_tasks"
    fonts = Path(__file__).parents[1] / "app/fonts"
    renderer = PdfRenderer(
        str(fonts / "NotoSansKR-Regular.ttf"), str(fonts / "NotoSansKR-Bold.ttf")
    )
    pdf = flow_pdf.render(renderer, "기업 업데이트", document)
    assert pdf.startswith(b"%PDF-")


def test_generated_custom_summary_and_follow_up_are_not_replaced():
    definition = json.loads(DEFINITION_PATH.read_text())
    calculated = _calculate_company_context(
        {"company": "삼성전자", "report_date": "2025-02-20"},
        [_record("DOC_0001", "반도체")],
    )
    result = {
        "values": [
            {
                "field_id": "interpretation",
                "value_json": json.dumps("직접 작성한 변경 요약"),
                "evidence_keys": [],
            },
            {
                "field_id": "follow_up",
                "value_json": json.dumps("직접 작성한 후속 조치"),
                "evidence_keys": [],
            },
        ]
    }
    body = flow_generation.generated_body(
        definition, [], result, facts=calculated.facts, provenance=calculated.provenance
    )
    assert body["data"]["authored"]["interpretation"] == "직접 작성한 변경 요약"
    assert body["data"]["authored"]["follow_up"] == "직접 작성한 후속 조치"
    assert body["data"]["facts"] == calculated.facts


@pytest.mark.parametrize("has_comparisons", [False, True])
def test_older_definition_keeps_its_original_facts_contract(has_comparisons):
    definition = json.loads(DEFINITION_PATH.read_text())
    removed = [
        "scope_display",
        "document_year_caption",
        "latest_published_display",
        "judgment_change_display",
        "latest_judgment",
    ]
    if not has_comparisons:
        removed.append("comparisons")
    for field in removed:
        definition["calculation_plan"]["outputs"].remove(field)
        definition["facts_schema"]["properties"].pop(field)
        definition["facts_schema"]["required"].remove(field)
    source = PreparedInput(
        "investment_documents_dataset",
        "00000000-0000-4000-8000-000000000001",
        "json",
        json.dumps([_record("DOC_0001", "반도체")], ensure_ascii=False).encode(),
    )
    result = compute(
        definition,
        [source],
        {"company": "삼성전자", "report_date": "2025-02-20"},
        datetime(2025, 1, 1, tzinfo=KST),
        datetime(2025, 2, 20, 8, tzinfo=KST),
    )
    assert ("comparisons" in result.facts) is has_comparisons
    assert "scope_display" not in result.facts
    assert result.facts["documents"]["order"] == ["DOC_0001"]


@pytest.mark.parametrize(
    ("themes", "expected"),
    [(["반도체"], "삼성전자 | 반도체"), (["반도체", "AI"], "삼성전자 | 수록 테마")],
)
def test_company_context_without_theme_uses_unique_source_theme_or_neutral_label(
    themes: list[str], expected: str
):
    records = [
        _record(f"DOC_{index:04}", theme) for index, theme in enumerate(themes, 1)
    ]

    result = _calculate_company_context(
        {"company": "삼성전자", "report_date": "2025-02-20"}, records
    )

    assert result.facts["company_context"]["value"] == expected


def test_declared_input_files_fact_uses_prepared_filename_or_source_role():
    definition = json.loads(DEFINITION_PATH.read_text())
    properties = definition["facts_schema"]["properties"]
    properties["input_files"] = deepcopy(properties["scope_display"])
    definition["facts_schema"]["required"].append("input_files")
    definition["calculation_plan"]["outputs"].append("input_files")
    values = {"company": "삼성전자", "report_date": "2025-02-20"}
    records = [_record("DOC_0001", "반도체")]

    first = _calculate_company_context(
        values,
        records,
        definition=definition,
        filename="/incoming/primary-source.pdf",
    )
    renamed = _calculate_company_context(
        values,
        records,
        definition=definition,
        filename="/incoming/revised-source.pdf",
    )
    unnamed = _calculate_company_context(values, records, definition=definition)

    assert first.facts["input_files"]["value"] == "primary-source.pdf"
    assert renamed.facts["input_files"]["value"] == "revised-source.pdf"
    assert unnamed.facts["input_files"]["value"] == "investment_documents_dataset"
    for result in (first, renamed, unnamed):
        fact = result.facts["input_files"]
        assert fact["unit"] == "none"
        assert fact["status"] == "available"
        assert fact["verification"] == "source_quoted"
        assert fact["evidence_ids"] == result.facts["document_count"]["evidence_ids"]
