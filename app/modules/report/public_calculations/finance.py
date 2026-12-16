"""D03: native Polars integer transaction accounting."""

from decimal import Decimal

import polars as pl

from .fact_helpers import chart, metric, section, table
from .finance_display import (
    build_facts,
    source_annual_kpi_rows,
    source_monthly_kpi_rows,
)
from .finance_display import (
    growth as _growth,
)
from .finance_display import (
    ratio as pct,
)
from .finance_display import (
    rounded as money,
)

SOURCE = "financial_transactions"
SAVINGS = {"저축", "투자"}
CONSUMPTION = {"주거", "쇼핑", "교육", "여가", "보험", "식비", "의료", "통신", "교통"}
INCOME = {"급여", "부수입", "이자", "환급"}
GOALS = {
    "생활비관리",
    "비상금",
    "여행자금",
    "자동차구매",
    "주택마련",
    "노후준비",
    "교육비",
}
LABELS = {
    "transaction_count": ("거래 건수", "건"),
    "customer_count": ("관측 고객 수", "명"),
    "income": ("입금액", "만원(가정)"),
    "expense": ("출금액", "만원(가정)"),
    "net": ("순현금흐름", "만원(가정)"),
    "consumption": ("소비성 출금액", "만원(가정)"),
    "saving_investment": ("저축·투자 출금액", "만원(가정)"),
    "goal_customers": ("재무 목표 태그 고객 수", "명"),
}
MONEY_KEYS = {"income", "expense", "net", "consumption", "saving_investment"}


def change(current, previous, digits=1):
    return _growth(current, previous)


_INT64_MAX = (1 << 63) - 1
_REQUIRED = {
    "txn_id",
    "user_id",
    "account_id",
    "txn_time",
    "merchant",
    "category",
    "amount",
    "balance",
    "goal_tag",
}


def _integer(series: pl.Series) -> pl.Series:
    """Preserve integer money; do not truncate floats or silently overflow."""
    if series.null_count():
        raise ValueError(f"{series.name}는 누락 없는 정수 금액이어야 합니다.")
    if series.dtype.is_integer():
        try:
            return series.cast(pl.Int64, strict=True)
        except pl.exceptions.PolarsError:
            raise ValueError(f"{series.name}의 정수 범위를 확인해 주세요.") from None
    if series.dtype == pl.String:
        native = series.cast(pl.Int64, strict=False)
        if native.null_count() == 0:
            return native
    parsed = []
    for value in series:
        try:
            number = Decimal(str(value))
            if not number.is_finite() or number != number.to_integral_value():
                raise ValueError
            if not -_INT64_MAX <= number <= _INT64_MAX:
                raise ValueError
            parsed.append(int(number))
        except ValueError, ArithmeticError:
            raise ValueError(
                f"{series.name}는 허용 범위의 누락 없는 정수 금액이어야 합니다."
            ) from None
    return pl.Series(series.name, parsed, dtype=pl.Int64)


