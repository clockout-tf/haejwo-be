from datetime import datetime

from app.modules.report.public_calculations.morning_brief_variants import (
    build_variant_facts,
)


def _document(doc_id, filename, published):
    return {
        "doc_id": doc_id,
        "pdf_filename": filename,
        "publish_time": published,
        "raw_text": "종합 의견은 관찰을 유지한다.",
    }


def test_company_theme_caption_counts_only_selected_period_documents():
    raw = [
        _document("selected-a", "DOC_1_삼성전자_반도체.pdf", "2025-02-01T01:00:00"),
        _document("selected-b", "DOC_2_SK하이닉스_AI.pdf", "2025-02-01T02:00:00"),
        _document("prior", "DOC_3_현대차_자동차.pdf", "2025-01-30T00:00:00"),
    ]

    facts = build_variant_facts(
        raw,
        {"selected-a", "selected-b"},
        datetime.fromisoformat("2025-02-02T08:00:00"),
    )

    assert facts["selected_count"] == 2
    assert facts["selected_company_count"] == 2
    assert facts["selected_primary_theme_count"] == 2
    assert facts["company_theme_caption"] == "2개 기업 / 2개 주 테마"
