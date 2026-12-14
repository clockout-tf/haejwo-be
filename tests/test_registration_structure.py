"""원본의 구조와 작성 예시 값 사이 경계를 검사한다."""

from pathlib import Path
from uuid import uuid4

import pytest

from app.use_cases.template_candidate import DOCX, PDF, build_candidate

FIXTURES = Path(__file__).with_name("fixtures") / "reports"


@pytest.mark.parametrize(
    "fixture",
    [
        "blank-weekly.pdf",
        "blank-weekly.docx",
        "completed-weekly.pdf",
        "completed-weekly.docx",
    ],
)
def test_병합제목과_원본_라벨이_유지되고_예시값은_재사용되지_않는다(fixture):
    mime = PDF if fixture.endswith(".pdf") else DOCX
    candidate, issues = build_candidate(
        {"title": "새 양식", "id": str(uuid4()), "owner_id": str(uuid4())},
        (FIXTURES / fixture).read_bytes(),
        mime,
    )
    elements = candidate["document_spec"]["blocks"]
    labels = {item.get("label") for item in elements}
    assert {"진행 요약", "다음 주 계획"} <= labels
    table = next(item for item in elements if item["kind"] == "table")
    assert table["title"] == "처리 현황"
    assert [item["title"] for item in table["columns"]] == ["항목", "값"]
    sample = candidate["sample_data"]["authored"]
    rows = sample[table["row_source"]["field_id"]]["rows"]
    assert [(row["c1"], row["c2"]) for row in rows.values()] == [
        ("완료 건수", ""),
        ("완료율", ""),
    ]
    assert "20%" not in str(sample)
    assert any(issue["code"] == "MERGED_HEADER_REFLOW" for issue in issues)
