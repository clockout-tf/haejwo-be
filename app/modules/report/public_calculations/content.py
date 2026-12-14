"""Deterministic, source-grounded planning and document calculations.

No report example numbers are used as inputs. Editorial decisions remain proposals.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

import polars as pl

from .fact_helpers import group_frames, parse_datetimes, require_table, unique_count
from .serialization import plain


def _require(tables, key, columns):
    return require_table(tables, key, columns)


def _clean(v):
    return plain(v)


def _table(id, title, columns, rows, source, note=""):
    return {
        "id": id,
        "title": title,
        "columns": [{"key": key, "label": label} for key, label in columns],
        "rows": [
            dict({"id": f"{id}_{i + 1}"}, **_clean(row)) for i, row in enumerate(rows)
        ],
        "source": source,
        "note": note,
    }


def _metric(id, label, value, unit, formula, source):
    return {
        "id": id,
        "label": label,
        "value": _clean(value),
        "unit": unit,
        "formula": formula,
        "source": source,
    }


def _section(id, title, body="", metrics=None, tables=None, charts=None):
    return {
        "id": id,
        "title": title,
        "body": body,
        "metrics": metrics or [],
        "tables": tables or [],
        "charts": charts or [],
    }


def _chart(
    id, title, table_id, label_key="label", value_key="count", kind="bar", unit="건"
):
    return {
        "id": id,
        "title": title,
        "table_id": table_id,
        "label_key": label_key,
        "value_key": value_key,
        "kind": kind,
        "unit": unit,
    }


def _report(title, subtitle, summary, sections, notes, warnings=None):
    return _clean(
        {
            "title": title,
            "subtitle": subtitle,
            "summary": summary,
            "sections": sections,
            "calculation_notes": notes,
            "warnings": warnings or [],
            "verification": {
                "level": "raw_computed",
                "notes": "선택 데이터의 원본 행에서 재집계. 설명·판정은 산식과 제한 범위를 확인하세요. 원본 예시의 편집 판단까지 동일함을 보증하지 않습니다.",
            },
        }
    )


def _json_obj(value, fallback):
    if isinstance(value, (dict, list)):
        return (
            {k: v for k, v in value.items() if v is not None}
            if isinstance(value, dict)
            else value
        )
    try:
        return json.loads(value)
    except ValueError, TypeError:
        return fallback


def _counts(series, name="label"):
    return (
        series.cast(pl.String)
        .fill_null("미기재")
        .alias(name)
        .to_frame()
        .group_by(name)
        .len(name="count")
        .sort(["count", name], descending=[True, False])
        .to_dicts()
    )


def _investments(template_id, tables, scope):
    source = "investment_documents_dataset"
    df = _require(
        tables,
        source,
        ["doc_id", "publish_time", "title", "raw_text", "summary_text", "pdf_filename"],
    )
    if df["doc_id"].is_duplicated().any():
        raise ValueError(
            "투자 문서 ID가 중복됩니다. 동일 문서를 정리한 뒤 다시 작성해 주세요."
        )
    df = df.with_columns(parse_datetimes(df["publish_time"]).alias("_time"))
    if df["_time"].null_count():
        raise ValueError("투자 문서 발행 시각 중 해석할 수 없는 값이 있습니다.")
    pattern = r"^DOC_\d+_(.+)_([^_]+)\.pdf$"
    df = df.with_columns(
        pl.col("pdf_filename")
        .str.extract(pattern, 1)
        .fill_null("기업 미확인")
        .alias("_company"),
        pl.col("pdf_filename")
        .str.extract(pattern, 2)
        .fill_null("테마 미확인")
        .alias("_theme"),
        pl.col("raw_text")
        .str.extract(r"투자 판단 측면에서는 ['\"]([^'\"]+)['\"]", 1)
        .fill_null("명시 문구 없음")
        .alias("_judgment"),
    )
    notes = [
        "기업·주 테마는 제공 pdf_filename 명명 규칙에서 추출합니다. 원문 기업과 사업 연관성을 검증한 결과가 아닙니다.",
        "문서 수·판단 문구는 파일 내 수록 현황입니다. 실제 시장 의견·수익률·보유 손익을 뜻하지 않습니다.",
        "문서 ID로 원문을 연결하며 표의 요약은 제공 summary_text 발췌입니다. AI의 새 해석은 제안으로 취급합니다.",
    ]
    warning = [
        "주가·거래량·실적 수치·보유량·작성자 정보가 없어 가격 그래프, 손익, 가치평가를 생성하지 않습니다."
    ]
    period = str(scope.get("period", ""))
    if period:
        try:
            cutoff = datetime.fromisoformat(period).replace(
                hour=0, minute=0, second=0, microsecond=0
            ) + timedelta(hours=8)
        except ValueError:
            raise ValueError("투자 보고일은 YYYY-MM-DD 형식으로 선택해 주세요.")
    else:
        cutoff = df["_time"].max().replace(
            hour=0, minute=0, second=0, microsecond=0
        ) + timedelta(days=1, hours=8)
    theme_document_count = None
    theme_selected = None
    selected = df.filter(pl.col("_time") < cutoff)
    subtitle = f"{cutoff:%Y-%m-%d %H:%M} 직전 수록분"
    if template_id in ("D04-01", "D04-02"):
        if template_id == "D04-01":
            start = cutoff - timedelta(days=1)
        else:
            # The supplied weekly template uses the previous calendar week,
            # even though publication is at 08:00 on the report date.
            week_end = cutoff.replace(
                hour=0, minute=0, second=0, microsecond=0
            ) - timedelta(days=cutoff.weekday())
            start = week_end - timedelta(days=7)
            selected = selected.filter(pl.col("_time") < week_end)
        selected = selected.filter(pl.col("_time") >= start)
        display_end = cutoff if template_id == "D04-01" else week_end
        subtitle = f"{start:%Y-%m-%d %H:%M} ~ {display_end:%Y-%m-%d %H:%M} 미만"
    elif template_id in ("D04-03", "D04-06"):
        selected = selected.filter(pl.col("_time") >= datetime(cutoff.year, 1, 1))
        default_company = "삼성전자" if template_id == "D04-03" else "SK하이닉스"
        company = str(scope.get("company") or default_company)
        company = company.replace(" ", "")
        if company not in set(df["_company"].str.replace_all(" ", "", literal=True)):
            raise ValueError(f"{company} 문서가 없습니다. 수록된 기업을 선택해 주세요.")
        selected = selected.filter(
            pl.col("_company").str.replace_all(" ", "", literal=True) == company
        )
        theme = scope.get("theme")
        if theme:
            selected = selected.filter(pl.col("_theme") == theme)
        subtitle = f"{company} · {subtitle}" + (
            f" · {theme}" if theme else " · 수록 주 테마 전체"
        )
    elif template_id in ("D04-04", "D04-05"):
        selected = selected.filter(pl.col("_time") >= datetime(cutoff.year, 1, 1))
        if template_id == "D04-04":
            if scope.get("theme"):
                selected = selected.filter(pl.col("_theme") == scope["theme"])
                subtitle = f"{scope['theme']} · {subtitle}"
            theme_document_count = len(selected)
            theme_selected = selected
            peers = scope.get("peer_companies")
            if peers is not None:
                if not isinstance(peers, list) or not all(
                    isinstance(peer, str) and peer.strip() for peer in peers
                ):
                    raise ValueError(
                        "비교 기업은 원자료에 수록된 기업명의 목록이어야 합니다."
                    )
                selected = selected.filter(
                    pl.col("_company").is_in(
                        list(dict.fromkeys(peer.strip() for peer in peers))
                    )
                )
        if template_id == "D04-05" and scope.get("company"):
            selected = selected.filter(
                pl.col("_company").str.replace_all(" ", "", literal=True)
                == str(scope["company"]).replace(" ", "")
            )
    if template_id not in ("D04-01", "D04-02"):
        subtitle += f" · {cutoff.year}년 누적"
        notes.append(
            "해당 보고일의 달력 연도 1월 1일부터 보고일 08:00 직전까지 집계합니다."
        )
    selected = selected.sort(["_time", "doc_id"])
    if selected.is_empty():
        raise ValueError(
            "선택한 기준일·기업·테마 조합에 수록 문서가 없습니다. 보고 기준일, 기업 또는 전체 테마를 다시 선택해 주세요."
        )
    title = {
        "D04-01": "하루의 투자 Morning Brief",
        "D04-02": "주간 투자 이슈",
        "D04-03": "기업 업데이트",
        "D04-04": "산업·기업 비교",
        "D04-05": "보유 종목 위험 요인",
        "D04-06": "투자 가설",
    }[template_id]
    docs = _table(
        "documents",
        "검토 문서와 원문 요약",
        [
            ("source_id", "문서 ID"),
            ("published", "발행 시각"),
            ("company", "기업"),
            ("theme", "주 테마"),
            ("judgment", "문서상 판단"),
            ("summary", "제공 요약 발췌"),
        ],
        [
            {
                "source_id": r["doc_id"],
                "published": r["_time"].strftime("%Y-%m-%d %H:%M"),
                "company": r["_company"],
                "theme": r["_theme"],
                "judgment": r["_judgment"],
                "summary": str(r["summary_text"]),
            }
            for r in selected.to_dicts()
        ],
        source,
        "선택 범위의 전수 문서. 표의 판단은 원문 마지막 투자 판단 문장 패턴에서 추출했습니다.",
    )
    themes = _table(
        "themes",
        "주 테마별 수록 문서",
        [("label", "주 테마"), ("count", "문서 수")],
        _counts(selected["_theme"]),
        source,
    )
    judgments = _table(
        "judgments",
        "문서상 판단 표현",
        [("label", "원문 표현"), ("count", "문서 수")],
        _counts(selected["_judgment"]),
        source,
    )
    metrics = [
        _metric(
            "docs",
            "수록 문서",
            len(selected),
            "건",
            "기간·기업·테마 조건으로 선택한 doc_id 수",
            source,
        ),
        _metric(
            "companies",
            "수록 기업",
            unique_count(selected["_company"]),
            "개",
            "선택 문서의 기업 고유값",
            source,
        ),
        _metric(
            "themes",
            "주 테마",
            unique_count(selected["_theme"]),
            "종",
            "선택 문서의 주 테마 고유값",
            source,
        ),
    ]
    sections = [
        _section(
            "overview",
            "오늘의 리서치" if template_id == "D04-01" else "핵심 판단",
            f"선택 범위의 {len(selected):,}개 문서에서 제공 요약과 판단 표현을 추출했습니다. 실제 시장 변화의 근거는 추가 확인해야 합니다.",
            metrics,
        ),
        _section(
            "coverage",
            "기업 및 테마 분석" if template_id == "D04-01" else "문서 구성과 판단 분포",
            tables=[themes, judgments],
            charts=[_chart("theme_chart", "주 테마별 문서 분포", "themes")],
        ),
    ]
    if template_id == "D04-04":
        rows = []
        for company, g in group_frames(selected, "_company"):
            last = g.row(-1, named=True)
            rows.append(
                {
                    "company": company,
                    "count": len(g),
                    "latest": last["_time"].strftime("%Y-%m-%d"),
                    "judgment": last["_judgment"],
                    "themes": ", ".join(sorted(set(g["_theme"]))),
                    "source_id": last["doc_id"],
                }
            )
        if peers := scope.get("peer_companies"):
            selection_order = {
                company.strip(): index for index, company in enumerate(peers)
            }
            rows.sort(
                key=lambda row: selection_order.get(
                    row["company"], len(selection_order)
                )
            )
        sections.append(
            _section(
                "comparison",
                "기업별 비교",
                tables=[
                    _table(
                        "comparison",
                        "기업별 수록 현황 비교",
                        [
                            ("company", "기업"),
                            ("count", "문서 수"),
                            ("latest", "최종 발행일"),
                            ("judgment", "최종 원문 판단"),
                            ("themes", "수록 테마"),
                            ("source_id", "최종 근거 ID"),
                        ],
                        rows,
                        source,
                    )
                ],
            )
        )
    if template_id == "D04-05":
        rows = []
        for (company, theme), g in group_frames(selected, ["_company", "_theme"]):
            latest = g.row(-1, named=True)
            age = int(
                (
                    cutoff.replace(hour=0, minute=0, second=0, microsecond=0)
                    - latest["_time"].replace(hour=0, minute=0, second=0, microsecond=0)
                ).days
            )
            changed = len(g) > 1 and g["_judgment"][-2] != latest["_judgment"]
            risk = bool(re.search("부담|위험|불확실|관망", str(latest["raw_text"])))
            status = (
                "판단 차이·위험 문구 확인"
                if changed or risk
                else ("자료 공백 확인" if age >= 21 else "일반 검토")
            )
            rows.append(
                {
                    "company": company,
                    "theme": theme,
                    "status": status,
                    "days": age,
                    "judgment": latest["_judgment"],
                    "source_id": latest["doc_id"],
                    "previous_source_id": g["doc_id"][-2] if changed else None,
                }
            )
        sections.append(
            _section(
                "risk",
                "판단 차이·밸류에이션 언급·자료 공백",
                "실제 포트폴리오가 없어 수록 기업을 모니터링 후보로 취급합니다. 아래 구분은 손실 확률이나 자동 매매 신호가 아닙니다.",
                tables=[
                    _table(
                        "risk",
                        "검토 대상 목록",
                        [
                            ("company", "기업"),
                            ("theme", "주 테마"),
                            ("status", "검토 구분"),
                            ("days", "최종 발행 후 일수"),
                            ("judgment", "최종 판단"),
                            ("source_id", "근거 ID"),
                        ],
                        rows,
                        source,
                    )
                ],
            )
        )
        notes.append(
            "검토 순서: 직전 문서와 판단이 다르거나 최신 본문에 부담/위험/불확실/관망 표현→우선 확인, 이외 최종 발행일 21일 이상→자료 공백. 실제 보유 여부 미확인."
        )
    sections.append(
        _section(
            "sources",
            "문서상 투자 판단 타임라인"
            if template_id in ("D04-03", "D04-06")
            else "검토 문서와 근거",
            tables=[docs],
        )
    )
    sections.append(
        _section(
            "review",
            "심의 전 필수 확인 항목"
            if template_id == "D04-06"
            else "리서치팀 후속 조치",
            "발행 기관·작성자·원문 출처를 확인하고 실제 실적, 수주, 가격 자료를 보완합니다. AI 연결 시 선택 문서의 근거를 바탕으로 검토 초안을 작성합니다. 투자 실행·목표주가·보유 비중은 이 입력으로 확정하지 않습니다.",
        )
    )
    report = _report(
        title,
        subtitle,
        f"{len(selected):,}개 문서 · {unique_count(selected['_company']):,}개 기업 · {unique_count(selected['_theme']):,}개 주 테마의 수록 자료를 집계했습니다.",
        sections,
        notes,
        warning,
    )
    if template_id == "D04-04":
        labels = {
            "매수 관점 유지": "매수 관점",
            "비중 확대 가능": "비중 확대",
            "중립 의견 유지": "중립",
            "실적 확인 후 접근 권고": "실적 확인",
            "단기 관망 필요": "단기 관망",
        }
        source_judgments = _counts(theme_selected["_judgment"])
        semantic_order = {label: index for index, label in enumerate(labels)}
        source_order = {
            label: index
            for index, label in enumerate(dict.fromkeys(theme_selected["_judgment"]))
        }
        source_judgments.sort(
            key=lambda row: (
                semantic_order.get(row["label"], len(labels)),
                source_order[row["label"]],
            )
        )
        for row in source_judgments:
            row["label"] = labels.get(row["label"], row["label"])
        report["sections"][1]["tables"].append(
            _table(
                "theme_judgments",
                "문서상 판단 분포",
                [("label", "원문 판단"), ("count", "문서 수")],
                source_judgments,
                source,
            )
        )
        latest_days = [
            g["_time"].max().date() for _, g in group_frames(selected, "_company")
        ]
        gap_caption = (
            f"최종 문서 발행일 차이 {(max(latest_days) - min(latest_days)).days}일 (달력일)"
            if len(latest_days) >= 2
            else "비교 기업이 2개 미만으로 발행일 차이를 산출하지 않습니다."
        )
        report.setdefault("layout_facts", {}).update(
            {
                "selected_peer_caption": f"{unique_count(selected['_company']):,}개 기업 / {len(selected):,}건",
                "theme_company_caption": f"{unique_count(theme_selected['_company']):,}개 (산업 소속 아님)",
                "latest_publication_gap_caption": gap_caption,
            }
        )
        report["layout_facts"]["theme_document_count"] = theme_document_count
        report["layout_facts"]["theme_coverage_label"] = (
            f"{scope['theme']} 주 테마 문서"
            if scope.get("theme")
            else "전체 주 테마 문서"
        )
    return report


def build(template_id, tables, scope):
    from .content_display import enrich

    return enrich(template_id, _investments(template_id, tables, scope), tables, scope)
