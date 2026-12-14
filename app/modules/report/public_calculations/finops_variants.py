"""Additional D11-02 review facts, calculated from the current billing ledger.

The summary includes every detected day, or the top three evaluated days when
none meet the rule. Every selected day receives a detail panel; no candidates
are dropped from the calculation or the generated report.
"""

from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal

import polars as pl

from app.modules.report.numeric_display import format_numeric_value


def _money_units(value):
    from .finops_precision import cost

    return cost(value)


def _money(value):
    return (
        f"{format_numeric_value(value, fixed_decimals=2, thousands_separator=True)}"
        if value is not None
        else "비교 자료 없음"
    )


def _signed(value):
    return (
        f"{format_numeric_value(value, fixed_decimals=2, thousands_separator=True, show_positive_sign=True)}"
        if value is not None
        else "비교 자료 없음"
    )


def _contributions(actual, previous, columns):
    def grouped(frame):
        return {
            tuple(row[column] for column in columns): int(row["_sum"])
            for row in frame.group_by(columns)
            .agg(pl.col("_cost_units").sum().alias("_sum"))
            .iter_rows(named=True)
        }

    now, before = grouped(actual), grouped(previous)
    rows = []
    for key in now.keys() | before.keys():
        baseline = Decimal(before.get(key, 0)) / 4
        value = Decimal(now.get(key, 0))
        rows.append(
            {
                **dict(zip(columns, key)),
                "baseline": _money_units(baseline),
                "actual": _money_units(value),
                "delta": _money_units(value - baseline),
            }
        )
    return sorted(
        rows,
        key=lambda row: (-row["delta"], tuple(str(row[column]) for column in columns)),
    )


def _sku_display(rows):
    """Show leading increases and the strongest offset; retain all rows elsewhere.

    This reproduces the signed four-SKU composition in all six supplied PDFs.
    When no negative row exists the four largest contributions are shown.
    """
    increases = [row for row in rows if row["delta"] >= 0]
    offsets = [row for row in rows if row["delta"] < 0]
    if increases and offsets:
        return increases[:3] + [
            min(offsets, key=lambda row: (row["delta"], str(row["sku"])))
        ]
    return rows[:4]


