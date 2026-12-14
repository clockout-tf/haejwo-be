"""D03 semantic presentation. Calculated facts are inputs, never example outputs.

Polars owns aggregation in finance.py. This module only defines display meaning,
exact ratios/rounding and compact prose, so it is testable without a dataframe engine.
"""

from decimal import ROUND_HALF_UP, Decimal

MONEY_KEYS = frozenset({"income", "expense", "net", "consumption", "saving_investment"})


def rounded(n, d=1, digits=1):
    if n is None or d is None or d == 0:
        return None
    return float(
        (Decimal(str(n)) / Decimal(str(d))).quantize(
            Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP
        )
    )


def ratio(n, d, digits=1):
    return rounded(n * 100, d, digits) if n is not None and d is not None else None


def delta(x, y):
    return None if y is None else x - y


def growth(x, y):
    return ratio(x - y, y) if y is not None and y != 0 else None


def number(value, digits=0, signed=False):
    if value is None:
        return "—"
    if value == 0:
        value = 0
    return format(value, ("+" if signed else "") + ",." + str(digits) + "f")


def amount(value, signed=False, divisor=10000, digits=1):
    return number(rounded(value, divisor, digits), digits, signed)


def percent(n, d, digits=1, signed=False):
    v = ratio(n, d, digits)
    return "—" if v is None else number(v, digits, signed) + "%"


def period_label(month):
    return f"{month[:4]}년 {int(month[5:])}월"


def month_title(month):
    """Format the selected month using the supplied source title convention."""
    return f"{month[:4]}년 {month[5:7]}월 금융 거래 내부 보고서"


def source_annual_kpi_rows(annual_rows, changes):
    """Transpose source annual aggregates without altering their calculations."""
    first = annual_rows[0] if annual_rows else None
    second = annual_rows[1] if len(annual_rows) > 1 else None
    comparison = (
        "직전 관측 연도 대비"
        if first and second and int(second["year"]) - int(first["year"]) != 1
        else "전년 대비"
    )
    rows = [
        {
            "label": "지표 (금액: 만원)",
            "earlier": f"{first['year']}년" if first else None,
            "later": f"{second['year']}년" if second else None,
            "change": comparison,
        }
    ]
    for key, label, digits in (
        ("transactions", "거래 건수", 0),
        ("customers", "관측 고객 수", 0),
        ("income", "입금액", 1),
        ("expense", "출금액", 1),
        ("consumption", "소비성 출금액", 1),
        ("savings", "저축·투자 출금액", 1),
        ("net", "순현금흐름", 1),
        ("goal_users", "목표 태그 고객", 0),
    ):
        change = changes[key]
        rows.append(
            {
                "label": label,
                "earlier": number(first[key], digits) if first else None,
                "later": number(second[key], digits) if second else None,
                "change": number(change, 1, signed=True) + "%"
                if change is not None
                else None,
            }
        )
    return rows


def source_monthly_kpi_rows(rows):
    """Display net-flow changes as amounts and the other changes as percentages."""
    output = []
    for row in rows:
        money_row = row["unit"] == "만원(가정)"

        def value(key):
            return (
                number(row[key], 1 if money_row else 0)
                if row[key] is not None
                else None
            )

        def comparison(key):
            if row[key] is None:
                return None
            suffix = "" if row["label"] == "순현금흐름" else "%"
            return number(row[key], 1, signed=True) + suffix

        output.append(
            {
                "label": row["label"],
                "current": value("current"),
                "previous": value("previous"),
                "month_change": comparison("month_change"),
                "year_change": comparison("year_change"),
            }
        )
    return output


