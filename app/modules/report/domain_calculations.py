"""Reviewed domain modules for fixed public report definitions."""

import hashlib
import re
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.core.contracts import digest
from app.core.exceptions import AppError, require
from app.modules.document import ExtractedDocument, from_blocks
from app.modules.report import (
    audit_risk,
    exhibition,
    learning,
    native_expense,
    storyboard_sources,
)
from app.modules.report.calculations import (
    CalculatedFacts,
    PreparedInput,
    normalize_input,
)
from app.modules.report.flow_body import validate_inline
from app.modules.report.public_calculations import calculation as expanded

KST = ZoneInfo("Asia/Seoul")
INVESTMENT_ROLE = "investment_documents_dataset"
INVESTMENT = ("d04-02", 1)
PUBLIC_DOMAINS = {
    **expanded.MODULES,
    "D01-02": storyboard_sources.MODULE,
    "D04-02": INVESTMENT,
    "D04-03": ("d04-03", 1),
    "D05-01": learning.MODULE,
    "D06-02": exhibition.MODULE,
    "D10-03": audit_risk.MODULE,
}


def allowed_public_domain(template_key: str, module: tuple[str, int]) -> bool:
    return PUBLIC_DOMAINS.get(template_key) == module or (
        template_key in {"D09-01", "D09-02", "D11-01", "D11-02", "D11-03"}
        and module == (template_key.lower(), 2)
    )


FILENAME = re.compile(r"^(DOC_\d+)_(.+?)_(.+)\.pdf$")
JUDGMENT = re.compile(r"투자 판단 측면에서는 ['‘]([^'’]+)['’] 의견이 제시된다")


def validate_scope(
    definition: dict, values: dict, start: datetime, end: datetime
) -> None:
    validate_inline(definition["scope_schema"], values)
    plan = definition["calculation_plan"]
    if plan["mode"] != "domain":
        return
    require(start.tzinfo and end.tzinfo and start < end, "INVALID_CONTENT", 422)
    module = (plan["module_key"], plan["rule_version"])
    if (
        definition["template_key"] == "expense_approval"
        and module == native_expense.MODULE
    ):
        return
    require(
        allowed_public_domain(definition["template_key"], module),
        "INVALID_CONTENT",
        422,
    )
    if definition["template_key"] in expanded.MODULES:
        if "month" in values:
            learning.validate_scope(values, start, end)
        return
    if module in {learning.MODULE, audit_risk.MODULE}:
        learning.validate_scope(values, start, end)
        return
    if module in {exhibition.MODULE, storyboard_sources.MODULE}:
        return
    report_day = date.fromisoformat(values["report_date"])
    if module == PUBLIC_DOMAINS["D04-03"]:
        first = datetime(report_day.year, 1, 1, tzinfo=KST)
        cutoff = datetime.combine(report_day, time(8), KST)
        require((start, end) == (first, cutoff), "INVALID_CONTENT", 422)
        require(
            values["company"].strip() and values.get("theme", "전체").strip(),
            "INVALID_CONTENT",
            422,
        )
        return
    monday = datetime.combine(
        report_day - timedelta(days=report_day.weekday()), time(), KST
    )
    require(
        (start, end) == (monday - timedelta(days=7), monday),
        "INVALID_CONTENT",
        422,
        "보고 기간은 기준일의 직전 달력 주와 일치해야 합니다.",
    )


def _loc(row: dict) -> str:
    return f"record:{row['doc_id']}"


def extract_records(source: PreparedInput, role: dict) -> ExtractedDocument:
    if source.role_id == native_expense.ROLE:
        return native_expense.extract(source, role)
    if source.role_id in storyboard_sources.ROLES:
        return storyboard_sources.extract(source, role)
    if source.role_id in {
        *expanded.ROLES,
        *exhibition.ROLES,
        learning.ROLE,
        *audit_risk.ROLES,
    }:
        return from_blocks(
            [
                {
                    "kind": "paragraph",
                    "locator": "본문",
                    "text": f"계산 입력 자료 ({source.role_id})",
                }
            ]
        )
    require(source.role_id == INVESTMENT_ROLE, "UNSUPPORTED_FORMAT", 422)
    rows = normalize_input(source, role)
    require(len(rows) <= 1000, "INVALID_CONTENT", 422)
    if not rows:
        return from_blocks([{"kind": "paragraph", "locator": "본문", "text": "[]"}])
    return from_blocks(
        [
            {
                "kind": "paragraph",
                "locator": _loc(row),
                "text": "\n".join((row["title"], row["summary_text"], row["raw_text"])),
            }
            for row in rows
        ]
    )