def _prepare(tables: dict[str, pl.DataFrame]) -> pl.DataFrame:
    if SOURCE not in tables:
        raise ValueError(f"{SOURCE} 파일이 필요합니다.")
    frame = tables[SOURCE]
    missing = sorted(_REQUIRED - set(frame.columns))
    if missing or frame.is_empty():
        raise ValueError(
            f"{SOURCE}에 데이터 또는 필수 열이 없습니다: {', '.join(missing)}"
        )
    ids = ["txn_id", "user_id", "account_id", "merchant", "category"]
    frame = frame.with_columns(pl.col(ids).cast(pl.String))
    if frame.select(
        pl.any_horizontal(
            [
                pl.col(key).is_null() | (pl.col(key).str.strip_chars() == "")
                for key in ids
            ]
        ).any()
    ).item():
        raise ValueError(f"{SOURCE}에 빈 식별자 또는 분류가 있습니다.")
    if frame["txn_id"].n_unique() != frame.height:
        raise ValueError(f"{SOURCE}.txn_id가 중복됩니다. 중복 행을 확인하세요.")
    frame = frame.with_columns(_integer(frame["amount"]), _integer(frame["balance"]))
    # Bound every possible subtotal and adjacent-balance addition before native i64 arithmetic.
    amount_bound = max(abs(int(frame["amount"].min())), abs(int(frame["amount"].max())))
    balance_bound = max(
        abs(int(frame["balance"].min())), abs(int(frame["balance"].max()))
    )
    if (
        amount_bound * frame.height > _INT64_MAX
        or balance_bound + amount_bound > _INT64_MAX
    ):
        raise ValueError(
            "금액 합계 또는 잔액 계산이 64비트 안전 범위를 넘습니다. 입력 금액 범위를 확인해 주세요."
        )
    frame = frame.with_columns(
        pl.col("goal_tag").cast(pl.String).fill_null("").str.strip_chars()
    )
    if not frame["category"].is_in(sorted(SAVINGS | CONSUMPTION | INCOME)).all():
        raise ValueError(
            "등록된 D03 계산 정의에 없는 category가 있습니다. 분류 매핑을 먼저 등록하세요."
        )
    if not frame["goal_tag"].is_in(sorted(GOALS | {""})).all():
        raise ValueError("등록된 D03 목표 태그에 없는 값이 있습니다.")
    if frame.select(
        (
            (
                (pl.col("amount") < 0)
                != pl.col("category").is_in(sorted(SAVINGS | CONSUMPTION))
            )
            | (pl.col("amount") == 0)
        ).any()
    ).item():
        raise ValueError("거래 금액의 부호와 카테고리가 맞지 않습니다.")
    # Supplied D03 records use local, timezone-free timestamps. Do not silently move days on offset input.
    timestamp_type = frame.schema["txn_time"]
    if isinstance(timestamp_type, pl.Datetime) and timestamp_type.time_zone is not None:
        raise ValueError("D03의 시간대 포함 거래 시각은 이 양식에서 지원하지 않습니다.")
    if isinstance(timestamp_type, pl.Datetime) or timestamp_type == pl.Date:
        frame = frame.with_columns(
            pl.col("txn_time").cast(pl.Datetime("us")).alias("_time")
        )
    else:
        text = pl.col("txn_time").cast(pl.String).str.replace("T", " ")
        frame = frame.with_columns(
            pl.coalesce(
                [
                    text.str.strptime(
                        pl.Datetime("us"), "%Y-%m-%d %H:%M:%S%.f", strict=False
                    ),
                    text.str.strptime(
                        pl.Datetime("us"), "%Y-%m-%d %H:%M:%S", strict=False
                    ),
                    text.str.strptime(pl.Date, "%Y-%m-%d", strict=False).cast(
                        pl.Datetime("us")
                    ),
                ]
            ).alias("_time")
        )
    if frame["_time"].null_count():
        raise ValueError(
            "txn_time 열의 날짜를 해석할 수 없습니다. D03 현지 시각 형식을 확인하세요."
        )
    frame = frame.with_columns(
        pl.col("_time").dt.strftime("%Y-%m-%d").alias("_day"),
        pl.col("_time").dt.strftime("%Y-%m").alias("_month"),
    ).sort(["_time", "txn_id"])
    if frame.select(pl.struct(["account_id", "_time"]).is_duplicated().any()).item():
        raise ValueError(
            "같은 계좌에 동일한 거래 시각이 있습니다. 잔액 순서 기준을 확인하세요."
        )
    previous = pl.col("balance").shift(1).over("account_id")
    return frame.with_columns(
        previous.is_not_null().alias("_eligible"),
        ((previous + pl.col("amount")) == pl.col("balance"))
        .fill_null(False)
        .alias("_match"),
    )


def _aggregate(frame: pl.DataFrame) -> dict:
    amount = pl.col("amount")
    out = amount < 0
    saving = pl.col("category").is_in(sorted(SAVINGS))
    # One native expression plan, without Python row/group callbacks or pandas conversion.
    return (
        frame.lazy()
        .select(
            pl.len().alias("transaction_count"),
            pl.col("user_id").n_unique().alias("customer_count"),
            amount.filter(amount > 0).sum().alias("income"),
            (-amount.filter(out).sum()).alias("expense"),
            (-amount.filter(out & ~saving).sum()).alias("consumption"),
            (-amount.filter(out & saving).sum()).alias("saving_investment"),
            pl.col("user_id")
            .filter(pl.col("goal_tag") != "")
            .n_unique()
            .alias("goal_customers"),
            amount.sum().alias("net"),
        )
        .collect()
        .row(0, named=True)
    )


