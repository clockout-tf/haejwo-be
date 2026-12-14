"""Display facts and explicit editorial defaults for the supplied content forms.

Runtime reads only selected source records. The example reports are never inputs.
Proposals are drafts, distinct from source excerpts and calculated counts.
"""

from __future__ import annotations

import calendar
import json
import re
from collections import Counter
from datetime import datetime, timedelta


def _object(v):
    if isinstance(v, dict):
        return v
    try:
        return json.loads(v)
    except ValueError, TypeError:
        return {}


def _rows(report, ident):
    return next(
        (
            t["rows"]
            for s in report["sections"]
            for t in s["tables"]
            if t["id"] == ident
        ),
        [],
    )


def _source(tables, name):
    return tables[name].to_dicts()


def enrich(template_id, report, tables, scope):
    fields, drafts, evidence = {}, {}, {}
    _investment(template_id, report, tables, scope, fields, drafts, evidence)
    report.setdefault("layout_facts", {})["content_fields"] = fields
    report["draft_values"] = drafts
    report["content_evidence"] = evidence
    if template_id == "D04-01":
        from .morning_brief_variants import apply_morning_brief_variant

        apply_morning_brief_variant(report, tables, scope)
        variant = report["layout_facts"]["morning_brief"]
        records = [variant["history"], variant["current"]] if variant["history"] else []
        comparison_rows = [
            {
                "source_id": row["source_id"],
                "published": row["published"],
                "short_date": row["date"],
                "judgment": row["judgment"],
                "variables": ", ".join(row["primary_variables"]) or "명시 변수 없음",
                "reference": row["reference"],
                "common_variables": variant["common_variables"],
            }
            for row in records
        ]
        report["layout_facts"]["daily_comparison_documents"] = comparison_rows
        report["layout_facts"]["daily_prior_documents"] = comparison_rows[:1]
        drafts["comparison_variables"] = {
            "order": [row["source_id"] for row in comparison_rows],
            "rows": {
                row["source_id"]: {"variables": row["variables"]}
                for row in comparison_rows
            },
        }
    return report


# Authored teaching checks, selected by an explicit concept rule and attached to
# the actual question/rubric. These are test proposals, never observed responses.
RUBRIC_RULES = [
    (
        "MA0401",
        "completeness",
        "등분·분모·분자를 질문의 피자 맥락에서 평가한다.",
        "질문 밖의 분수 분류를 필수로 요구하는지 검토",
        "등분과 분자·분모 설명을 필수로 제안",
        "피자를 똑같이 여섯 조각 낸 것 중 하나는 육분의 일이야.",
        "한 조각의 크기와 분모를 서로 바꿔 설명한다.",
        "필수 개념의 오류와 확장 설명 생략을 별도 판정한다.",
    ),
    (
        "MA0404",
        "accuracy",
        "정확값과 반올림한 근삿값의 인정 조건을 나눈다.",
        "정확값과 근삿값을 동등하게 인정하는지 검토",
        "근삿값에는 반올림 자릿수 표기를 제안",
        "삼분의 이는 순환소수이며 반올림한 값에는 약이라는 조건을 붙여.",
        "유한소수를 삼분의 이의 정확한 값이라고 단정한다.",
        "순환 표기 또는 근삿값 조건을 확인한다.",
    ),
    (
        "MA0605",
        "accuracy",
        "원주율을 포함한 정확값과 조건부 근삿값을 모두 검토한다.",
        "원주율의 가정 없이 특정 근삿값을 요구하는지 검토",
        "공식·대입·원주율 조건·부피 단위를 확인",
        "부피는 밑넓이에 높이를 곱해 구하고 원주율의 가정을 표시해.",
        "반지름의 제곱을 생략하거나 면적 단위를 부피로 사용한다.",
        "대입값과 단위를 검수하고 원주율 선택은 조건을 확인한다.",
    ),
    (
        "SC0801",
        "accuracy",
        "총괄 반응식의 방향과 실제 생화학적 경로를 구분한다.",
        "역반응이라는 표현의 범위를 검토",
        "물질·에너지·장소를 구분하는 비교를 제안",
        "광합성과 호흡은 물질의 출입과 에너지 전환을 비교할 수 있어.",
        "실제 반응 경로 전체가 그대로 역전된다고 설명한다.",
        "총괄식과 경로를 혼동하지 않는지 교과 검수한다.",
    ),
    (
        "EN0802",
        "accuracy",
        "문법의 정확성과 설명 범위를 서로 다른 항목으로 평가한다.",
        "같은 용법 누락을 여러 항목에서 감점하는지 검토",
        "정확성·완전성의 감점 근거를 분리",
        "현재완료는 현재와 이어지는 맥락, 과거형은 끝난 과거 맥락을 비교해.",
        "두 시제를 언제나 바꿔 쓸 수 있다고 단정한다.",
        "제시한 예문의 정확성과 요구된 용법 범위를 따로 판정한다.",
    ),
]
SERIES = {
    "개념_설명": ("A", 2, "개념과 사례를 순서대로 공개"),
    "비교_분석": ("B", 3, "공통 기준의 두 열 비교"),
    "문제_풀이": ("C", 3, "풀이 단계와 오류 위치를 비교"),
    "요약_정리": ("D", 1, "핵심 용어와 확인 질문 카드"),
}