def _fact(value: object, unit: str, proof: str, verification: str) -> dict:
    return {
        "value": value,
        "unit": unit,
        "status": "available" if value is not None else "not_observed",
        "verification": verification,
        "evidence_ids": [proof],
    }


def _company_count(records: list[dict]) -> int:
    companies = set()
    for record in records:
        match = FILENAME.fullmatch(record["pdf_filename"])
        require(match and match[1] == record["doc_id"], "INVALID_CONTENT", 422)
        companies.add(match[2])
    return len(companies)


def _weekly_scope_note(records: list[dict]) -> str:
    if not records:
        return "해당 주간의 문서가 없습니다."
    references = []
    for row in records:
        sentences = re.split(r"(?<=\.)\s+", row["raw_text"].strip())
        evidence = [
            index
            for index, text in enumerate(sentences)
            if JUDGMENT.search(text)
            or text.startswith("종합 의견은 ")
            or "테마 전반에서는" in text
            or "핵심 투자 포인트는" in text
            or ("요약하면" in text and "핵심 변수" in text)
        ]
        numbers = ", ".join(map(str, evidence))
        if len(evidence) > 1 and evidence[-1] - evidence[0] + 1 == len(evidence):
            numbers = f"{evidence[0]}–{evidence[-1]}"
        references.append(row["doc_id"] + (f" [{numbers}]" if evidence else ""))
    return "\n".join([*references, "[ ]: 본문 문장 번호."])


def _investment_row(row: dict, source: PreparedInput, provenance: dict) -> dict:
    identity = row["doc_id"]
    match = FILENAME.fullmatch(row["pdf_filename"])
    require(
        match and match[1] == identity,
        "INVALID_CONTENT",
        422,
        "투자 문서 파일명과 문서 ID가 일치해야 합니다.",
    )
    judgment = JUDGMENT.search(row["raw_text"])
    values = {
        "doc_id": (identity, "none"),
        "published": (row["publish_time"].isoformat(), "datetime"),
        "company": (match[2], "none"),
        "source_theme": (match[3], "none"),
        "source_judgment": (judgment[1] if judgment else None, "none"),
        "source_summary": (row["summary_text"], "none"),
    }
    facts = {}
    for column, (value, unit) in values.items():
        proof = {
            "kind": "direct",
            "refs": [
                {
                    "kind": "document",
                    "version_id": source.version_id,
                    "locator": _loc(row),
                    "extraction_version": "v2",
                }
            ],
            "value_sha256": digest(value),
        }
        key = "e_" + digest(proof)
        provenance[key] = proof
        facts[column] = _fact(value, unit, key, "source_quoted")
    return facts