def _review(raw, target):
    day = target["date"]
    prior_days = [
        (date.fromisoformat(day) - timedelta(days=7 * week)).isoformat()
        for week in range(1, 5)
    ]
    actual = raw.filter(pl.col("_day") == day)
    previous = raw.filter(pl.col("_day").is_in(prior_days))
    services = _contributions(actual, previous, ["service"])
    skus = _contributions(actual, previous, ["sku"])
    projects = _contributions(actual, previous, ["project_id"])
    resources = _contributions(actual, previous, ["resource_id", "project_id", "sku"])
    top = resources[0] if resources else None
    top_project = projects[0] if projects else None
    selected_skus = _sku_display(skus)
    candidate = target.get("candidate") is True
    fields = {
        "p02_line006": f"{day[5:7]}월 {day[8:10]}일  |  "
        + ("탐지 후보" if candidate else "추가 관찰 · 기준 미충족"),
        "p02_line007": f"{_signed(target['excess'])}  ({format_numeric_value(target['increase'], fixed_decimals=2, show_positive_sign=True)}%)"
        if target.get("increase") is not None
        else _signed(target["excess"]),
        "p02_line008": f"기준 {_money(target['baseline'])} → 실제 {_money(target['actual'])} | 최대 증가 프로젝트 "
        + (
            f"{top_project['project_id']} ({_signed(top_project['delta'])})"
            if top_project
            else "자료 없음"
        ),
    }
    for i in range(3):
        row = resources[i] if i < len(resources) else {}
        for j, column in enumerate(
            ["resource_id", "project_id", "sku", "baseline", "actual", "delta"]
        ):
            value = row.get(column)
            fields[f"p02_line{32 + i * 6 + j:03}"] = (
                "해당 없음"
                if value is None
                else _money(value)
                if column in {"baseline", "actual"}
                else _signed(value)
                if column == "delta"
                else str(value)
            )
    owner_values = {}
    usage_baseline = usage_actual = None
    if top:
        history = raw.filter(
            (pl.col("resource_id") == top["resource_id"]) & (pl.col("_day") <= day)
        )
        for column in ["tag_team", "tag_env", "region"]:
            values = sorted(
                {
                    str(value).strip()
                    for value in history[column].drop_nulls().to_list()
                    if str(value).strip()
                }
            )
            owner_values[column] = values[0] if len(values) == 1 else "태그 확인 필요"
        same = (pl.col("resource_id") == top["resource_id"]) & (
            pl.col("sku") == top["sku"]
        )

        def usage(frame):
            return sum(
                (
                    Decimal(str(value))
                    for value in frame.filter(same)["usage_amount"]
                    .drop_nulls()
                    .to_list()
                ),
                Decimal(0),
            )

        usage_baseline, usage_actual = usage(previous) / 4, usage(actual)
    fields["p02_line050"] = (
        "최대 증가 리소스 담당 후보: "
        + " / ".join(
            owner_values.get(column, "자료 없음")
            for column in ["tag_team", "tag_env", "region"]
        )
        + " · 과거 관측 태그 기준, 소유권 확인 필요"
    )
    fields["p02_line051"] = (
        f"동일 리소스 usage_amount: {format_numeric_value(usage_baseline, fixed_decimals=2, thousands_separator=True)} → {format_numeric_value(usage_actual, fixed_decimals=2, thousands_separator=True)} | 사용량 단위 미상, 다른 SKU와 합산 금지"
        if usage_baseline is not None
        else "동일 리소스 사용량: 자료 없음"
    )
    return {
        "date": day,
        "candidate": candidate,
        "candidate_marker": int(candidate),
        "accent_color": "#c34c48" if candidate else "#c27b22",
        "has_observation": True,
        "baseline": target["baseline"],
        "actual": target["actual"],
        "excess": target["excess"],
        "increase": target.get("increase"),
        "services": services,
        "skus": skus,
        "display_skus": selected_skus,
        "projects": projects,
        "resources": resources,
        "display_resources": resources[:3],
        "owner_values": owner_values,
        "usage_baseline": float(usage_baseline) if usage_baseline is not None else None,
        "usage_actual": float(usage_actual) if usage_actual is not None else None,
        "fields": fields,
    }


def _monthly_excess_points(detection):
    rows = sorted(
        (row for row in detection if row.get("candidate") is not None),
        key=lambda row: -(row["excess"] or 0),
    )[:10]
    points = []
    for row in rows:
        increase = row.get("increase")
        increase_label = (
            "비교 불가"
            if increase is None
            else format_numeric_value(
                increase, fixed_decimals=2, show_positive_sign=True
            )
            + "%"
        )
        status = row.get("status") or "미평가"
        points.append(
            {
                "date": row["date"],
                "excess": row["excess"],
                "display_label": f"{row['date'][5:]} ({increase_label}) {status}",
            }
        )
    return points