def _by_month(frame: pl.DataFrame, month: str) -> pl.DataFrame:
    return frame.filter(pl.col("_month") == month)


def _shift_month(month: str, offset: int) -> str:
    year, number = map(int, month.split("-"))
    shifted_year, shifted_month = divmod(year * 12 + number - 1 + offset, 12)
    return f"{shifted_year:04d}-{shifted_month + 1:02d}"


def _category_totals(frame: pl.DataFrame) -> dict[str, int]:
    rows = (
        frame.group_by("category")
        .agg((-pl.col("amount").sum()).alias("total"))
        .iter_rows()
    )
    return dict(rows)


def _display(key, value):
    return money(value, 10000, 1) if key in MONEY_KEYS else value


def _quality(frame):
    eligible, matched = int(frame["_eligible"].sum()), int(frame["_match"].sum())
    missing = int((frame["goal_tag"] == "").sum())
    return section(
        "quality",
        "데이터 품질 및 운영 유의사항",
        f"잔액 연속성 일치 {matched:,}/{eligible:,}건. 잔액 불일치는 원천 거래 완전성 또는 잔액 정의를 확인할 대상입니다. 목표 태그 미기록 {missing:,}건은 오류로 단정하지 않습니다.",
        metrics=[
            metric(
                "balance_matched",
                "잔액 연속성 일치",
                matched,
                "건",
                "account_id별 일시순 이전 balance + amount = 현재 balance",
                SOURCE,
            ),
            metric(
                "balance_eligible",
                "잔액 비교 가능",
                eligible,
                "건",
                "계좌 최초 관측 거래를 제외",
                SOURCE,
            ),
            metric(
                "balance_match_rate",
                "잔액 연속성 일치율",
                pct(matched, eligible, 1),
                "%",
                "일치 건수 / 비교 가능 건수 × 100",
                SOURCE,
            ),
            metric(
                "missing_goal",
                "목표 태그 미기록",
                missing,
                "건",
                "goal_tag 결측 또는 빈 문자열 행 수",
                SOURCE,
            ),
        ],
    )


def _goals(frame):
    tagged = frame.filter(pl.col("goal_tag") != "")
    rows = (
        tagged.group_by("goal_tag")
        .agg(
            pl.len().alias("transactions"),
            pl.col("user_id").n_unique().alias("customers"),
        )
        .rename({"goal_tag": "label"})
        .to_dicts()
    )
    present = {row["label"] for row in rows}
    rows.extend(
        {"label": label, "transactions": 0, "customers": 0} for label in GOALS - present
    )
    rows.sort(key=lambda row: (-row["customers"], -row["transactions"], row["label"]))
    linked = tagged.filter(
        (pl.col("amount") < 0) & pl.col("category").is_in(sorted(SAVINGS))
    )
    return section(
        "goals",
        "재무 목표 동향",
        "목표별 고객 수는 서로 중복될 수 있습니다. 목표가 기록된 저축·투자 출금은 목표 달성액 또는 수익률이 아닙니다.",
        metrics=[
            metric(
                "tagged_transactions",
                "태그 관측 거래",
                len(tagged),
                "건",
                "goal_tag 비결측 거래 수",
                SOURCE,
            ),
            metric(
                "goal_linked_users",
                "목표 연계 저축·투자 고객",
                int(linked["user_id"].n_unique()),
                "명",
                "goal_tag 비결측 AND category∈{저축,투자} AND amount<0의 고유 user_id",
                SOURCE,
            ),
            metric(
                "goal_linked_amount",
                "목표 연계 출금액",
                money(-linked["amount"].sum(), 10000, 1),
                "만원(가정)",
                "조건 충족 음수 거래 절댓값 합계 / 10000",
                SOURCE,
            ),
        ],
        tables=[
            table(
                "goals-table",
                "목표 태그별 거래·고객",
                [
                    ("label", "목표 태그"),
                    ("transactions", "거래(건)"),
                    ("customers", "고객(명)"),
                ],
                rows,
                SOURCE,
            )
        ],
        charts=[
            chart(
                "goals-chart",
                "재무 목표별 관측 고객",
                "goals-table",
                "label",
                "customers",
                "명",
            )
        ],
    )