WORK_TYPES = {
    "file_search": (
        "파일 검색",
        "문서명·검색 범위",
        "문서의 버전과 검색 권한은 확인됐나요?",
    ),
    "attendance_check": (
        "출결 확인",
        "대상·날짜·확인 항목",
        "출석·지각·결석 중 확인할 항목은 무엇인가요?",
    ),
    "schedule_create": (
        "일정 생성",
        "제목·일시·참석자",
        "참석자와 일정의 확정 여부를 확인했나요?",
    ),
    "task_create": (
        "업무 등록",
        "업무명·담당·기한",
        "담당자의 수락과 완료 기준을 확인했나요?",
    ),
    "meeting_reschedule": (
        "일정 변경",
        "기존 일정·새 일정",
        "변경 승인과 참석자 확인이 끝났나요?",
    ),
    "mentoring_request": (
        "멘토링 요청",
        "멘토·주제·희망 일정",
        "희망 일정과 멘토의 수락을 구분했나요?",
    ),
    "notice_send": (
        "공지 발송",
        "제목·대상·채널",
        "본문·대상과 발송 승인 여부를 확인했나요?",
    ),
    "survey_request": (
        "설문 요청",
        "설문·대상·기한",
        "설문 링크와 대상 범위는 확인됐나요?",
    ),
    "room_reserve": (
        "회의실 예약",
        "장소·일시·인원",
        "장소의 가용성과 예약 승인을 확인했나요?",
    ),
    "interview_schedule": (
        "면접 일정",
        "후보자·일시·면접관",
        "후보자와 면접관의 참석 가능 여부를 확인했나요?",
    ),
}


def _comparison_basis(record):
    """Return source-extracted variables and conclusion, preserving the full summary."""
    from .morning_brief_variants import _primary_variables

    text = record["raw_text"]
    variables = ", ".join(_primary_variables(text))
    conclusion = re.search(r"종합 의견은 ['\"]([^'\"]+)['\"]", text)
    parts = [variables, conclusion.group(1) if conclusion else ""]
    return " | ".join(part for part in parts if part) or None


def _comparison_reference(record):
    """정성 판단과 그 직전 맥락 문장의 실제 원문 범위를 표시한다."""
    sentences = re.split(r"(?<=[.!?])\s+", record["raw_text"])
    indices = [
        index
        for index, sentence in enumerate(sentences)
        if "종합 의견" in sentence or "투자 판단 측면에서는" in sentence
    ]
    if not indices:
        return record["doc_id"]
    conclusions = [index for index in indices if "종합 의견" in sentences[index]]
    first = min(indices)
    if conclusions:
        first = min(first, max(min(conclusions) - 1, 0))
    last = max(indices)
    span = str(first) if first == last else f"{first}–{last}"
    return f"{record['doc_id']} [{span}]"


