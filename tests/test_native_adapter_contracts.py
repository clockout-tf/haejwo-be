"""기존 native 4개 양식의 정식 본문 규칙으로 테스트 어댑터를 확인한다."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import Config
from app.modules.report.service import _legacy_generation_body
from app.modules.report.template_body import formal_template_body
from tests.fixtures.adapters import TestAdapters as FixtureAdapters

DEFINITIONS = (
    Path(__file__).parents[1] / "docs" / "approved_report_templates" / "definitions"
)


@pytest.mark.parametrize(
    "name", ["weekly_report", "periodic_report", "meeting_minutes", "expense_approval"]
)
def test_기존_등록_양식의_필수_항목과_머리글로_시험_초안을_작성한다(tmp_path, name):
    definition = json.loads((DEFINITIONS / f"{name}.json").read_bytes())["schema"]
    table_columns = [
        {
            "section_id": table["section_id"],
            "table": table.get("source_table", 1),
            "headers": table["headers"],
        }
        for table in definition["x-docx-mapping"].get("repeats", [])
        if not table.get("from_followups")
    ]
    proposal = {
        "sections": definition["sections"],
        "user_authored_section_ids": definition.get("x-user-authored-sections", []),
        "table_columns": table_columns,
    }
    raw = "원자료: 지난 업무의 진행 상태와 다음 확인 항목."
    sources = [
        {"kind": "document", "version_id": str(uuid4()), "locator": "본문", "text": raw}
    ]
    adapters = FixtureAdapters(
        Config(
            _env_file=None,
            app_env="test",
            use_test_adapters=True,
            storage_dir=tmp_path / "storage",
        )
    )
    draft = adapters.generate(sources, proposal)
    accepted = _legacy_generation_body(draft, proposal, definition, sources)
    normalized = formal_template_body(accepted, definition)
    assert {section["id"] for section in normalized["sections"]} == {
        section["id"] for section in definition["sections"]
    }
    assert any(raw in section["text"] for section in normalized["sections"])
    assert normalized["followups"] == []