def build(template_id: str, tables: dict, scope: dict) -> dict:
    if template_id not in {"D03-01", "D03-02"}:
        raise ValueError("지원하지 않는 D03 양식입니다.")
    full = _prepare(tables)
    months = sorted(full["_month"].unique().to_list())
    if template_id == "D03-01" and (
        len(months) > 24 or len({m[:4] for m in months}) > 2
    ):
        raise ValueError(
            "D03-01 원본 양식은 최대 24개 관측 월 및 2개 연도를 지원합니다. 보고 범위를 줄여 주세요."
        )
    coverage_ends_by_28 = bool(
        (
            full.group_by("_month").agg(
                pl.col("_time").max().dt.day().alias("last_day")
            )["last_day"]
            <= 28
        ).all()
    )
    details = {"columns": len(_REQUIRED), "coverage_ends_by_28": coverage_ends_by_28}
    warnings = [
        "원본에 통화 열이 없어 양식과 같이 원화로 가정했습니다. 환산 환율은 적용하지 않았습니다.",
        "관측 거래만 집계합니다. 실제 자산 증감·전체 고객 거래·금융 성과로 해석하지 않습니다.",
    ]
    if coverage_ends_by_28:
        warnings.append(
            "모든 월의 관측은 28일 이전에 끝납니다. 29일 이후 거래를 0으로 보지 않습니다."
        )
    notes = [
        "금액은 원본 정수로 합산한 후 만원 단위 소수 1자리, 반올림 HALF_UP로 표시합니다.",
        "소비성 출금은 저축·투자를 제외한 음수 거래입니다. 환급과 상계하지 않습니다.",
        "전월·전년동월은 달력 기준이며 비교 자료 부재 또는 분모 0이면 null(산출 불가)입니다.",
        "고유 고객 수는 기간 내 user_id 중복 제거이며 월별 고객 수를 전체 고객 수로 합산하지 않습니다.",
    ]
    if template_id == "D03-02":
        month = str(scope.get("period") or scope.get("month") or months[0])
        if month == "all" or month not in months:
            raise ValueError("월간 보고서에서 데이터가 있는 YYYY-MM 기간을 선택하세요.")
        current = _by_month(full, month)
        previous_month, year_month = _shift_month(month, -1), _shift_month(month, -12)
        previous = _by_month(full, previous_month)
        year_ago = _by_month(full, year_month)
        values = _aggregate(current)
        p, y = (
            _aggregate(previous) if len(previous) else None,
            _aggregate(year_ago) if len(year_ago) else None,
        )
        rows = []
        for key, (label, unit) in LABELS.items():
            pv, yv = p[key] if p else None, y[key] if y else None
            rows.append(
                {
                    "label": label,
                    "current": _display(key, values[key]),
                    "previous": _display(key, pv),
                    "month_change": money(values[key] - pv, 10000, 1)
                    if key == "net" and pv is not None
                    else change(values[key], pv, 1),
                    "year_change": money(values[key] - yv, 10000, 1)
                    if key == "net" and yv is not None
                    else change(values[key], yv, 1),
                    "unit": unit,
                }
            )
        metrics = [
            metric(
                key,
                LABELS[key][0],
                _display(key, values[key]),
                LABELS[key][1],
                {
                    "transaction_count": "선택 월 txn_id 행 수",
                    "customer_count": "선택 월 고유 user_id 수",
                    "income": "sum(amount>0) / 10000",
                    "expense": "-sum(amount<0) / 10000",
                    "net": "(입금액 - 출금액) / 10000",
                }[key],
                SOURCE,
            )
            for key in (
                "transaction_count",
                "customer_count",
                "income",
                "expense",
                "net",
            )
        ]
        kpis = table(
            "monthly-kpis",
            "당월·전월·전년동월 비교",
            [
                ("label", "지표"),
                ("current", "당월"),
                ("previous", "전월"),
                ("month_change", "전월비(%)/순흐름 차액(만원)"),
                ("year_change", "전년동월비(%)/순흐름 차액(만원)"),
                ("unit", "값 단위"),
            ],
            rows,
            SOURCE,
            "순현금흐름은 증감률이 아닌 금액 차이. 나머지는 (당월/비교월−1)×100.",
        )
        outgoing = current.filter(pl.col("amount") < 0)
        prev_out = previous.filter(pl.col("amount") < 0)
        categories = []
        totals = _category_totals(outgoing)
        previous_totals = _category_totals(prev_out)
        for name in sorted(CONSUMPTION | SAVINGS):
            amount = totals.get(name, 0)
            prior = previous_totals.get(name, 0) if len(previous) else None
            categories.append(
                {
                    "label": name,
                    "amount": money(amount, 10000, 1),
                    "share": pct(amount, values["expense"], 1),
                    "change": money(amount - prior, 10000, 1)
                    if prior is not None
                    else None,
                }
            )
        categories.sort(
            key=lambda item: (
                item["label"] in SAVINGS,
                (0 if item["label"] == "저축" else 1)
                if item["label"] in SAVINGS
                else -totals.get(item["label"], 0),
                item["label"],
            )
        )
        category_table = table(
            "category-outgoing",
            "카테고리별 출금",
            [
                ("label", "분류"),
                ("amount", "금액(만원)"),
                ("share", "전체 출금 비중(%)"),
                ("change", "전월 증감(만원)"),
            ],
            categories,
            SOURCE,
            "비중의 분모는 소비성 출금이 아니라 전체 출금액입니다.",
        )
        first_month = full.group_by("user_id").agg(pl.col("_month").min())
        first = first_month.filter(pl.col("_month") == month).height
        users = set(current["user_id"].to_list())
        overlap = (
            len(users & set(previous["user_id"].to_list())) if len(previous) else None
        )
        cons = outgoing.filter(~pl.col("category").is_in(sorted(SAVINGS)))
        merchants = (
            cons.group_by("merchant")
            .agg(pl.col("amount").sum())
            .sort(["amount", "merchant"])
        )
        merchant_text = (
            f"최대 소비성 출금 거래처는 {merchants['merchant'][0]}({money(-merchants['amount'][0], 10000, 1):,.1f}만원)입니다."
            if merchants.height
            else "소비성 출금이 없습니다."
        )
        summary = f"{month} 거래 {len(current):,}건, 관측 고객 {values['customer_count']:,}명. 입금 {money(values['income'], 10000, 1):,.1f}만원, 출금 {money(values['expense'], 10000, 1):,.1f}만원, 순현금흐름 {money(values['net'], 10000, 1):+,.1f}만원입니다."
        sections = [
            section("overview", "핵심 운영 지표", summary, metrics, [kpis]),
            section(
                "categories",
                "카테고리별 출금",
                merchant_text,
                tables=[category_table],
                charts=[
                    chart(
                        "category-chart",
                        "전체 출금 구성",
                        "category-outgoing",
                        "label",
                        "amount",
                        "만원",
                    )
                ],
            ),
            _goals(current),
            section(
                "actions",
                "부서별 해석 및 다음 달 실행 제안",
                f"최초 관측 고객 {first:,}명, 전월과 중복 관측 고객 {overlap if overlap is not None else '산출 불가'}명입니다. 이는 신규 가입 또는 유지율이 아닙니다. 카테고리 변동과 태그 고객의 기능 수요를 검토하되 실행·동의 상태는 제공되지 않았습니다.",
            ),
            _quality(current),
        ]
        details.update(
            {
                "previous": {"month": previous_month, "metrics": p}
                if p is not None
                else None,
                "year_ago": {"month": year_month, "metrics": y}
                if y is not None
                else None,
                "categories": {
                    name: int(totals.get(name, 0)) for name in CONSUMPTION | SAVINGS
                },
                "previous_categories": {
                    name: int(previous_totals.get(name, 0))
                    for name in CONSUMPTION | SAVINGS
                }
                if p is not None
                else None,
                "consumption_labels": sorted(CONSUMPTION),
                "first_observed_users": first,
                "previous_overlap_users": overlap,
                "top_merchant": [merchants["merchant"][0], -int(merchants["amount"][0])]
                if merchants.height
                else None,
                "payroll": int(
                    current.filter(
                        (pl.col("amount") > 0) & (pl.col("category") == "급여")
                    )["amount"].sum()
                ),
            }
        )
        title = f"{month} 금융 거래 월간 내부 보고서"
        subtitle = f"관측 {current['_day'].min()} ~ {current['_day'].max()} · {len(current):,}건 · 금액: 만원(원화 가정)"
    else:
        current = full
        values = _aggregate(current)
        annual_rows = []
        annual_raw = []
        prev_values = None
        for (year,), group in (
            full.with_columns(pl.col("_time").dt.year().alias("_year"))
            .sort("_year")
            .group_by("_year", maintain_order=True)
        ):
            annual = _aggregate(group)
            annual_raw.append({"year": str(year), "metrics": annual})
            annual_rows.append(
                {
                    "year": str(year),
                    "transactions": annual["transaction_count"],
                    "customers": annual["customer_count"],
                    "income": money(annual["income"], 10000, 1),
                    "expense": money(annual["expense"], 10000, 1),
                    "net": money(annual["net"], 10000, 1),
                    "consumption": money(annual["consumption"], 10000, 1),
                    "savings": money(annual["saving_investment"], 10000, 1),
                    "goal_users": annual["goal_customers"],
                    "net_change": change(annual["net"], prev_values["net"], 1)
                    if prev_values
                    else None,
                }
            )
            prev_values = annual
        annual_table = table(
            "annual-kpis",
            "연간 운영 지표",
            [
                ("year", "연도"),
                ("transactions", "거래(건)"),
                ("customers", "고객(명)"),
                ("income", "입금(만원)"),
                ("expense", "출금(만원)"),
                ("net", "순흐름(만원)"),
                ("consumption", "소비성(만원)"),
                ("savings", "저축·투자(만원)"),
                ("goal_users", "목표 고객(명)"),
                ("net_change", "순흐름 전년비(%)"),
            ],
            annual_rows,
            SOURCE,
        )
        monthly_rows = []
        month_raw = []
        negative = []
        for (month,), group in full.sort("_month").group_by(
            "_month", maintain_order=True
        ):
            item = _aggregate(group)
            month_raw.append({"month": month, "metrics": item})
            monthly_rows.append(
                {
                    "month": month,
                    "transactions": item["transaction_count"],
                    "customers": item["customer_count"],
                    "income": money(item["income"], 10000, 1),
                    "expense": money(item["expense"], 10000, 1),
                    "net": money(item["net"], 10000, 1),
                    "goals": item["goal_customers"],
                }
            )
            if item["net"] < 0:
                negative.append(month)
        monthly_table = table(
            "period-months",
            "월별 핵심 지표",
            [
                ("month", "월"),
                ("transactions", "거래(건)"),
                ("customers", "고객(명)"),
                ("income", "입금(만원)"),
                ("expense", "출금(만원)"),
                ("net", "순흐름(만원)"),
                ("goals", "목표 고객(명)"),
            ],
            monthly_rows,
            SOURCE,
        )
        summary = f"{len(months)}개 관측 월, 거래 {len(full):,}건, 고유 고객 {values['customer_count']:,}명입니다. 전체 순현금흐름 {money(values['net'], 10000, 1):,.1f}만원이며 순유출 월은 {len(negative)}개입니다."
        sections = [
            section(
                "annual",
                "연간 운영 지표",
                summary,
                [
                    metric(
                        "transactions",
                        "관측 거래",
                        len(full),
                        "건",
                        "txn_id 행 수",
                        SOURCE,
                    ),
                    metric(
                        "customers",
                        "관측 고객",
                        values["customer_count"],
                        "명",
                        "전체 고유 user_id 수",
                        SOURCE,
                    ),
                    metric(
                        "net",
                        "순현금흐름",
                        money(values["net"], 10000, 1),
                        "만원(가정)",
                        "sum(amount) / 10000",
                        SOURCE,
                    ),
                ],
                [annual_table],
            ),
            section(
                "monthly",
                "월별 현금흐름 추이",
                "전체 월의 같은 정의로 집계한 결과입니다.",
                tables=[monthly_table],
                charts=[
                    chart(
                        "monthly-net",
                        "월별 순현금흐름",
                        "period-months",
                        "month",
                        "net",
                        "만원",
                        "line",
                    ),
                    chart(
                        "monthly-income",
                        "월별 입금액",
                        "period-months",
                        "month",
                        "income",
                        "만원",
                        "line",
                    ),
                ],
            ),
            section(
                "brief",
                "경영진 요약 및 업무 방향",
                f"순유출 관측 월: {', '.join(negative) if negative else '없음'}. 관측 고객과 실제 가입자, 순현금흐름과 실제 자산 증감을 구분하여 검토합니다.",
            ),
            _goals(full),
            _quality(full),
        ]
        details.update(
            {
                "annual_raw": annual_raw,
                "month_raw": month_raw,
                "negative_months": negative,
            }
        )
        title = "금융 거래 기간 종합 내부 보고서"
        subtitle = (
            f"{full['_day'].min()} ~ {full['_day'].max()} · {len(months)}개 관측 월"
        )
    # Collect facts once from the same selected source rows. No calculations from rounded display values.
    tagged = current.filter(pl.col("goal_tag") != "")
    linked = tagged.filter(
        (pl.col("amount") < 0) & pl.col("category").is_in(sorted(SAVINGS))
    )
    goal_section = next(section for section in sections if section["id"] == "goals")
    details.update(
        {
            "current": {
                "start": current["_day"].min(),
                "end": current["_day"].max(),
                "month": current["_month"].min(),
            },
            "income_count": int((current["amount"] > 0).sum()),
            "expense_count": int((current["amount"] < 0).sum()),
            "tagged_transactions": tagged.height,
            "goals": goal_section["tables"][0]["rows"],
            "linked": {
                "transactions": linked.height,
                "customers": linked["user_id"].n_unique(),
                "amount": -int(linked["amount"].sum()),
            },
            "quality": {
                "matched": int(current["_match"].sum()),
                "eligible": int(current["_eligible"].sum()),
                "missing_goal": current.height - tagged.height,
                "duplicate_id": 0,
                "missing_core": 0,
            },
        }
    )
    facts = build_facts(template_id, months, values, details)
    if template_id == "D03-01":
        facts["source_annual_kpi_rows"] = source_annual_kpi_rows(
            annual_rows, facts["annual_changes"]
        )
    else:
        facts["source_monthly_kpi_rows"] = source_monthly_kpi_rows(rows)
        facts["source_goal_summary"] = (
            f"태그 관측 {facts['tagged']}\n"
            f"목표 연계 저축·투자 {facts['linked']}\n"
            f"목표 연계 출금액 {facts['linked_amount']}"
        )
    # Keep original document title/summary editable; numeric facts remain server-owned.
    subtitle = facts["subtitle"]
    if template_id == "D03-02":
        summary = facts["brief"]
        sections[0]["body"] = summary
        sections[1]["body"] = facts["merchant_payroll"]
    return {
        "layout_facts": facts,
        "title": title,
        "subtitle": subtitle,
        "summary": summary,
        "sections": sections,
        "warnings": warnings,
        "calculation_notes": notes,
        "verification": {
            "level": "raw_computed",
            "notes": "financial_transactions 원천 거래에서 모든 수치를 다시 계산. 예시 보고서 수치는 계산 입력으로 사용하지 않음.",
            "raw_metrics": values,
            "module": "d03-finance-v1",
        },
    }