def _investment(tid, report, tables, scope, f, d, evidence):
    raw = _source(tables, "investment_documents_dataset")
    source_by_id = {r["doc_id"]: r for r in raw}
    docs = []
    for row in _rows(report, "documents"):
        r = source_by_id[row["source_id"]]
        text = r["raw_text"]
        sentences = re.split(r"(?<=[.!?])\s+", text)
        factors = list(
            dict.fromkeys(
                re.findall(
                    r"최근 발표된 데이터에 따르면 (.+?)(?:이|가) 실적 변수", text
                )
            )
        )
        if not factors:
            summary_variables = re.search(
                r"요약하면 단기적으로는 (.+?)(?:이|가), 중기적으로는 (.+?)(?:이|가) 핵심 변수",
                text,
            )
            if summary_variables:
                factors = list(dict.fromkeys(summary_variables.groups()))
        conclusion = re.search(r"종합 의견은 ['\"]([^'\"]+)['\"]", text)
        q = dict(
            row,
            title=r["title"],
            time=datetime.fromisoformat(r["publish_time"]),
            factors=factors,
            variables="·".join(factors[:2]) or "명시 변수 없음",
            conclusion=conclusion.group(1) if conclusion else "종합 의견 미기재",
        )
        relevant = [
            i
            for i, s in enumerate(sentences)
            if "종합 의견" in s
            or "투자 판단" in s
            or any(
                v in s and ("실적 변수" in s or "핵심 변수" in s) for v in factors[:2]
            )
        ]
        q["ref"] = r["doc_id"] + (
            " [" + ",".join(map(str, relevant)) + "]" if relevant else ""
        )
        docs.append(q)
        evidence[r["doc_id"]] = {
            "role": "investment_documents_dataset",
            "record_id": r["doc_id"],
            "column": "raw_text",
            "sentence_indices": relevant,
            "offset_basis": "regex sentence split, zero based",
            "excerpt_kind": "source wording, not verified facts",
        }
    cutoff = (
        datetime.fromisoformat(str(scope["period"])) + timedelta(hours=8)
        if scope.get("period")
        else max(x["time"] for x in docs).replace(hour=8, minute=0, second=0)
        + timedelta(days=1)
    )

    def doc(i):
        return (
            docs[i]
            if i < len(docs)
            else {
                "source_id": "해당 문서 없음",
                "published": "—",
                "company": "문서 없음",
                "theme": "—",
                "judgment": "판단 없음",
                "summary": "선택 범위의 추가 문서가 없습니다.",
                "title": "추가 문서 없음",
                "time": None,
                "variables": "—",
                "conclusion": "—",
                "ref": "—",
            }
        )

    latest = doc(len(docs) - 1)

    def dt(x, fmt="%m.%d"):
        return x["time"].strftime(fmt) if x["time"] else "—"

    def F(n, v, p=1):
        f[f"p{p:02}_line{n:03}"] = v

    def D(n, v, p=1):
        d[f"p{p:02}_line{n:03}"] = v

    def refs(nums, items=docs, p=1):
        for i, n in enumerate(nums):
            F(n, items[i]["ref"] if i < len(items) else "—", p)

    theme_counts = Counter(r["theme"] for r in docs)
    judgments = Counter(r["judgment"] for r in docs)
    top_themes = sorted(theme_counts, key=lambda x: (-theme_counts[x], x))
    companies = sorted({r["company"] for r in docs})
    company = scope.get("company") or (
        companies[0] if len(companies) == 1 else "선택 기업"
    )
    theme = scope.get("theme") or (
        top_themes[0] if len(top_themes) == 1 else "수록 테마"
    )
    if tid == "D04-01":
        for row in _rows(report, "documents"):
            row["reference"] = _comparison_reference(source_by_id[row["source_id"]])
        d["company_theme_notes"] = {
            "order": [row["source_id"] for row in docs],
            "rows": {
                row["source_id"]: {
                    "heading": row["company"] + " / " + row["theme"],
                    "body": row["title"],
                    "reference": row["judgment"]
                    + " | "
                    + dt(row, "%m.%d %H:%M")
                    + " | "
                    + row["source_id"],
                }
                for row in docs
            },
        }
        d["agenda_notes"] = {
            "order": ["company_theme", "earnings_evidence"],
            "rows": {
                "company_theme": {
                    "topic": "기업·테마 연결 검증",
                    "request": "공시·IR과 실제 사업부 자료 확인",
                },
                "earnings_evidence": {
                    "topic": "실적 연결 검증",
                    "request": "매출·수주·원가의 근거 자료 확인",
                },
            },
        }
        start = cutoff - timedelta(days=1)
        F(5, cutoff.strftime("%Y.%m.%d"))
        F(
            6,
            cutoff.strftime("%Y년 %m월")
            + " / "
            + "월화수목금토일"[cutoff.weekday()]
            + "요일",
        )
        f["calendar_selected_day"] = str(cutoff.day)
        f["calendar_source_period"] = (
            cutoff.strftime("%B %Y").upper()
            + " / "
            + "월화수목금토일"[cutoff.weekday()]
            + "요일"
        )
        f["calendar_weeks"] = [
            {
                "id": f"week_{index}",
                **{
                    f"d{day_index}": str(day) if day else "\u00a0"
                    for day_index, day in enumerate(week)
                },
            }
            for index, week in enumerate(
                calendar.Calendar(firstweekday=6).monthdayscalendar(
                    cutoff.year, cutoff.month
                ),
                1,
            )
        ]
        first = cutoff.replace(day=1)
        shift = (first.weekday() + 1) % 7
        days = calendar.monthrange(first.year, first.month)[1]
        for i in range(42):
            f[f"calendar_{i}"] = (
                str(i - shift + 1) if 1 <= i - shift + 1 <= days else "\u00a0"
            )
        F(46, f"{len(docs):02}")
        F(48, f"{len(companies)}개 기업 / {len(theme_counts)}개 테마")
        F(50, start.strftime("%m.%d %H:%M") + "부터")
        F(51, cutoff.strftime("%m.%d %H:%M") + " 직전")
        F(53, "주가·지수·환율 미수록")
        F(55, "출처 미검증")
        F(56, "시간대 미상")
        F(58, "정성 문서 수록 현황입니다. 원문 근거와 확인 과제를 구분합니다.")
        D(61, "·".join(top_themes[:2]) + " 문서의 근거 확인")
        F(
            62,
            f"선택 구간에 {len(docs)}개 문서가 수록됐습니다. 기업·테마의 사업 연결과 원문 판단은 추가 검증이 필요합니다.",
        )
        for i, (a, b, c) in enumerate([(65, 66, 67), (68, 69, 70)]):
            q = doc(i)
            F(a, q["company"] + " / " + q["theme"])
            F(b, q["title"])
            F(c, q["judgment"] + " | " + dt(q) + " | " + q["source_id"])
        D(72, "기업·테마 연결 검증")
        D(73, "공시·IR과 실제 사업부 자료 확인")
        D(74, "실적 연결 검증")
        D(75, "매출·수주·원가의 근거 자료 확인")
        F(76, "문서상 판단은 제공 원문 표현이며 매매 의견이 아닙니다.")
        D(4, "선택 문서의 주장과 근거 점검", 2)
        F(5, cutoff.strftime("%Y.%m.%d %H:%M") + " | 발행 시점 기준", 2)
        F(7, f"{len(docs):02}", 2)
        for i, nums in enumerate([[9, 10, 11, 12, 13], [14, 15, 16, 17, 18]]):
            q = doc(i)
            for n, v in zip(
                nums,
                [
                    q["company"],
                    q["theme"],
                    q["judgment"],
                    dt(q, "%m.%d %H:%M:%S"),
                    q["source_id"],
                ],
            ):
                F(n, v, 2)
        refs([20, 21], p=2)
        for i, nums in enumerate([(24, 25, 26, 30), (32, 33, 34, 37)]):
            q = doc(i)
            a, b, c, e = nums
            F(a, q["company"] + " | " + q["theme"], 2)
            F(b, q["judgment"], 2)
            F(
                c,
                "문서상 변수: "
                + q["variables"]
                + ". 종합 의견: "
                + q["conclusion"]
                + ".",
                2,
            )
            D(
                e,
                q["company"]
                + "의 "
                + q["theme"]
                + " 관련 사업 연결과 실적 근거를 실제 공시·IR로 확인할 것을 제안합니다.",
                2,
            )
        for n, v in {
            42: "기업·테마 검증",
            43: "발행 기관·공시·IR 원문",
            44: "실적 근거 확인",
            45: "사업부 실적·수요·원가 자료",
        }.items():
            D(n, v, 2)
    elif tid == "D04-02":
        week_end = cutoff.replace(hour=0) - timedelta(days=cutoff.weekday())
        start = week_end - timedelta(days=7)
        previous = []
        for r in raw:
            time = datetime.fromisoformat(r["publish_time"])
            if start - timedelta(days=7) <= time < start:
                match = re.match(r"^DOC_\d+_(.+)_([^_]+)\.pdf$", r["pdf_filename"])
                previous.append(
                    {
                        "company": match.group(1) if match else "미확인",
                        "theme": match.group(2) if match else "미확인",
                        "source_id": r["doc_id"],
                    }
                )
        D(4, "·".join(top_themes[:2]) + " 중심의 수록 문서 점검")
        F(8, f"신규 문서 / 전주 {len(previous)}건")
        F(10, f"{len(companies)}개 / 전주 {len({x['company'] for x in previous})}개")
        for i, n in enumerate([12, 13, 14]):
            F(
                n,
                f"{top_themes[i]} {theme_counts[top_themes[i]]}건"
                if i < len(top_themes)
                else "추가 테마 없음",
            )
        js = sorted(judgments, key=lambda k: (-judgments[k], k))
        for i, n in enumerate([16, 17, 18, 19]):
            F(n, f"{js[i]} {judgments[js[i]]}건" if i < len(js) else "추가 판단 없음")
        pc = Counter(x["theme"] for x in previous)
        F(
            21,
            " / ".join(f"{k} {v}건" for k, v in sorted(pc.items())) or "전주 문서 없음",
        )
        refs([24, 25, 26, 27, 28])
        F(
            31,
            f"이번 주 {len(docs)}건, 전주 {len(previous)}건의 수록 문서를 비교했습니다. 주요 테마는 "
            + ", ".join(top_themes[:3])
            + ". 실제 시장 관심도의 변화가 아닙니다.",
        )
        nums = [
            (38, 39, 40, 41),
            (42, 43, 44, 45),
            (46, 47, 48, 50),
            (51, 52, 53, 54),
            (55, 56, 57, 58),
        ]
        for i, (a, b, c, e) in enumerate(nums):
            q = doc(i)
            F(a, dt(q))
            F(b, q["company"])
            F(c, q["theme"] + " / " + q["variables"])
            F(e, q["judgment"])
        D(
            60,
            "같은 기업·테마의 과거 문서와 최신 판단을 대조하고 발행 주체·원문 근거를 확인하도록 제안합니다.",
        )
        D(
            62,
            "기업의 실제 사업부와 테마 연결, 매출·수주·원가 자료를 확인한 뒤 해석을 보완합니다.",
        )
        F(
            64,
            "전주 근거: "
            + ", ".join(x["source_id"] for x in previous)
            + ". 범위 밖 문서는 주간 집계에 포함하지 않습니다.",
        )
    elif tid == "D04-03":
        F(3, str(company) + " | " + str(theme))
        D(4, "원문 판단 변화와 실증 자료 확인")
        F(8, f"{cutoff.year}년 대상 문서")
        F(10, dt(latest, "%Y.%m.%d"))
        F(11, dt(latest, "%H:%M:%S"))
        changes = sum(a["judgment"] != b["judgment"] for a, b in zip(docs, docs[1:]))
        F(13, f"{changes}회 / {len(docs)}건")
        F(15, latest["judgment"])
        F(17, "미제공 / 산출 불가")
        refs([19, 20, 21])
        F(
            24,
            f"선택한 {len(docs)}건에서 판단 표현 변경이 {changes}회 관측됩니다. 동일 작성자의 의견 조정 또는 실제 시장 변화로 해석하지 않습니다.",
        )
        shown = docs[-3:]
        for i, (a, b, c) in enumerate([(28, 29, 30), (31, 32, 33), (34, 35, 36)]):
            q = shown[i] if i < len(shown) else doc(len(docs))
            F(a, dt(q) + " " + q["judgment"])
            F(b, q["variables"] + " | " + q["conclusion"])
            F(c, q["source_id"])
        for i, nums in enumerate([(41, 42, 43), (44, 45, 47)]):
            if i + 1 < len(shown):
                a, b = shown[i : i + 2]
                values = [
                    dt(a) + " → " + dt(b),
                    a["judgment"] + " → " + b["judgment"],
                    "발행 주체·사업 실적 대조",
                ]
            else:
                values = ["비교 문서 없음", "동일 범위 과거 문서 필요", "원문 확보"]
            for n, v in zip(nums, values):
                (d if n in [43, 47] else f)[f"p01_line{n:03}"] = v
        D(
            49,
            "발행 기관·작성자와 동일 사업부의 실적·가격 자료를 확보해 문서 표현의 차이를 검증하는 후속 조치를 제안합니다.",
        )
    elif tid == "D04-04":
        latest_by_company = {row["company"]: row["time"].date() for row in docs}
        F(3, f"{theme} | 산업·기업 비교")
        D(4, "·".join(companies) + "의 원문 변수 비교")
        F(8, f"{theme} 문서")
        F(10, f"{len(companies)}개 기업 / {len(docs)}건")
        F(12, f"{len(companies)}개 · 실제 산업 소속 미확인")
        js = sorted(judgments, key=lambda k: (-judgments[k], k))
        for i, n in enumerate([14, 15, 16, 17, 18]):
            F(n, f"{js[i]} {judgments[js[i]]}건" if i < len(js) else "추가 판단 없음")
        if len(latest_by_company) > 1:
            published = latest_by_company.values()
            gap = (max(published) - min(published)).days
            F(20, f"기업별 최종 발행 시점 범위 {gap}일 · 달력일 기준")
        else:
            F(20, "관측된 비교 기업은 한 곳입니다.")
        refs([23, 24, 25, 26, 27, 28])
        report.setdefault("layout_facts", {})["comparison_source_references"] = [
            {
                "source_id": row["source_id"],
                "reference": _comparison_reference(source_by_id[row["source_id"]]),
            }
            for row in docs
        ]
        F(31, f"선택 기업과 테마에 맞는 문서 {len(docs)}건의 원문 판단 분포입니다.")
        D(
            58,
            "기업별 제품 구성·판매량·가격·원가와 공시 자료를 같은 조건에서 대조하고, 테마의 실제 사업 연결을 먼저 검증하도록 제안합니다.",
        )
        F(
            61,
            "주가·실적 전망·보유량이 없어 상대가치와 손익은 산출하지 않습니다. 본문은 수록 문서의 표현을 비교한 자료입니다.",
        )
    elif tid == "D04-05":
        risks = _rows(report, "risk")
        # An explicitly empty registered list must remain empty in the display.
        watchlist = scope.get("watchlist", [])
        f["watchlist_count"] = len(watchlist)
        chosen = []
        for company_name, theme_name in watchlist:
            match = next(
                (
                    r
                    for r in risks
                    if r["company"].replace(" ", "") == company_name.replace(" ", "")
                    and r["theme"] == theme_name
                ),
                None,
            )
            if match:
                chosen.append(match)
        evidence["watchlist"] = {
            "kind": "registered_hypothetical_scope",
            "pairs": watchlist,
            "actual_holdings": False,
        }
        F(4, "문서 표현 차이·위험 언급·자료 공백")
        F(7, f"{len(chosen):02}")
        for i, n in enumerate([10, 11, 13, 15]):
            F(
                n,
                chosen[i]["company"] + " / " + chosen[i]["theme"]
                if i < len(chosen)
                else "해당 후보 없음",
            )
        F(
            17,
            "판단 변화·명시적 위험 표현을 먼저 검토하고, 최종 문서가 21일 이상 오래되면 자료 공백으로 구분합니다.",
        )
        selecteddocs = [
            next((r for r in docs if r["source_id"] == q["source_id"]), doc(len(docs)))
            for q in chosen
        ]
        refs([21, 22, 23, 24, 25], selecteddocs)
        selected_ids = list(
            dict.fromkeys(
                identity
                for row in chosen
                for identity in (row["source_id"], row.get("previous_source_id"))
                if identity is not None
            )
        )
        report.setdefault("layout_facts", {})["watchlist_source_references"] = [
            {
                "source_id": identity,
                "reference": _comparison_reference(source_by_id[identity]),
            }
            for identity in selected_ids
        ]
        group_labels = [
            ("priority", "우선 확인", "판단 차이·위험 문구 확인"),
            ("gap", "자료 공백", "자료 공백 확인"),
            ("general", "일반 검토", "일반 검토"),
        ]
        groups = [
            {
                "id": identity,
                "label": label,
                "companies": "\n".join(
                    row["company"] + " / " + row["theme"]
                    for row in chosen
                    if row["status"] == status
                ),
            }
            for identity, label, status in group_labels
            if any(row["status"] == status for row in chosen)
        ]
        found = {(row["company"].replace(" ", ""), row["theme"]) for row in chosen}
        unavailable = [
            company_name
            for company_name, theme_name in watchlist
            if (company_name.replace(" ", ""), theme_name) not in found
        ]
        if unavailable:
            groups.append(
                {
                    "id": "unavailable",
                    "label": "자료 없음",
                    "companies": "\n".join(unavailable),
                }
            )
        report["layout_facts"]["watchlist_groups"] = groups
        F(26, "원본 수록 기업·테마 후보이며 실제 보유 종목은 미확인입니다.")
        for i, nums in enumerate(
            [(29, 30, 32), (34, 35, 36), (38, 39, 41), (43, 44, 46)]
        ):
            a, b, c = nums
            if i < len(chosen):
                q = chosen[i]
                F(a, q["company"] + " | " + q["theme"])
                F(
                    b,
                    f"{q['source_id']} · {q['days']}일 전 · 원문 판단: {q['judgment']}.",
                )
            else:
                F(a, "해당 후보 없음")
                F(b, "조건에 맞는 추가 기업·테마가 없습니다.")
            D(c, "발행 주체·최신 자료·실제 사업 연결을 담당자가 확인하도록 제안합니다.")
        F(
            47,
            "검토 순서는 손실 확률이 아닙니다. 실제 보유량·비중·취득가·시장가가 없어 손익과 VaR는 산출하지 않습니다.",
        )
    else:
        F(3, str(company) + " | 투자 가설")
        D(4, str(theme) + " 관련 사업 연결 검증")
        F(10, "자료 보완 필요")
        D(
            12,
            "원문에 언급된 "
            + str(theme)
            + " 관련 변수가 해당 기업의 실적과 연결되는지 검증하는 가설을 제안합니다.",
        )
        F(16, latest["judgment"])
        F(18, "실적 전망·목표주가·투자 비중 미산출")
        refs([21, 22, 23])
        shown = docs[-3:]
        for i, (a, b, c, e) in enumerate(
            [(29, 30, 31, 32), (33, 34, 35, 36), (37, 38, 39, 40)]
        ):
            q = shown[i] if i < len(shown) else doc(len(docs))
            F(a, dt(q))
            F(b, q["source_id"])
            F(c, q["variables"])
            F(e, q["judgment"])
        F(
            42,
            "선택 문서는 정성적인 주장과 판단 표현을 제공합니다. 작성자·발행 기관·실적 수치가 없으므로 가설의 입증이나 반증을 완료할 수 없습니다. 관련 사업의 매출·원가·수요 자료가 추가로 필요합니다.",
        )
        for n, v in {
            50: "사업부 매출·고객·수주 자료",
            52: "투자 계획·원가·현금흐름",
            54: "현재가·이익 전망·비교 기준",
            56: "발행 기관·작성자·공시 원문",
        }.items():
            D(n, v)
        D(
            58,
            "실증 자료를 확보하고 담당자 검토 후 정식 심의를 진행할 것을 제안합니다. 현재 보고서는 투자 실행이나 비중을 확정하지 않습니다.",
        )