def _company_update(
    source: PreparedInput,
    records: list[dict],
    values: dict,
    start: datetime,
    end: datetime,
    *,
    include_comparisons: bool = False,
    include_masthead: bool = False,
) -> CalculatedFacts:
    company = "".join(values["company"].split())
    theme = values.get("theme")
    chosen = []
    for row in records:
        if not start <= row["publish_time"] < end:
            continue
        name = FILENAME.fullmatch(row["pdf_filename"])
        require(name and name[1] == row["doc_id"], "INVALID_CONTENT", 422)
        if "".join(name[2].split()) == company and (theme is None or name[3] == theme):
            chosen.append(row)
    chosen.sort(key=lambda row: (row["publish_time"], row["doc_id"]))
    ids = [row["doc_id"] for row in chosen]
    provenance = {}
    rows = {row["doc_id"]: _investment_row(row, source, provenance) for row in chosen}
    judgments = [row["source_judgment"]["value"] for row in rows.values()]
    changes = None
    if judgments and all(item is not None for item in judgments):
        changes = sum(a != b for a, b in zip(judgments, judgments[1:]))
    source_themes = {row["source_theme"]["value"] for row in rows.values()}
    display_theme = theme or (
        next(iter(source_themes)) if len(source_themes) == 1 else "수록 테마"
    )
    company_context = f"{values['company'].strip()} | {display_theme}"
    scope = {
        "start": start.astimezone(KST).isoformat(),
        "end": end.astimezone(KST).isoformat(),
        "timezone": KST.key,
    }
    proof = {
        "kind": "calculation",
        "rule_key": "d04-03",
        "rule_version": 1,
        "input_version_ids": [source.version_id],
        "input_digest": hashlib.sha256(source.content).hexdigest(),
        "scope": scope,
        "selection_digest": digest(
            {"company": company, "theme": theme, "document_ids": ids}
        ),
        "counts": {"selected": len(ids)},
        "numerator": None,
        "denominator": None,
        "normalizer_version": "poc-structured-v1",
        "selection_manifest_ref_id": None,
    }
    key = "e_" + digest(proof)
    provenance[key] = proof
    facts = {
        "report_date": _fact(values["report_date"], "date", key, "raw_computed"),
        "period_start": _fact(scope["start"], "datetime", key, "raw_computed"),
        "period_end": _fact(scope["end"], "datetime", key, "raw_computed"),
        "document_count": _fact(len(ids), "count", key, "raw_computed"),
        "judgment_change_count": _fact(changes, "count", key, "raw_computed"),
        "company_context": _fact(company_context, "none", key, "raw_computed"),
        "documents": {"order": ids, "rows": rows},
    }
    if include_masthead:
        latest = rows[ids[-1]] if ids else None
        latest_published = chosen[-1]["publish_time"] if chosen else None
        facts.update(
            {
                "scope_display": _fact(
                    f"작성일 {values['report_date']}  |  범위 "
                    f"{scope['start'][:10]} ~ {scope['end'][:10]} 08:00 직전",
                    "none",
                    key,
                    "raw_computed",
                ),
                "document_year_caption": _fact(
                    f"{values['report_date'][:4]}년 대상 문서",
                    "none",
                    key,
                    "raw_computed",
                ),
                "latest_published_display": _fact(
                    latest_published.astimezone(KST).strftime("%Y.%m.%d %H:%M:%S")
                    if latest_published
                    else None,
                    "none",
                    latest["published"]["evidence_ids"][0] if latest else key,
                    "source_quoted",
                ),
                "judgment_change_display": _fact(
                    f"{changes}회 / {len(ids)}건" if changes is not None else None,
                    "none",
                    key,
                    "raw_computed",
                ),
                "latest_judgment": deepcopy(latest["source_judgment"])
                if latest
                else _fact(None, "none", key, "source_quoted"),
            }
        )
    if include_comparisons:
        comparisons = {}
        recent = chosen[-3:]
        for previous, current in zip(recent, recent[1:]):
            previous_judgment = rows[previous["doc_id"]]["source_judgment"]["value"]
            current_judgment = rows[current["doc_id"]]["source_judgment"]["value"]
            period = " → ".join(
                row["publish_time"].astimezone(KST).strftime("%Y.%m.%d")
                for row in (previous, current)
            )
            change = (
                f"{previous_judgment} → {current_judgment}"
                if previous_judgment is not None and current_judgment is not None
                else None
            )
            comparisons[current["doc_id"]] = {
                "period": _fact(period, "none", key, "raw_computed"),
                "change": _fact(change, "none", key, "raw_computed"),
            }
        facts["comparisons"] = {"order": list(comparisons), "rows": comparisons}
    return CalculatedFacts(facts, provenance, frozenset(_loc(row) for row in chosen))


