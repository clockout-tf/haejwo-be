"""Weekly cutoff display follows its declared setting and fixed period."""

import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from uuid import UUID

import pytest

from app.core.exceptions import AppError
from app.modules.report.calculations import PreparedInput
from app.modules.report.domain_calculations import compute

DEFINITION = Path(__file__).parent / "fixtures/reports/D04-02-definition.json"
REPORT_DATE = "2025-12-15"
START = datetime.fromisoformat("2025-12-08T00:00:00+09:00")
END = datetime.fromisoformat("2025-12-15T00:00:00+09:00")
RECORDS = [
    {
        "doc_id": "DOC_0001",
        "publish_time": "2025-12-01T00:00:00+09:00",
        "title": "Start of previous window",
        "raw_text": "종합 의견은 중립 의견이 제시된다.",
        "summary_text": "Included at previous-window lower boundary.",
        "pdf_filename": "DOC_0001_Acme_AI.pdf",
    },
    {
        "doc_id": "DOC_0002",
        "publish_time": "2025-12-07T23:59:59+09:00",
        "title": "End of previous window",
        "raw_text": "종합 의견은 긍정 의견이 제시된다.",
        "summary_text": "Included before the report week.",
        "pdf_filename": "DOC_0002_Acme_AI.pdf",
    },
    {
        "doc_id": "DOC_0003",
        "publish_time": "2025-12-08T00:00:00+09:00",
        "title": "Start of report window",
        "raw_text": "종합 의견은 중립 의견이 제시된다.",
        "summary_text": "Included at report-window lower boundary.",
        "pdf_filename": "DOC_0003_Acme_AI.pdf",
    },
    {
        "doc_id": "DOC_0004",
        "publish_time": "2025-12-14T23:59:59+09:00",
        "title": "End of report window",
        "raw_text": "종합 의견은 긍정 의견이 제시된다.",
        "summary_text": "Included before report-window end.",
        "pdf_filename": "DOC_0004_Acme_AI.pdf",
    },
    {
        "doc_id": "DOC_0005",
        "publish_time": "2025-12-15T00:00:00+09:00",
        "title": "Report-window exclusive end",
        "raw_text": "종합 의견은 중립 의견이 제시된다.",
        "summary_text": "Excluded at report-window upper boundary.",
        "pdf_filename": "DOC_0005_Acme_AI.pdf",
    },
]


def calculate(definition):
    source = PreparedInput(
        "investment_documents_dataset",
        str(UUID(int=1)),
        "json",
        json.dumps(RECORDS, ensure_ascii=False).encode(),
        "investment-documents.json",
    )
    return compute(
        definition,
        [source],
        {"report_date": REPORT_DATE},
        START,
        END,
    ).facts


def test_cutoff_label_is_opted_in_and_preserves_weekly_facts():
    definition = json.loads(DEFINITION.read_bytes())
    old = calculate(definition)
    assert "publish_cutoff_label" not in old
    assert old["previous_document_count"]["value"] == 2
    assert old["document_count"]["value"] == 2
    assert old["documents"]["order"] == ["DOC_0003", "DOC_0004"]

    updated = deepcopy(definition)
    updated["calculation_plan"]["outputs"].append("publish_cutoff_label")
    schema = updated["facts_schema"]
    text = schema["properties"]["documents"]["properties"]["rows"][
        "additionalProperties"
    ]["properties"]["company"]
    schema["properties"]["publish_cutoff_label"] = deepcopy(text)
    schema["required"].append("publish_cutoff_label")
    result = calculate(updated)
    assert result["publish_cutoff_label"]["value"] == "08:00"
    for name in (
        "report_date",
        "period_start",
        "period_end",
        "document_count",
        "previous_document_count",
        "documents",
    ):
        assert result[name] == old[name]

    updated["calculation_plan"]["parameters"]["publish_cutoff_local"] = "11:30"
    assert calculate(updated)["publish_cutoff_label"]["value"] == "11:30"
    updated["calculation_plan"]["parameters"]["publish_cutoff_local"] = "bad"
    with pytest.raises(AppError) as error:
        calculate(updated)
    assert error.value.info["code"] == "INVALID_CONTENT"
