"""Select Morning Brief layouts from document structure, never example identity.

The existing selected-period calculations stay untouched. Historical comparison
facts are explicit additional source excerpts, outside the selected-period count.
"""

import re
from datetime import datetime, timedelta


def _primary_variables(text):
    match = re.search(r"핵심 투자 포인트는 (.+?)로 정리할 수 있다", text)
    if match:
        return list(
            dict.fromkeys(
                value.strip() for value in match.group(1).split(",") if value.strip()
            )
        )
    match = re.search(
        r"테마 전반에서는 (.+?)(?:과|와) (.+?)(?:이|가) 동시에 중요", text
    )
    if match:
        return list(dict.fromkeys(value.strip() for value in match.groups()))
    match = re.search(
        r"요약하면 단기적으로는 (.+?)(?:이|가), 중기적으로는 (.+?)(?:이|가) 핵심 변수",
        text,
    )
    if match:
        return list(dict.fromkeys(value.strip() for value in match.groups()))
    return []


def _source_doc(row):
    match = re.match(r"^DOC_\d+_(.+)_([^_]+)\.pdf$", row["pdf_filename"])
    text = str(row["raw_text"])
    judgment = re.search(r"투자 판단 측면에서는 ['\"]([^'\"]+)['\"]", text)
    conclusion = re.search(r"종합 의견은 ['\"]([^'\"]+)['\"]", text)
    sentences = re.split(r"(?<=[.!?])\s+", text)
    indices = [
        i
        for i, sentence in enumerate(sentences)
        if any(
            marker in sentence
            for marker in (
                "핵심 투자 포인트는",
                "테마 전반에서는",
                "요약하면 단기적으로는",
                "종합 의견은",
                "투자 판단 측면에서는",
            )
        )
    ]
    compact = (
        f"{indices[0]}–{indices[-1]}"
        if indices and indices == list(range(indices[0], indices[-1] + 1))
        else ",".join(map(str, indices))
    )
    time = datetime.fromisoformat(row["publish_time"])
    return {
        "source_id": row["doc_id"],
        "company": match.group(1) if match else "기업 미확인",
        "theme": match.group(2) if match else "테마 미확인",
        "time": time,
        "published": time.strftime("%Y.%m.%d %H:%M"),
        "date": time.strftime("%m.%d"),
        "judgment": judgment.group(1) if judgment else "명시 판단 없음",
        "conclusion": conclusion.group(1) if conclusion else "종합 의견 미기재",
        "primary_variables": _primary_variables(text),
        "sentence_indices": indices,
        "reference": row["doc_id"] + (f" [{compact}]" if compact else ""),
    }


def build_variant_facts(raw, selected_ids, cutoff):
    records = [_source_doc(row) for row in raw]
    selected_ids = set(selected_ids)
    selected = sorted(
        (row for row in records if row["source_id"] in selected_ids),
        key=lambda row: (row["time"], row["source_id"]),
    )
    selected_companies = {
        row["company"] for row in selected if row["company"] != "기업 미확인"
    }
    selected_themes = {
        row["theme"] for row in selected if row["theme"] != "테마 미확인"
    }
    first = selected[0] if selected else None
    previous = []
    if len(selected) == 1:
        start = cutoff - timedelta(days=1)
        previous = sorted(
            (
                row
                for row in records
                if row["time"] < start
                and row["company"] == first["company"]
                and row["theme"] == first["theme"]
            ),
            key=lambda row: (row["time"], row["source_id"]),
        )
    history = previous[-1] if previous else None
    primary_count = len(first["primary_variables"]) if first else 0
    # The registered pair layouts reserve three vs two factual lines in the
    # first panel. Unknown extraction uses the more spacious layout.
    variant = (
        "single-history"
        if len(selected) == 1
        else "compact-pair"
        if len(selected) == 2 and 0 < primary_count <= 2
        else None
    )
    common = (
        [
            value
            for value in first["primary_variables"]
            if history and value in history["primary_variables"]
        ]
        if first
        else []
    )
    rows = []
    for record in [history, first] if len(selected) == 1 else []:
        rows.append(
            {
                "date": record["date"] if record else "미수록",
                "judgment": record["judgment"]
                if record
                else "동일 기업·테마 이전 문서 없음",
                "variables": ", ".join(record["primary_variables"]) or "명시 변수 없음"
                if record
                else "비교 근거 미제공",
                "source_id": record["source_id"] if record else None,
                "reference": record["reference"] if record else None,
            }
        )

    def clean(row):
        return (
            {key: value for key, value in row.items() if key != "time"} if row else None
        )

    return {
        "contract": "morning-brief-source-structure/1",
        "form_variant": variant,
        "selection_rule": "selected-count-and-extracted-primary-variable-count",
        "selected_count": len(selected),
        "company_theme_caption": (
            f"{len(selected_companies)}개 기업 / {len(selected_themes)}개 주 테마"
        ),
        "selected_company_count": len(selected_companies),
        "selected_primary_theme_count": len(selected_themes),
        "first_primary_variable_count": primary_count,
        "first_panel_reserved_lines": 2
        if variant in ("compact-pair", "single-history")
        else 3,
        "history_count": len(previous),
        "history": clean(history),
        "current": clean(first),
        "history_id": history["source_id"] if history else "해당 문서 없음",
        "history_published": history["published"]
        if history
        else "이전 발행시각 미제공",
        "common_variables": ", ".join(common) if common else "명시 공통 변수 없음",
        "current_reference": first["reference"] if first else "문서 없음",
        "history_reference": history["reference"] if history else "이전 문서 없음",
        "comparison_rows": rows,
        "history_excluded_from_selected_count": True,
        "requires_additional_pages": len(selected) > 2,
        "gate": "NEEDS_ADDITIONAL_PAGES" if len(selected) > 2 else "PASS",
        "notice": (
            "선택 문서가 2건을 초과했습니다. 상세 패널의 추가 페이지가 필요하며 계산 상세에는 전수가 보존됩니다."
            if len(selected) > 2
            else ""
        ),
    }


def apply_morning_brief_variant(report, tables, scope):
    """Called after existing content_fields/draft_values are built."""
    raw = tables["investment_documents_dataset"].to_dicts()
    documents = next(
        table["rows"]
        for section in report["sections"]
        for table in section["tables"]
        if table["id"] == "documents"
    )
    cutoff = (
        datetime.fromisoformat(str(scope["period"])) + timedelta(hours=8)
        if scope.get("period")
        else max(datetime.fromisoformat(row["publish_time"]) for row in raw).replace(
            hour=8, minute=0, second=0
        )
        + timedelta(days=1)
    )
    facts = build_variant_facts(raw, [row["source_id"] for row in documents], cutoff)
    report.setdefault("layout_facts", {})["morning_brief"] = facts
    if facts["form_variant"]:
        report["form_variant"] = facts["form_variant"]
    if facts["requires_additional_pages"]:
        report.setdefault("warnings", []).append(
            "선택 문서가 2건을 초과했습니다. 원본 두 상세 패널에 전부 표시할 수 없어 추가 페이지가 필요합니다. 계산 상세에는 선택 문서 전수가 보존됩니다."
        )
    if facts["history"]:
        item = facts["history"]
        report.setdefault("content_evidence", {})[
            "morning-history:" + item["source_id"]
        ] = {
            "role": "investment_documents_dataset",
            "record_id": item["source_id"],
            "column": "raw_text",
            "sentence_indices": item["sentence_indices"],
            "offset_basis": "regex sentence split, zero based",
            "excerpt_kind": "prior same-company/theme source, excluded from selected-period counts",
        }
    return report