def compute(
    definition: dict,
    sources: list[PreparedInput],
    values: dict,
    start: datetime,
    end: datetime,
    *,
    analysis_at: datetime | None = None,
) -> CalculatedFacts:
    validate_scope(definition, values, start, end)
    plan = definition["calculation_plan"]
    if definition["template_key"] == "expense_approval":
        return native_expense.compute(definition, sources, start, end)
    if definition["template_key"] in expanded.MODULES:
        require(analysis_at is not None, "INVALID_STATE")
        result = expanded.compute(definition, sources, values, start, end, analysis_at)
        validate_inline(definition["facts_schema"], result.facts)
        return result
    if (plan["module_key"], plan["rule_version"]) == storyboard_sources.MODULE:
        return storyboard_sources.compute(definition, sources, start, end)
    if (plan["module_key"], plan["rule_version"]) == learning.MODULE:
        return learning.compute(definition, sources, start, end)
    if (plan["module_key"], plan["rule_version"]) == audit_risk.MODULE:
        return audit_risk.compute(definition, sources, start, end)
    if (plan["module_key"], plan["rule_version"]) == exhibition.MODULE:
        return exhibition.compute(definition, sources, values, start, end)
    require(
        len(sources) == 1 and sources[0].role_id == INVESTMENT_ROLE,
        "INVALID_CONTENT",
        422,
    )
    source = sources[0]
    roles = plan["input_roles"]
    require(
        len(roles) == 1 and roles[0]["id"] == INVESTMENT_ROLE, "INVALID_CONTENT", 422
    )
    records = normalize_input(source, roles[0])
    if definition["template_key"] == "D04-03":
        result = _company_update(
            source,
            records,
            values,
            start,
            end,
            include_comparisons="comparisons" in plan["outputs"],
            include_masthead="scope_display" in plan["outputs"],
        )
        if "source_references" in definition["facts_schema"]["properties"]:
            from .public_calculations.content_display import _comparison_reference

            selected = set(result.facts["documents"]["order"])
            chosen = sorted(
                (row for row in records if row["doc_id"] in selected),
                key=lambda row: (row["publish_time"], row["doc_id"]),
            )
            proof = result.facts["document_count"]["evidence_ids"][0]
            result.facts["source_references"] = _fact(
                "\n".join(_comparison_reference(row) for row in chosen)
                if chosen
                else "선정 조건에 맞는 문서가 없습니다.",
                "none",
                proof,
                "source_quoted",
            )
        if "input_files" in definition["facts_schema"]["properties"]:
            proof = result.facts["document_count"]["evidence_ids"][0]
            result.facts["input_files"] = _fact(
                Path(source.filename).name if source.filename else source.role_id,
                "none",
                proof,
                "source_quoted",
            )
        document_rows = definition["facts_schema"]["properties"]["documents"][
            "properties"
        ]["rows"]
        if any(
            isinstance(row_schema, dict)
            and "source_basis" in row_schema.get("properties", {})
            for row_schema in [
                *document_rows.get("patternProperties", {}).values(),
                document_rows.get("additionalProperties"),
            ]
        ):
            from .public_calculations.content_display import _comparison_basis

            sources = {row["doc_id"]: row for row in records}
            for identity, row in result.facts["documents"]["rows"].items():
                value = _comparison_basis(sources[identity])
                proof = {
                    "kind": "direct",
                    "refs": [
                        {
                            "kind": "document",
                            "version_id": source.version_id,
                            "locator": _loc(sources[identity]),
                            "extraction_version": "v2-source-basis",
                        }
                    ],
                    "value_sha256": digest(value),
                }
                evidence_id = "e_" + digest(proof)
                result.provenance[evidence_id] = proof
                row["source_basis"] = _fact(value, "none", evidence_id, "source_quoted")
        if any(
            isinstance(row_schema, dict)
            and "published_short_date" in row_schema.get("properties", {})
            for row_schema in [
                *document_rows.get("patternProperties", {}).values(),
                document_rows.get("additionalProperties"),
            ]
        ):
            for row in result.facts["documents"]["rows"].values():
                published = row["published"]
                row["published_short_date"] = _fact(
                    datetime.fromisoformat(published["value"])
                    .astimezone(KST)
                    .strftime("%m.%d")
                    if published["status"] == "available"
                    else None,
                    "none",
                    published["evidence_ids"][0],
                    "source_quoted",
                )
        comparison_schemas = (
            definition["facts_schema"]["properties"]
            .get("comparisons", {})
            .get("properties", {})
            .get("rows", {})
        )
        row_schemas = [
            *comparison_schemas.get("patternProperties", {}).values(),
            comparison_schemas.get("additionalProperties"),
        ]
        if any(
            isinstance(schema, dict) and "short_period" in schema.get("properties", {})
            for schema in row_schemas
        ):
            for row in result.facts.get("comparisons", {}).get("rows", {}).values():
                period = row["period"]
                row["short_period"] = {
                    **deepcopy(period),
                    "value": " → ".join(
                        datetime.strptime(part, "%Y.%m.%d").strftime("%m.%d")
                        for part in period["value"].split(" → ")
                    ),
                }
        validate_inline(definition["facts_schema"], result.facts)
        return result
    cutoff_time = time(8)
    if "publish_cutoff_label" in plan["outputs"]:
        try:
            configured = time.fromisoformat(plan["parameters"]["publish_cutoff_local"])
        except (KeyError, TypeError, ValueError) as error:
            raise AppError(
                "INVALID_CONTENT", 422, "게시 마감 시각 설정을 확인하세요."
            ) from error
        require(
            configured.tzinfo is None
            and not configured.second
            and not configured.microsecond,
            "INVALID_CONTENT",
            422,
        )
        cutoff_time = configured
    cutoff = datetime.combine(
        date.fromisoformat(values["report_date"]), cutoff_time, KST
    )
    ordered = sorted(records, key=lambda row: (row["publish_time"], row["doc_id"]))
    current = [
        row for row in ordered if start <= row["publish_time"] < min(end, cutoff)
    ]
    previous = [
        row
        for row in ordered
        if start - timedelta(days=7) <= row["publish_time"] < start
    ]
    current_ids = [row["doc_id"] for row in current]
    previous_ids = [row["doc_id"] for row in previous]
    proof = {
        "kind": "calculation",
        "rule_key": INVESTMENT[0],
        "rule_version": INVESTMENT[1],
        "input_version_ids": [source.version_id],
        "input_digest": hashlib.sha256(source.content).hexdigest(),
        "scope": {
            "start": start.astimezone(KST).isoformat(),
            "end": end.astimezone(KST).isoformat(),
            "timezone": KST.key,
        },
        "selection_digest": digest({"current": current_ids, "previous": previous_ids}),
        "counts": {"current": len(current), "previous": len(previous)},
        "numerator": None,
        "denominator": None,
        "normalizer_version": "poc-structured-v1",
        "selection_manifest_ref_id": None,
    }
    key = "e_" + digest(proof)
    provenance = {key: proof}
    facts = {
        "report_date": _fact(values["report_date"], "date", key, "raw_computed"),
        "period_start": _fact(proof["scope"]["start"], "datetime", key, "raw_computed"),
        "period_end": _fact(proof["scope"]["end"], "datetime", key, "raw_computed"),
        "document_count": _fact(len(current), "count", key, "raw_computed"),
        "previous_document_count": _fact(len(previous), "count", key, "raw_computed"),
        "documents": {
            "order": current_ids,
            "rows": {
                row["doc_id"]: _investment_row(row, source, provenance)
                for row in current
            },
        },
    }
    if "target_companies" in plan["outputs"]:
        comparison = f"{_company_count(current)}개 / 전주 {_company_count(previous)}개"
        facts["target_companies"] = _fact(comparison, "none", key, "raw_computed")
    if "scope_note" in plan["outputs"]:
        facts["scope_note"] = _fact(
            _weekly_scope_note(current), "none", key, "raw_computed"
        )
    if "publish_cutoff_label" in plan["outputs"]:
        facts["publish_cutoff_label"] = _fact(
            cutoff_time.strftime("%H:%M"), "none", key, "raw_computed"
        )
    validate_inline(definition["facts_schema"], facts)
    return CalculatedFacts(
        facts, provenance, frozenset(_loc(row) for row in current + previous)
    )