def build_variant_facts(raw, detection, month):
    """Return additive facts and tables from validated, exact-unit input."""
    evaluated = sorted(
        (row for row in detection if row.get("baseline") is not None),
        key=lambda row: (-row["excess"], row["date"]),
    )
    candidates = [row for row in evaluated if row.get("candidate") is True]
    selected = candidates if candidates else evaluated[:1]
    reviews = [_review(raw, target) for target in selected]
    if not reviews:
        fields = {
            f"p02_line{number:03}": "평가 자료 없음"
            for number in [6, 7, 8, *range(32, 52)]
        }
        fields.update(
            {
                "p02_line006": "과거 동일요일 4주 자료 부족",
                "p02_line007": "미평가",
                "p02_line008": "평가 가능한 관찰일이 없어 서비스·SKU·리소스 기여도를 계산할 수 없습니다.",
            }
        )
        reviews = [
            {
                "date": None,
                "candidate": None,
                "candidate_marker": None,
                "accent_color": "#536b7e",
                "has_observation": False,
                "services": [],
                "skus": [],
                "display_skus": [],
                "projects": [],
                "resources": [],
                "display_resources": [],
                "fields": fields,
                "baseline": None,
                "actual": None,
                "excess": None,
                "increase": None,
                "owner_values": {},
                "usage_baseline": None,
                "usage_actual": None,
            }
        ]
    rendered_count = sum(review.get("has_observation") is True for review in reviews)
    overflow = max(0, len(selected) - rendered_count)
    tables = []
    for index, review in enumerate(reviews):
        for name, rows in [
            ("services", review["services"]),
            ("skus", review["display_skus"]),
            ("resources", review["display_resources"]),
        ]:
            tables.append({"id": f"finops-review-{index + 1}-{name}", "rows": rows})
    summary_keys = ["date", "baseline", "actual", "excess", "increase", "status"]
    candidate_rows = [{key: row.get(key) for key in summary_keys} for row in candidates]
    show_monthly_summary = len(candidates) < 2
    # The first-page source table lists detected days only. The fallback ranking
    # is appropriate only when there are no candidates; it must not add rows
    # labelled "기준 미충족" beneath one or two genuinely detected days.
    summary_rows = [
        {key: row.get(key) for key in summary_keys}
        for row in (candidates if candidates else evaluated[:3])
    ]
    form_variant = (
        "two-candidates"
        if len(candidates) >= 2
        else "one-candidate"
        if candidates
        else None
    )
    year, month_number = str(month).split("-", 1)
    month_start = date(int(year), int(month_number), 1)
    month_end_day = monthrange(int(year), int(month_number))[1]
    detail_title = f"{year}년 {int(month_number)}월 이상 비용 분석 보고서"
    detail_subtitle = (
        f"{month_start:%Y-%m-%d} ~ {year}-{int(month_number):02d}-{month_end_day:02d}"
        "   |   FinOps · DevOps  |  증가 기여도 및 리소스 조사"
    )
    report_subtitle = (
        f"{month_start:%Y-%m-%d} ~ {year}-{int(month_number):02d}-{month_end_day:02d}"
        "   |   FinOps · DevOps  |  일별 탐지 결과와 평가 범위"
    )
    return {
        "form_variant": form_variant,
        "report_subtitle": report_subtitle,
        "evaluation_days_caption": f"평가 가능 {len(evaluated)}/{len(detection)}일",
        "detail_title": detail_title,
        "detail_subtitle": detail_subtitle,
        "monthly_excess_points": _monthly_excess_points(detection),
        "reviews": reviews,
        "tables": tables,
        "candidate_rows": candidate_rows,
        "summary_rows": summary_rows,
        "rendered_summary_count": len(summary_rows),
        "summary_policy": "후보가 있으면 모든 탐지 후보를 순초과 내림차순·날짜 오름차순으로 표시. 후보가 없으면 평가 가능일 순초과 상위 3일을 표시.",
        "candidate_count": len(candidates),
        "show_monthly_summary": show_monthly_summary,
        "rendered_review_count": rendered_count,
        "overflow_count": overflow,
        "requires_additional_pages": bool(overflow),
        "gate": "NEEDS_ADDITIONAL_PAGES" if overflow else "PASS",
        "notice": "",
        "selection_policy": "탐지 후보를 순초과 내림차순·날짜 오름차순으로 모두 보존. 후보가 없으면 평가가능일 순초과 최대일을 추가 관찰 대상으로 선택.",
        "source_policy": "기여도=관찰일 원장비용−직전7/14/21/28일 평균. 비용없음은0, 확인되지 않은 태그는 소유자 확정값으로 사용하지 않음.",
    }