def build_facts(template_id, months, raw, details):
    """Create named facts for the D03 original form contract.

    raw: original integer aggregates; details: selected-period aggregates,
    original-row coverage, exact comparison groups, data quality and source counts.
    Do not add presentation coordinates or source/example text to this interface.
    """
    q = details["quality"]
    current = details["current"]
    span = f"{current['start']} ~ {current['end']}"
    n = len(months)
    linked = details["linked"]
    goals = details["goals"]
    result = {
        "semantic_version": "d03-semantics-v1",
        "income_count": details["income_count"],
        "expense_count": details["expense_count"],
        "basis": details,
        "bundle_total_pages": None,
        "index_pages": [None] * n,
        **{f"bundle_page_{i}": None for i in (1, 2, 3)},
        "coverage_note": (
            "모든 월의 관측 거래는 1~28일 이내입니다. 29일 이후 수집 여부는 미확인입니다."
            if details["coverage_ends_by_28"]
            else "관측된 거래만 집계합니다. 관측 범위 밖의 수집 여부는 확인할 수 없습니다."
        ),
        "rounding_note": "원본 정수 금액을 합산 후 만원 단위 소수 1자리로 반올림합니다.",
        "availability_note": "실제 고객 동의·목표 금액·앱 이용·캠페인·상품 성과는 자료에 없습니다.",
        "proposal_note": "실행 제안은 검토 과제이며, 실제 이탈·사기·자산 증감·성과를 확정하지 않습니다.",
        "color_note": "표의 색은 증감 방향이지 성과 평가가 아닙니다.",
        "quality_continuity": f"잔액 연속성 일치 {q['matched']:,}/{q['eligible']:,}건 ({percent(q['matched'], q['eligible'])}) · 불일치 {q['eligible'] - q['matched']:,}건",
        "quality_missing": f"목표 태그 미기록 {q['missing_goal']:,}건 ({percent(q['missing_goal'], raw['transaction_count'])}) · 거래 ID 중복 {q['duplicate_id']}건 · 핵심 필드 결측 {q['missing_core']}건",
    }
    if template_id == "D03-01":
        years = details["annual_raw"]
        neg = details["negative_months"]
        prev = years[0]["metrics"]
        later = years[1]["metrics"] if len(years) > 1 else None
        keys = {
            "transactions": "transaction_count",
            "customers": "customer_count",
            "income": "income",
            "expense": "expense",
            "consumption": "consumption",
            "savings": "saving_investment",
            "net": "net",
            "goal_users": "goal_customers",
        }
        result.update(
            subtitle=f"{period_label(months[0])} - {period_label(months[-1])} | {n}개 월별 보고서 · 사후 재구성",
            annual_changes={
                k: growth(later[v], prev[v]) if later else None for k, v in keys.items()
            },
            index_subtitle="표의 쪽 번호는 월간 보고서와 합본 구성 시의 위치입니다. | 금액: 만원",
            index_title=f"{n}개월 핵심 지표 및 목차",
            index_note="고객·목표 고객은 월별 고유 고객 수입니다. 여러 달의 고객 수를 합산하지 않습니다. 월별 보고서 합본과 실제 링크가 제공되지 않아 쪽번호는 참조할 수 없습니다.",
            cashflow_facts=f"{n}개월 관측 순현금흐름 {amount(raw['net'], divisor=100000000, digits=2)}억원. 순유출 월 {len(neg)}개: {', '.join(neg) if neg else '없음'}.",
            customer_product_facts=f"목표 태그 고객 {raw['goal_customers']:,}명, 목표 연계 저축·투자 고객 {linked['customers']:,}명.",
            annual_quality=f"잔액 연속성 {percent(q['matched'], q['eligible'])} ({q['matched']:,}/{q['eligible']:,}건). 거래 완전성 확인 전 잔액 예측·자산 증감 판단을 보류합니다.",
            input_note=f"원본 {details['columns']}개 컬럼 · {raw['transaction_count']:,}건. 관측 기간 {span}. 통화 정보가 없어 원화로 가정합니다.",
            tag_note=f"태그 미기록 {q['missing_goal']:,}건 ({percent(q['missing_goal'], raw['transaction_count'], 2)}). 목적 미기록이 반드시 오류를 뜻하지 않습니다.",
            comparison_note="비교 기간 자료가 없거나 분모가 영이면 산출하지 않습니다. "
            + (
                "29일 이후 수집 범위 미확인."
                if details["coverage_ends_by_28"]
                else "관측 범위 밖 수집 여부 미확인."
            ),
        )
        return result
    month = current["month"]
    prev = details["previous"]
    prior = prev["metrics"] if prev else None
    result.update(
        month_title=month_title(month),
        subtitle=f"관측 기간 {span} | {months.index(month) + 1:02}/{n}회 | 금액: 만원",
        bundle_page=None,
        bundle_page_label="참조 불가",
        tagged=f"{details['tagged_transactions']:,}건 / {raw['goal_customers']:,}명",
        linked=f"{linked['transactions']:,}건 / {linked['customers']:,}명",
        linked_amount=amount(linked["amount"]) + "만원",
        merchant_payroll="소비성 최대 거래처: "
        + (
            details["top_merchant"][0]
            + " "
            + amount(details["top_merchant"][1])
            + "만원"
            if details["top_merchant"]
            else "—"
        )
        + f" | 급여 입금: {amount(details['payroll'])}만원 ({percent(details['payroll'], raw['income'])})",
    )
    net = raw["net"]
    word = "순유입" if net > 0 else "순유출" if net < 0 else "순흐름"
    prefix = f"관측 {word} {amount(abs(net))}만원."
    if prior:
        contrib = [
            ("입금 변화", raw["income"] - prior["income"]),
            ("출금 변화", prior["expense"] - raw["expense"]),
        ]
        main = max(contrib, key=lambda x: abs(x[1]))
        change = delta(net, prior["net"])
        result["brief"] = (
            f"{prefix} 순흐름 전월비 {amount(change, True)}만원, {main[0]} 기여 {amount(main[1], True)}만원. 소비성 출금 {percent(raw['consumption'] - prior['consumption'], prior['consumption'], signed=True)}."
        )
    else:
        result["brief"] = (
            f"관측 거래 {raw['transaction_count']:,}건, 고객 {raw['customer_count']:,}명. {prefix} 전월 비교 자료는 없습니다."
        )
    cats = details["categories"]
    cons = details["consumption_labels"]
    previous_cats = details["previous_categories"]
    major = max(
        cons, key=lambda k: (abs(cats[k] - previous_cats[k]) if prior else cats[k], k)
    )
    result["analytics_facts"] = (
        f"{major} 출금 {amount(cats[major] - previous_cats[major], True)}만원으로 소비 항목 중 전월 변동폭 최대. "
        if prior
        else f"{major}가 소비성 출금 중 최대. "
    ) + f"소비성 출금 비중 {percent(cats[major], raw['consumption'])}."
    top = [g for g in goals if g["customers"] > 0][:2]
    ranked = (
        ", ".join(f"{g['label']} {g['customers']:,}명" for g in top) or "목표 태그 없음"
    )
    ov = details["previous_overlap_users"]
    overlap = (
        "산출 불가"
        if ov is None
        else f"{ov:,}명 ({percent(ov, prior['customer_count'])})"
    )
    result["crm_facts"] = (
        f"{ranked}. 최초 관측 {details['first_observed_users']:,}명, 전월 중복 {overlap}."
    )
    result["product_facts"] = (
        f"저축·투자 {amount(raw['saving_investment'])}만원 ({percent(raw['saving_investment'], raw['expense'])}), 목표 연계 {linked['customers']:,}명·{amount(linked['amount'])}만원."
    )
    return result
