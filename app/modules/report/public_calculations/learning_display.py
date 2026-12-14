"""Registered display facts for education and exhibition forms.

Only supplied source tables enter these calculations. Example reports are test evidence,
never inputs. Proposals are named as proposals and not observed outcomes.
"""

from collections import Counter
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import combinations
from math import asin, ceil, isfinite, sqrt
from random import Random
from statistics import median

import polars as pl

from app.modules.report.numeric_display import format_numeric_value, format_percentage

from .content import _section, _table
from .fact_helpers import unique_count


def _tables(report):
    return {t["id"]: t for s in report["sections"] for t in s["tables"]}


def _append(report, ident, title, rows, source):
    keys = list(rows[0]) if rows else []
    table = _table(ident, title, [(key, key) for key in keys], rows, source)
    report["sections"].append(_section(ident, title, tables=[table]))
    return table


def _pct(n, d, digits=1):
    return round(n / d * 100, digits) if d else None


def _precise_number(value, digits, *, signed=False):
    number = Decimal(str(value)).quantize(
        Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP
    )
    if number == 0:
        number = abs(number)
    return ("+" if signed and number > 0 else "") + format(number, f",.{digits}f")


def _f(n, digits=1):
    return (
        "—"
        if n is None
        else format_numeric_value(n, display_decimals=digits, thousands_separator=True)
    )


def format_booth_label(short_id: str, source_name: str) -> str:
    """표시 ID와 같은 마지막 이름 토큰만 중복하지 않고 원시 이름은 보존한다."""
    name = source_name.strip()
    if name == short_id:
        return short_id
    return f"{short_id} {name.removesuffix(' ' + short_id)}"


def format_correlation(value: float | None) -> str:
    """상관계수는 원시 정밀도를 보존하고 표시만 네 자리로 맞춘다."""
    if value is None or not isfinite(value):
        return "산출 불가"
    return format_numeric_value(value, fixed_decimals=4)


def format_plan_basis(
    content_id, first_month, first_starts, last_month, last_starts, suspected, cohort
):
    """Describe observed starts and the independently tracked 30-day cohort."""
    starts = f"{first_month} {first_starts:,}건 → {last_month} {last_starts:,}건"
    rate = _precise_number(Decimal(suspected) * 100 / cohort, 1) if cohort else "미관측"
    rate_text = f"{rate}%" if cohort else rate
    return f"{content_id} · {starts} · 30일 중단 의심 {rate_text} ({suspected:,}/{cohort:,})"


def risk_groups(df, until):
    keys = ["user_id", "course_id"]
    ordered = (
        df.filter(pl.col("_time") < until).drop_nulls(keys).sort(["_time", "event_id"])
    )
    grouped = ordered.group_by(keys).agg(
        pl.col("_time").max().alias("last"),
        pl.col("progress_rate").max().alias("maximum"),
        (pl.col("event_name") == "course_complete").any().alias("complete"),
        pl.col("progress_rate").drop_nulls().last().alias("latest"),
    )
    idle = (
        pl.lit(until - timedelta(seconds=1)) - pl.col("last")
    ).dt.total_seconds() / 86400
    return grouped.with_columns(
        pl.when(pl.col("complete"))
        .then(pl.lit("수료 확인"))
        .when(pl.col("maximum") >= 100)
        .then(pl.lit("기록 확인"))
        .when((pl.col("latest") >= 90) & (idle >= 7))
        .then(pl.lit("수료 직전 정체"))
        .when(pl.col("latest").is_between(25, 90, closed="left") & (idle >= 14))
        .then(pl.lit("중간 정체"))
        .when((pl.col("latest") < 25) & (idle >= 14))
        .then(pl.lit("초기 정체"))
        .otherwise(pl.lit("관찰"))
        .alias("state")
    )


def smartwork_facts(report, tid, df, month, sessions, start, end, noisy_month=None):
    facts = report.setdefault("layout_facts", {})
    metrics = {m["id"]: m["value"] for s in report["sections"] for m in s["metrics"]}
    facts["period_label"] = start.strftime("%Y년 %m월") + " | 월간 운영 보고"
    facts["coverage"] = (
        f"{start:%Y-%m-%d} ~ {end - timedelta(days=1):%Y-%m-%d} · 관측 이벤트 기준"
    )
    facts["org_course_note"] = (
        f"조직 {unique_count(month['org_id']):,} · 과정 {unique_count(month['course_id']):,}"
    )
    if tid == "D05-01":
        mins = (sessions["end"] - sessions["start"]).dt.total_seconds().median() / 60
        facts["session_note"] = (
            f"세션 경과시간 중앙값 {format_numeric_value(mins)}분 · 수료 발생률은 공식 이수율이 아님"
        )
        facts["diagnosis"] = (
            f"학습 세션 {metrics['sessions']:,}건 중 수료 발생 {metrics['completed']:,}건({format_numeric_value(metrics['rate'])}%)을 관측했습니다."
        )
        facts["operation"] = (
            "운영 제안: 수료 미발생 과정의 수강 기한과 기록을 점검합니다."
        )
    elif tid in ("D05-02", "D05-03"):
        label = "과정" if tid == "D05-02" else "조직"
        facts["diagnosis"] = (
            f"관측 {label} {facts['active_groups']:,}개 중 수료 미발생 {facts['no_completion_groups']:,}개입니다."
        )
        facts["operation"] = (
            f"운영 제안: 10세션 이상 수료 미발생 {facts['priority_groups']:,}개 {label}의 수료 조건과 기록을 먼저 확인합니다."
        )
    elif tid == "D05-04":
        support_ratio = (
            Decimal(str(metrics["support"])) * 100 / metrics["pairs"]
            if metrics["pairs"]
            else None
        )
        facts["support_share_caption"] = (
            f"{format_numeric_value(support_ratio, fixed_decimals=1)}% · 규칙 기반"
            if support_ratio is not None
            else None
        )
        groups = risk_groups(df, end)
        support = groups.filter(
            pl.col("state").is_in(
                ["기록 확인", "수료 직전 정체", "중간 정체", "초기 정체"]
            )
        )
        facts["support_share"] = (
            f"전체의 {format_percentage(len(support), len(groups))}%"
        )
        facts["near_complete"] = int((groups["state"] == "수료 직전 정체").sum())
        rows = []
        cursor = start
        while cursor < end:
            stop = min(cursor + timedelta(days=7 - cursor.weekday()), end)
            state = risk_groups(df, stop)
            rows.append(
                {
                    "label": (stop - timedelta(days=1)).strftime("%m/%d"),
                    "count": int(
                        state["state"]
                        .is_in(
                            ["기록 확인", "수료 직전 정체", "중간 정체", "초기 정체"]
                        )
                        .sum()
                    ),
                }
            )
            cursor = stop
        _append(
            report,
            "risk-weekly",
            "주말·월말 누적 지원 후보",
            rows,
            "smartwork_edu_events_clean",
        )
        facts["risk_note"] = (
            "각 주말과 월말까지의 이벤트만 사용해 같은 정체 규칙을 다시 적용했습니다."
        )
        facts["diagnosis"] = (
            f"지원 검토 {len(support):,}개 조합, 고유 학습자 {unique_count(support['user_id']):,}명입니다."
        )
        facts["operation"] = (
            "운영 제안: 기록 확인을 우선하고, 최신 수료·활동·수신 동의를 확인한 뒤 지원합니다."
        )
        prior = risk_groups(df, start)
        if prior.height:
            prior_support = prior.filter(
                pl.col("state").is_in(
                    ["기록 확인", "수료 직전 정체", "중간 정체", "초기 정체"]
                )
            ).select("user_id", "course_id")
            followup = month.join(
                prior_support, on=["user_id", "course_id"], how="inner"
            )
            active = followup.select("user_id", "course_id").unique().height
            completed = (
                followup.filter(pl.col("event_name") == "course_complete")
                .select("user_id", "course_id")
                .unique()
                .height
            )
            facts["followup"] = {
                "prior_candidates": prior_support.height,
                "reactivated": active,
                "completed": completed,
            }
            facts["diagnosis"] = (
                f"전월 후보 {prior_support.height:,}개 중 이번 달 재활동 {active:,}개·수료 {completed:,}개. 월말 후보 {len(support):,}개."
            )

    else:
        annotate_missing_days(_tables(report)["daily"]["rows"])
        daily = (
            month.group_by(pl.col("_time").dt.date().alias("date")).len().sort("date")
        )
        days = (end - start).days
        facts["observed_days_caption"] = f"{metrics['days']:,}/{days:,} 일"
        dates = set(daily["date"])
        values = daily["len"].to_list()
        gaps = [
            (start + timedelta(days=i)).strftime("%m/%d")
            for i in range(days)
            if (start + timedelta(days=i)).date() not in dates
        ]
        tail = 0
        for i in range(days - 1, -1, -1):
            if (start + timedelta(days=i)).date() in dates:
                break
            tail += 1
        previous_end = start
        previous_start = (start - timedelta(days=1)).replace(day=1)
        previous = df.filter(
            (pl.col("_time") >= previous_start) & (pl.col("_time") < previous_end)
        )
        prior_daily = (
            previous.group_by(pl.col("_time").dt.date()).len()["len"].to_list()
        )
        change = (
            (median(values) / median(prior_daily) - 1) * 100
            if prior_daily and median(prior_daily)
            else None
        )
        noisy_unique = unique_count(noisy_month["event_id"])
        facts["quality_rows"] = [
            {
                "value": ", ".join(gaps) if gaps else "없음",
                "interpretation": "원천·적재 일정 확인"
                if gaps
                else "선택 월 전일 관측",
            },
            {
                "value": f"{format_numeric_value(median(values), thousands_separator=True)}건",
                "interpretation": f"전월 대비 {format_numeric_value(change, show_positive_sign=True)}%"
                if change is not None
                else "비교 전월 자료 없음",
            },
            {
                "value": f"{min(values):,}~{max(values):,}건",
                "interpretation": "관측일만 비교; 0건 날짜 제외",
            },
            {
                "value": f"{noisy_unique:,}건",
                "interpretation": f"중복 ID 행 {len(noisy_month) - noisy_unique:,}건",
            },
            {
                "value": f"{tail}일",
                "interpretation": "월말 적재·일정 확인" if tail else "월말 공백 없음",
            },
        ]
        facts["diagnosis"] = (
            f"Clean {len(month):,}건, 무로그 {len(gaps)}일입니다. 감소만으로 장애를 확정할 수 없습니다."
        )
        facts["operation"] = (
            "운영 제안: 일별 적재 기록과 원천 일정을 대조하고 Clean·Noisy를 합산하지 않습니다."
        )
    return report


def annotate_missing_days(rows: list[dict]) -> None:
    """Mark Clean-log gaps without changing observed counts or calendar order."""
    run = []
    for row in rows:
        count = row["count"]
        row["observation_state"] = (
            None if count is None else "partial" if count == 0 else "complete"
        )
        row["observation_note"] = None
        if count == 0:
            run.append(row)
        elif run:
            run[0]["observation_note"] = f"무로그 {len(run)}일"
            run = []
    if run:
        run[0]["observation_note"] = f"무로그 {len(run)}일"


def _concurrency(pairs):
    if pairs.is_empty():
        return {"maximum": 0, "time": "—"}
    points = pl.concat(
        [
            pairs.select(pl.col("_entered").alias("time"), pl.lit(1).alias("delta")),
            pairs.select(pl.col("_time").alias("time"), pl.lit(-1).alias("delta")),
        ]
    ).sort(["time", "delta"])
    points = points.with_columns(pl.col("delta").cum_sum().alias("count"))
    row = points.sort(["count", "time"], descending=[True, False]).row(0, named=True)
    return {"maximum": row["count"], "time": row["time"].strftime("%Y-%m-%d %H:%M:%S")}


def exhibition_facts(
    report, tid, logs, meta, pairs, enters, frame, selected_zone, tables
):
    facts = report.setdefault("layout_facts", {})
    tablemap = _tables(report)
    display = frame.sort("zone_id")
    zone_ids = display["zone_id"].to_list()
    entrance_ids = meta.filter(pl.col("zone_type") == "ENTRANCE")["zone_id"].to_list()
    entrance = enters.filter(pl.col("zone_id").is_in(entrance_ids))
    population = unique_count(entrance["device_id"])
    booth = frame.filter(pl.col("type") == "BOOTH")
    special = frame.filter(pl.col("type") == "SPECIAL")
    all_days = sorted(entrance["_time"].dt.date().unique())
    daily = []
    daily_zone = []
    for day in all_days:
        day_ent = enters.filter(pl.col("_time").dt.date() == day)
        denom = unique_count(
            day_ent.filter(pl.col("zone_id").is_in(entrance_ids))["device_id"]
        )
        daily.append({"label": day.strftime("%m/%d"), "count": denom})
        for row in display.to_dicts():
            n = unique_count(
                day_ent.filter(pl.col("zone_id") == row["zone_id"])["device_id"]
            )
            daily_zone.append(
                {
                    "date": day.strftime("%m/%d"),
                    "zone_id": row["zone_id"],
                    "label": row["label"],
                    "type": row["type"],
                    "count": n,
                    "reach": n / denom * 100 if denom else None,
                }
            )
    _append(
        report, "entrance-daily", "일별 입장 기기", daily, "exhibition_position_logs"
    )
    _append(
        report, "zone-daily", "일별 부스 도달률", daily_zone, "exhibition_position_logs"
    )
    facts.update(
        population=population,
        booth_count=len(booth),
        special_count=len(special),
        group_note=f"일반 {len(booth)}개 · 특별관 {len(special)}개",
        source_count=f"{len(tables)}개 입력 파일",
        observed_period=f"{logs['_time'].min():%Y-%m-%d %H:%M:%S} ~ {logs['_time'].max():%Y-%m-%d %H:%M:%S}",
    )

    def position(r, g):
        median_dwell = g["dwell"].median()
        if r["dwell"] is None or median_dwell is None:
            return None
        high_reach = r["reach"] >= g["reach"].median()
        high_dwell = r["dwell"] >= median_dwell
        return (
            ("유입·체류형" if high_dwell else "유입형")
            if high_reach
            else ("몰입형" if high_dwell else "개선 검토형")
        )

    stats = []
    for r in display.to_dicts():
        p = pairs.filter(pl.col("zone_id") == r["zone_id"])
        secs = p["seconds"]
        g = booth if r["type"] == "BOOTH" else special
        median_seconds = secs.median()
        lower_quartile_seconds = secs.quantile(0.25, interpolation="linear")
        upper_quartile_seconds = secs.quantile(0.75, interpolation="linear")
        stats.append(
            {
                **r,
                "short": r["zone_id"][-2:],
                "median": median_seconds / 60 if median_seconds is not None else None,
                "q25": (
                    lower_quartile_seconds / 60
                    if lower_quartile_seconds is not None
                    else None
                ),
                "q75": (
                    upper_quartile_seconds / 60
                    if upper_quartile_seconds is not None
                    else None
                ),
                "position": position(r, g),
                **_concurrency(p),
            }
        )
    stats_by = {r["zone_id"]: r for r in stats}
    _append(
        report,
        "zone-stats",
        "구역별 체류·포지션",
        stats,
        "exhibition_position_logs + exhibition_zone_meta",
    )
    if tid == "D06-02":
        r = stats_by[selected_zone]
        same = booth if r["type"] == "BOOTH" else special
        b = tablemap["benchmark"]["rows"]
        peak = max(tablemap["hourly"]["rows"], key=lambda a: a["count"])
        facts.update(
            zone_title=f"{r['label']} {r['short']}"
            if not r["label"].endswith(r["short"])
            else r["label"],
            type_label="일반 부스" if r["type"] == "BOOTH" else "특별관",
            rank_reach=f"동일 유형 {1 + int((same['reach'] > r['reach']).sum())}/{len(same)}위",
            rank_dwell=f"동일 유형 {1 + int((same['dwell'] > r['dwell']).sum())}/{len(same)}위",
            reach_difference=f"중앙값 대비 {format_numeric_value(b[0]['difference'], show_positive_sign=True)}%p",
            five_difference=f"중앙값 대비 {format_numeric_value(b[2]['difference'], show_positive_sign=True)}%p",
            repeat_median=f"중앙값 {format_numeric_value(b[3]['median'])}%",
            position_title="상대 포지션: " + r["position"],
            position_note=f"도달률 {format_numeric_value(r['reach'])}% · 평균 체류 {format_numeric_value(r['dwell'])}분. 동일 유형 내 상대 분류입니다.",
            peak_note=f"진입 최다: {peak['label']} {peak['count']:,}회 ({format_numeric_value(peak['count'] / r['count'] * 100)}%) / 최대 동시 체류 {r['maximum']}개",
            peak_time=f"동시 체류 최대 시각: {r['time']} (수용 정원 대비 혼잡률 아님)",
            dwell_note=f"중앙값 {format_numeric_value(r['median'])}분 · 중간 50% {format_numeric_value(r['q25'])}~{format_numeric_value(r['q75'])}분 · 정상 체류 {r['valid']:,}회",
            denominator_note=f"도달률=부스 고유 기기/입장 기기 {population:,}개. 체류=유효 LEAVE-ENTER. 5분+=300초 이상 방문 비율.",
        )
        precision_rows = []
        denominators = {item["label"]: item["count"] for item in daily}
        for dailyrow in tablemap["daily"]["rows"]:
            peers = [
                x["reach"]
                for x in daily_zone
                if x["type"] == r["type"] and x["date"] == dailyrow["label"]
            ]
            dailyrow["median"] = round(median(peers), 1)
            selected = next(
                x
                for x in daily_zone
                if x["zone_id"] == selected_zone and x["date"] == dailyrow["label"]
            )
            precision_rows.append(
                {
                    "label": dailyrow["label"],
                    "count": selected["reach"],
                    "median": median(peers),
                    "devices": selected["count"],
                    "entrants": denominators[dailyrow["label"]],
                    "peer_count": len(peers),
                }
            )
        # Preserve the displayed/serialized rounded table. Geometry needs the
        # raw ratio: 40.01657% must not become 40.0 before choosing a 5% axis bin.
        facts["exhibition_daily"] = {
            "zone_id": selected_zone,
            "zone_type": r["type"],
            "unit": "percent",
            "rows": precision_rows,
        }
        tablemap["daily"]["columns"].append(
            {"key": "median", "label": "동일 유형 일별 중앙값 %"}
        )
        proposals = {
            "유입·체류형": (
                "상담 연결과 대기 흐름 점검",
                "상담 안내와 대기 동선을 나누어 운영하는 가설을 검증합니다.",
                "유효 상담 전환율·대기시간·만족도",
            ),
            "유입형": (
                "진입 후 체험 전환 점검",
                "첫 설명과 시연 진입 안내를 나누어 비교하는 가설을 검증합니다.",
                "체험 시작률·5분 체류율·상담 전환율",
            ),
            "몰입형": (
                "진입 안내와 시연 홍보 점검",
                "입장 안내와 시연 예고를 교차 노출하는 가설을 검증합니다.",
                "일별 도달률·유효 상담 건수",
            ),
            "개선 검토형": (
                "안내와 콘텐츠 분리 점검",
                "접근 안내와 짧은 시연을 각각 변경하여 반응을 비교합니다.",
                "도달률·시연 참석률·체류 분포",
            ),
        }
        facts["action_title"], facts["action_hypothesis"], facts["action_metric"] = (
            proposals[r["position"]]
        )
        return report
    # Executive and data-quality facts, all computed from the uploaded tables.
    high = booth.sort("reach", descending=True).row(0, named=True)
    eligible_booths = [
        row
        for row in stats
        if row["type"] == "BOOTH"
        and row["dwell"] is not None
        and isfinite(row["dwell"])
    ]
    distribution = sorted(eligible_booths, key=lambda row: -row["dwell"])
    deep = distribution[0] if distribution else None
    metadata = display.join(
        meta.select("zone_id", "popularity_weight", "dwell_mean_sec"),
        on="zone_id",
        validate="1:1",
    )
    corr_pop = metadata.select(pl.corr("popularity_weight", "reach")).item()
    corr_dwell = metadata.select(pl.corr("dwell_mean_sec", "dwell")).item()
    pop_rows = [
        {
            "label": r["zone_id"][-2:],
            "x": r["popularity_weight"],
            "y": r["reach"],
            "group": r["type"],
        }
        for r in metadata.to_dicts()
    ]
    dwell_rows = [
        {
            "label": r["zone_id"][-2:],
            "x": r["dwell_mean_sec"],
            "y": r["dwell"] * 60 if r["dwell"] is not None else None,
            "group": r["type"],
        }
        for r in metadata.to_dicts()
    ]
    _append(
        report,
        "popularity-scatter",
        "인기도 설정값과 도달률",
        pop_rows,
        "exhibition_zone_meta + exhibition_position_logs",
    )
    _append(
        report,
        "dwell-scatter",
        "체류 설정값과 관측 평균",
        dwell_rows,
        "exhibition_zone_meta + exhibition_position_logs",
    )
    selected_ent = enters.filter(pl.col("zone_id").is_in(zone_ids))
    mid = selected_ent.filter(pl.col("_time").dt.hour().is_between(12, 13))
    entrance_mid = entrance.filter(pl.col("_time").dt.hour().is_between(12, 13))
    peak = max(tablemap["hourly"]["rows"], key=lambda x: x["count"], default=None)
    exits = enters.filter(
        pl.col("zone_id").is_in(
            meta.filter(pl.col("zone_type") == "EXIT")["zone_id"].to_list()
        )
    )
    journey = (
        entrance.group_by("device_id")
        .agg(pl.col("_time").min().alias("start"))
        .join(
            exits.group_by("device_id").agg(pl.col("_time").max().alias("end")),
            on="device_id",
            how="inner",
        )
    )
    # EXIT ENTER is the arrival at the gate. LEAVE records the end of the gate visit.
    exit_pairs = pairs.filter(
        pl.col("zone_id").is_in(
            meta.filter(pl.col("zone_type") == "EXIT")["zone_id"].to_list()
        )
    )
    journey = (
        entrance.group_by("device_id")
        .agg(pl.col("_time").min().alias("start"))
        .join(
            exit_pairs.group_by("device_id").agg(pl.col("_time").max().alias("end")),
            on="device_id",
            how="inner",
        )
    )
    journey = journey.filter(pl.col("end") >= pl.col("start"))
    journey_seconds = (
        (journey["end"] - journey["start"]).dt.total_seconds().mean()
        if not journey.is_empty()
        else None
    )
    journey_minutes = journey_seconds / 60 if journey_seconds is not None else None
    special_dwell_median = special["dwell"].median()
    special_dwell_display = (
        format_numeric_value(special_dwell_median)
        if special_dwell_median is not None
        else "미관측"
    )
    booth_reach_median = booth["reach"].median()
    booth_dwell_median = booth["dwell"].median()
    booth_position_note = (
        f"동일 유형 도달률 중앙값 {format_numeric_value(booth_reach_median)}%, 평균 체류 중앙값 {format_numeric_value(booth_dwell_median)}분 기준입니다."
        if booth_reach_median is not None and booth_dwell_median is not None
        else f"동일 유형 도달률 중앙값 {format_numeric_value(booth_reach_median)}%, 평균 체류 중앙값 미관측입니다. 유효 체류 자료가 부족해 위치 분류 기준을 완성할 수 없습니다."
    )
    metadata_dwell_difference = (
        (metadata["dwell"] * 60 - metadata["dwell_mean_sec"]).drop_nulls()
        if metadata["dwell"].is_not_null().any()
        else None
    )
    metadata_note = (
        f"관측 평균은 설정값 대비 {format_numeric_value(metadata_dwell_difference.min())}~{format_numeric_value(metadata_dwell_difference.max())}초 차이입니다. 생성 방식이나 실제 성과를 확정하지 않습니다."
        if metadata_dwell_difference is not None and len(metadata_dwell_difference)
        else "유효 체류가 미관측되어 설정 평균과의 차이를 계산하지 않았습니다."
    )
    dwell_discovery = (
        f"평균 체류 최고 {deep['label']}({format_numeric_value(deep['dwell'])}분)"
        if deep is not None
        else "유효 체류 미관측"
    )
    peak_discovery = (
        f"{peak['label']} 전시 진입 {peak['count']:,}회로 최다. 입장 {format_percentage(len(entrance_mid), population)}%와 전시 진입 {format_percentage(len(mid), len(selected_ent))}%가 12~14시에 집중됩니다."
        if peak is not None
        else "전시 구역 ENTER 관측이 없어 시간대 최다 진입을 산출하지 않았습니다."
    )
    peak_interpretation = (
        f"운영 제안: {peak['label']} 피크 전후의 안내·상담 인력을 비교 배치하고 실제 대기시간으로 평가합니다."
        if peak is not None
        else "운영 제안: 전시 구역 ENTER 자료를 확보한 뒤 시간대별 배치를 검토합니다."
    )
    booth_mid_rate = (
        f"{format_percentage(len(mid), len(selected_ent))}%"
        if len(selected_ent)
        else "미관측"
    )
    booth_mid_note = (
        f"{len(mid):,} / {len(selected_ent):,}회"
        if len(selected_ent)
        else "미관측 (0 / 0회)"
    )
    facts.update(
        discovery1=f"일반 부스 도달률 최고 {high['label']}({format_numeric_value(high['reach'])}%), {dwell_discovery}입니다.",
        discovery2=peak_discovery,
        discovery3=f"인기도 설정과 도달률 r={format_correlation(corr_pop)}, 체류 설정과 평균 r={format_correlation(corr_dwell)}. 실제 고객 선호나 매출 효과로 해석할 수 없습니다.",
        entry_mid_rate=f"{format_percentage(len(entrance_mid), population)}%",
        entry_mid_note=f"{len(entrance_mid):,} / {population:,}개",
        booth_mid_rate=booth_mid_rate,
        booth_mid_note=booth_mid_note,
        journey_average=(
            f"{format_numeric_value(journey_minutes)}분"
            if journey_minutes is not None
            else None
        ),
        journey_note=f"정상 퇴장 {len(journey):,}개",
        observed_note="관측 기간 "
        + facts["observed_period"]
        + " · 입장과 구역 진입을 구분합니다.",
        daily_note=f"일평균 {format_numeric_value(sum(x['count'] for x in daily) / len(daily), display_decimals=0, thousands_separator=True)}개 · 최다 {max(daily, key=lambda x: x['count'])['label']} {max(x['count'] for x in daily):,}개 · 최소 {min(x['count'] for x in daily):,}개",
        hourly_note=f"일반·특별관 ENTER 합계 / {len(all_days)}일 누적",
        peak_interpretation=peak_interpretation,
        booth_position_title=f"유입 × 체류: 일반 부스 {len(booth)}개",
        booth_position_note=booth_position_note,
        positioning_correlation=f"도달률과 평균 체류 Pearson r={format_correlation(booth.select(pl.corr('reach', 'dwell')).item())} (n={len(booth)}). 상대 분류이며 우수·부진을 확정하지 않습니다.",
        special_note=f"특별관 도달률 중앙값 {format_numeric_value(special['reach'].median())}%, 평균 체류 중앙값 {special_dwell_display}분. 일반 부스와 분리합니다.",
        popularity_caption=f"전시 구역 {len(display)}개 / Pearson r={format_correlation(corr_pop)}",
        dwell_caption=f"전시 구역 {len(display)}개 / Pearson r={format_correlation(corr_dwell)}",
        metadata_note=metadata_note,
        appendix_note=f"일반 부스 {len(booth)}개, 특별관 {len(special)}개. zone_id 기준이며 여러 구역에 같은 기기가 포함됩니다.",
        definitions=f"고유 기기=ENTER의 device_id 중복 제거. 방문=ENTER 수. 도달률=고유 기기/{population:,}. 평균 체류=유효 LEAVE-ENTER 평균. 5분+=300초 이상/유효 체류.",
        assumptions="기기는 사람과 다릅니다. 관측 행동은 관심·대기·상담을 구분하지 못합니다. 운영 효과는 현장 자료로 검증합니다.",
    )
    profile = []
    for role in [
        "exhibition_position_logs",
        "exhibition_zone_meta",
        "exhibition_collector_meta",
    ]:
        raw = tables.get(role)
        profile.append(
            f"{raw.height:,}행 × {raw.width}열" if raw is not None else "미제공"
        )
    facts["data_shapes"] = profile
    event_counts = Counter(logs["event_type"].to_list())
    facts["events_note"] = " / ".join(
        f"{k} {event_counts[k]:,}" for k in ("ENTER", "STAY", "LEAVE")
    )
    coords = logs.join(
        meta.select("zone_id", "x_min", "x_max", "y_min", "y_max"),
        on="zone_id",
        validate="m:1",
    )
    outside = coords.filter(
        ~pl.col("x_coord").is_between(pl.col("x_min"), pl.col("x_max"))
        | ~pl.col("y_coord").is_between(pl.col("y_min"), pl.col("y_max"))
    ).height
    nulls = sum(logs.select(pl.exclude("_time").null_count()).row(0))
    duplicate = logs.height - logs["log_id"].n_unique()
    coll = tables.get("exhibition_collector_meta")
    badkeys = 0
    if coll is not None:
        allowed = set(zip(coll["collector_id"], coll["zone_id"]))
        badkeys = sum(
            (r["collector_id"], r["zone_id"]) not in allowed
            for r in logs.select("collector_id", "zone_id").to_dicts()
        )
    facts["quality_note"] = (
        f"결측 {nulls} / 중복 ID {duplicate} / 키 오류 {badkeys} / 구역 밖 좌표 {outside}"
    )
    facts["join_note"] = (
        f"연결 키 zone_id / collector_id · 구역 {len(meta)}개 · 수집기 {len(coll) if coll is not None else 0}개"
    )
    facts["unpaired_note"] = (
        f"ENTER {len(enters):,}회 중 유효 LEAVE 쌍 없는 {len(enters) - len(pairs):,}회 제외"
    )
    facts["pair_note"] = (
        f"{len(enters):,}개 방문 중 유효 {len(pairs):,}개 ({format_numeric_value(len(pairs) / len(enters) * 100)}%)"
    )
    ordered = logs.sort(["device_id", "log_id"]).with_columns(
        (pl.col("event_type") == "ENTER")
        .cast(pl.Int64)
        .cum_sum()
        .over("device_id")
        .alias("visit")
    )
    visit = ordered.group_by(["device_id", "visit"]).agg(
        pl.col("_time").filter(pl.col("event_type") == "LEAVE").first().alias("left"),
        pl.col("zone_id").first().alias("zone_id"),
    )
    post = ordered.join(
        visit.select("device_id", "visit", "left"), on=["device_id", "visit"]
    ).filter((pl.col("event_type") == "STAY") & (pl.col("_time") > pl.col("left")))
    facts["ordering_note"] = (
        f"LEAVE 이후 STAY {len(post):,}건 / {post.select('device_id', 'visit').unique().height:,}개 방문"
    )
    # Reconstruct anomalous ENTER times in log-id order and compare only valid paired intervals.
    anomaly = (
        post.select("device_id", "visit")
        .unique()
        .join(
            ordered.filter(pl.col("event_type") == "ENTER").select(
                "device_id", "visit", "zone_id", pl.col("_time").alias("_entered")
            ),
            on=["device_id", "visit"],
        )
    )
    clean_pairs = pairs.join(
        anomaly.select("device_id", "zone_id", "_entered"),
        on=["device_id", "zone_id", "_entered"],
        how="anti",
    )
    before = (
        pairs.filter(pl.col("zone_id").is_in(zone_ids))
        .group_by("zone_id")
        .agg(pl.col("seconds").mean().alias("before"))
    )
    after = (
        clean_pairs.filter(pl.col("zone_id").is_in(zone_ids))
        .group_by("zone_id")
        .agg(pl.col("seconds").mean().alias("after"))
    )
    delta = (
        before.join(after, on="zone_id")
        .select(((pl.col("after") - pl.col("before")).abs() / 60).max())
        .item()
    )
    facts["sensitivity_note"] = (
        f"순서 이상 방문 제외 시 구역 평균 체류 변화 최대 {format_numeric_value(delta)}분"
        if delta is not None
        else "유효 체류가 미관측되어 순서 이상 방문 제외 영향을 계산하지 않았습니다."
    )
    positions = []
    action_by = {
        "유입·체류형": "상담 연결·대기 여부 확인",
        "유입형": "진입 후 체험 전환 점검",
        "몰입형": "접근 안내·시연 홍보 검증",
        "개선 검토형": "안내와 콘텐츠 분리 검증",
    }
    for pos in action_by:
        ids = [
            r["short"] for r in stats if r["type"] == "BOOTH" and r["position"] == pos
        ]
        positions.append(
            {"label": pos, "zones": ", ".join(ids) or "없음", "action": action_by[pos]}
        )
    facts["positions"] = positions
    _append(
        report,
        "booth-scatter",
        "일반 부스 유입과 체류",
        [
            {"label": r["short"], "x": r["reach"], "y": r["dwell"]}
            for r in stats
            if r["type"] == "BOOTH"
        ],
        "exhibition_position_logs",
    )
    _append(
        report,
        "booth-distribution",
        "일반 부스 체류 사분위",
        [
            {**row, "display_label": format_booth_label(row["short"], row["label"])}
            for row in distribution
        ],
        "exhibition_position_logs",
    )
    facts["distribution_note"] = (
        f"선=25~75백분위수 · 점=중앙값 · 일반 부스 유효 체류 {sum(r['valid'] for r in distribution):,}건"
    )
    best = distribution[0] if distribution else None
    least = distribution[-1] if distribution else None
    inflow = next(
        (
            r
            for r in sorted(distribution, key=lambda r: -r["reach"])
            if r["position"] == "유입형"
        ),
        None,
    )
    selected_by_zone = {}
    candidate_reasons = []
    if best is not None and least is not None:
        candidate_reasons.extend(
            [
                (best, "평균 체류 최상위"),
                (least, "평균 체류 최하위"),
            ]
        )
    if inflow is not None:
        candidate_reasons.append((inflow, "도달 대비 짧은 체류"))
    for row, reason in candidate_reasons:
        candidate = selected_by_zone.setdefault(
            row["zone_id"], {"row": row, "reasons": []}
        )
        candidate["reasons"].append(reason)
    facts["dwell_comparison"] = [
        {
            **candidate["row"],
            "mean_median": f"{_precise_number(candidate['row']['dwell'], 2)} / {_precise_number(candidate['row']['median'], 2)}분",
            "comment": " · ".join(candidate["reasons"]),
        }
        for candidate in selected_by_zone.values()
    ]
    # Representatives: most reach, strongest inflow-only, longest and shortest dwell.
    reps = []
    if distribution:
        for row in [stats_by[high["zone_id"]], inflow, best, least]:
            if row is not None and row["zone_id"] not in reps:
                reps.append(row["zone_id"])
    facts["representatives"] = [
        {
            "zone_id": z,
            "label": stats_by[z]["short"] + " " + stats_by[z]["label"],
            "display_label": format_booth_label(
                stats_by[z]["short"], stats_by[z]["label"]
            ),
            "values": [round(x["reach"], 1) for x in daily_zone if x["zone_id"] == z],
            # Labels keep their original precision. Colour uses the unrounded
            # computed reach, so equal-looking labels can still have distinct fills.
            "raw_values": [x["reach"] for x in daily_zone if x["zone_id"] == z],
        }
        for z in reps
    ]
    facts["days"] = [x["label"] for x in daily]
    facts["representative_title"] = f"일별 도달률: 대표 일반 부스 {len(reps)}개"
    facts["stability_note"] = (
        "각 날짜의 입장 기기를 분모로 보정했습니다. 행사 일정이나 콘텐츠 효과를 단정하지 않습니다."
    )
    visitors = {
        r["zone_id"]: set(enters.filter(pl.col("zone_id") == r["zone_id"])["device_id"])
        for r in stats
    }
    lifts = []
    for a, b in combinations(zone_ids, 2):
        joint = len(visitors[a] & visitors[b])
        value = (
            joint * population / (len(visitors[a]) * len(visitors[b]))
            if visitors[a] and visitors[b]
            else 0
        )
        lifts.append(
            {
                "label": f"{stats_by[a]['short']} {stats_by[a]['label']} × {stats_by[b]['short']} {stats_by[b]['label']}",
                "display_label": (
                    format_booth_label(stats_by[a]["short"], stats_by[a]["label"])
                    + " × "
                    + format_booth_label(stats_by[b]["short"], stats_by[b]["label"])
                ),
                "joint": joint,
                "lift": round(value, 3),
                "value": value,
            }
        )
    lifts.sort(key=lambda r: (-r["value"], r["label"]))
    facts["lifts"] = lifts[:5]
    facts["lift_note"] = (
        f"{len(display)}개 구역 {len(lifts)}개 쌍 · Lift {format_numeric_value(min(x['value'] for x in lifts))}~{format_numeric_value(max(x['value'] for x in lifts))}. 다중 비교·방문 횟수의 영향은 미통제입니다."
    )
    immersive = next(
        (r for r in stats if r["type"] == "BOOTH" and r["position"] == "몰입형"),
        None,
    )
    capacity = max(stats, key=lambda r: r["maximum"])
    action_evidence = [
        f"근거: {peak['label']} 진입 {peak['count']:,}회로 최대"
        if peak is not None
        else "근거: 전시 구역 ENTER가 없어 시간대별 진입을 관측하지 못했습니다."
    ]
    action_evidence.append(
        f"근거: {inflow['short']} 도달률 {format_numeric_value(inflow['reach'])}%, 체류 {format_numeric_value(inflow['dwell'])}분"
        if inflow is not None
        else "근거: 유입형 판정에 필요한 적격 BOOTH가 없습니다."
    )
    action_evidence.append(
        f"근거: {immersive['short']} 도달률 {format_numeric_value(immersive['reach'])}%, 체류 {format_numeric_value(immersive['dwell'])}분"
        if immersive is not None
        else "근거: 몰입형 판정에 필요한 적격 BOOTH가 없습니다."
    )
    action_evidence.append(
        f"근거: {best['short']} 평균 {format_numeric_value(best['dwell'])}분 · {capacity['short']} 동시 최대 {capacity['maximum']}개"
        if best is not None
        else "근거: 유효 체류가 미관측되어 평균 및 동시 체류를 산출하지 않았습니다."
    )
    facts["action_evidence"] = action_evidence
    return report


def _wilson(k, n, z=1.959963984540054):
    if not n:
        return (None, None)
    p = k / n
    den = 1 + z * z / n
    center = (p + z * z / (2 * n)) / den
    half = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (100 * (center - half), 100 * (center + half))


def _resample_shares(demand, months, tracks, repetitions=400):
    """Paired learner bootstrap; all of a learner's starts stay in one cluster."""
    if len(months) < 2:
        return {track: (None, None) for track in tracks}
    grouped = {}
    positions = {
        (m, t): i
        for i, (m, t) in enumerate(
            (m, t) for m in (months[0], months[-1]) for t in tracks
        )
    }
    for r in demand.select("user_id", "_month", "track_name").to_dicts():
        if (r["_month"], r["track_name"]) not in positions:
            continue
        vector = grouped.setdefault(r["user_id"], [0] * (2 * len(tracks)))
        vector[positions[(r["_month"], r["track_name"])]] += 1
    vectors = list(grouped.values())
    rng = Random(20251209)
    replicates = [[] for t in tracks]
    n = len(vectors)
    k = len(tracks)
    for _ in range(repetitions):
        weights = Counter(rng.choices(range(n), k=n))
        sums = [0] * (2 * k)
        for idx, weight in weights.items():
            for j, v in enumerate(vectors[idx]):
                sums[j] += weight * v
        a = sum(sums[:k])
        b = sum(sums[k:])
        if not a or not b:
            continue
        for j in range(k):
            replicates[j].append(100 * (sums[k + j] / b - sums[j] / a))

    def quantile(a, p):
        a = sorted(a)
        x = (len(a) - 1) * p
        lo = int(x)
        return a[lo] + (a[min(lo + 1, len(a) - 1)] - a[lo]) * (x - lo)

    return {
        t: (quantile(v, 0.025), quantile(v, 0.975)) if v else (None, None)
        for t, v in zip(tracks, replicates)
    }


def _select_programming_rows(combo: list[dict], *, version2: bool) -> list[dict]:
    top = combo[:3]
    bottom = sorted(combo, key=lambda row: row["change"])[:2]
    selection = top + [row for row in bottom if row not in top]
    if version2:
        selection.sort(key=lambda row: -row["change"])
    return selection


def learning_facts(
    report,
    tid,
    logs,
    vd,
    demand,
    valid,
    follow,
    contents,
    end,
    excluded,
    users,
    version2=False,
):
    facts = report.setdefault("layout_facts", {})
    ts = _tables(report)
    months = sorted(demand["_month"].unique())
    source = "learning_logs_clean + learning_users + learning_contents"
    facts["period"] = (
        f"분석 기간 {logs['_time'].min():%Y.%m.%d}–{end:%Y.%m.%d} | 내부 기획 검토용"
    )
    if version2:
        facts["period"] += " | 사용자·콘텐츠 속성은 제공 스냅샷 기준"
    facts["reference_date"] = (
        f"목적 | 미완료 학습자의 재참여 지원 · 기준일 {end:%Y.%m.%d}"
    )
    facts["analysis_note"] = (
        f"로그 {len(logs):,}건, 사용자 {len(users):,}명, 콘텐츠 {len(contents):,}개. 시간 부적합 {excluded:,}개 제외; 검증 {len(valid):,}개, 30일 관측 {len(follow):,}개."
    )
    if version2:
        facts["analysis_note"] += (
            " 사용자·콘텐츠 속성은 제공된 스냅샷 기준이며 과거 변경 이력은 확인되지 않았습니다."
        )
    if tid == "D09-01":
        first, last = months[0], months[-1]
        if version2:
            if len(months) >= 2:
                first_year, first_month = (int(part) for part in first.split("-"))
                last_year, last_month = (int(part) for part in last.split("-"))
                if first_year == last_year:
                    first_label, last_label = f"{first_month}월", f"{last_month}월"
                    header = f"{first_month}→{last_month}월 시작"
                else:
                    first_label, last_label = (
                        f"{first_year}년 {first_month}월",
                        f"{last_year}년 {last_month}월",
                    )
                    header = f"{first_year}.{first_month:02d}→{last_year}.{last_month:02d} 시작"
                facts["demand_axis_label"] = (
                    f"{last_label} - {first_label} 수강 시작 비중 (%p)"
                )
                facts["starts_header"] = header
            else:
                facts["demand_axis_label"] = None
                facts["starts_header"] = None
        n0 = demand.filter(pl.col("_month") == first).height
        n1 = demand.filter(pl.col("_month") == last).height
        tracks = sorted(demand["track_name"].unique())
        ci = _resample_shares(demand, months, tracks)
        demand_rows = ts["demand"]["rows"]
        for row in demand_rows:
            row.update(
                low=ci[row["label"]][0], high=ci[row["label"]][1], point=row["change"]
            )
        ts["demand"]["columns"] += [
            {"key": k, "label": k} for k in ["low", "high", "point"]
        ]
        comparable = [r for r in demand_rows if r["change"] is not None]
        best = max(comparable, key=lambda r: r["change"], default=None)
        worst = min(comparable, key=lambda r: r["change"], default=None)
        suspected = int(follow["suspected"].sum())
        overall = (
            suspected * 100 / len(follow)
            if version2 and len(follow)
            else _pct(suspected, len(follow), 3)
        )

        def change_text(value):
            return (
                _precise_number(value, 2, signed=True)
                if version2
                else format_numeric_value(value, show_positive_sign=True)
            )

        def share_text(value):
            return (
                _precise_number(value, 2) if version2 else format_numeric_value(value)
            )

        facts.update(
            start_change=f"{_precise_number((n1 / n0 - 1) * 100, 1, signed=True) if version2 else format_numeric_value((n1 / n0 - 1) * 100, show_positive_sign=True)}%"
            if comparable
            else None,
            start_basis=f"{n0:,} → {n1:,}건" if comparable else None,
            share_label=best["label"] + " 수강 비중 변화" if best else None,
            share_change=f"{change_text(best['change'])}%p" if best else None,
            share_basis=(
                f"{share_text(best['m0'] / n0 * 100)}% → {share_text(best[f'm{len(months) - 1}'] / n1 * 100)}%"
                if best
                else None
            ),
            suspected=f"{_f(overall)}%" if overall is not None else None,
            suspected_basis=f"{suspected:,} / {len(follow):,}건",
            demand_caption="학습자 단위 재표집 400회·고정 난수·95% 백분위 구간. 다중비교 보정 전.",
            demand_interpretation=(
                f"비중 변화 최대 {best['label']} {change_text(best['change'])}%p, 최소 {worst['label']} {change_text(worst['change'])}%p."
                if best
                else None
            ),
            definition=f"가입 후 시작 {len(demand):,}건. 30일 내 미완료·진도<100·마지막 14일 미활동을 중단 의심으로 분류. 실제 이탈을 확정하지 않습니다.",
        )
        outcome = follow.join(
            contents,
            on="content_id",
            validate="m:1",
            maintain_order="left" if version2 else None,
        )
        combo = []
        translations = {
            "video": "영상",
            "quiz": "퀴즈",
            "lab": "실습",
            "reading": "읽기",
            "project": "프로젝트",
        }
        difficulty = {"basic": "기초", "intermediate": "중급", "advanced": "고급"}
        for (track, kind), g in outcome.group_by(
            "track_name", "content_type", maintain_order=version2
        ):
            if not comparable:
                continue
            d = demand.filter(
                (pl.col("track_name") == track) & (pl.col("content_type") == kind)
            )
            a = d.filter(pl.col("_month") == first).height
            b = d.filter(pl.col("_month") == last).height
            change = (b / n1 - a / n0) * 100
            rate = int(g["suspected"].sum()) / len(g) * 100
            proposal = (
                ("시범 확대 검토" if rate <= overall else "개편 후 검증")
                if change > 0
                else "유사 신규 보류 검토"
            )
            combo.append(
                {
                    "label": track + " " + translations.get(kind, kind),
                    "track": track,
                    "kind": kind,
                    "first": a,
                    "last": b,
                    "change": change,
                    "cohort": len(g),
                    "suspected": int(g["suspected"].sum()),
                    "rate": rate,
                    "direction": proposal,
                    "size": b,
                    "x": change,
                    "y": rate,
                }
            )
        combo.sort(
            key=(lambda r: -r["change"])
            if version2
            else (lambda r: (-r["change"], r["label"]))
        )
        _append(report, "demand-outcome", "분야·유형별 수요와 중단 의심", combo, source)
        pos = combo[:3]
        selection = _select_programming_rows(combo, version2=version2)
        facts["programming"] = [
            {
                **r,
                "starts": f"{r['first']} → {r['last']}",
                "change_text": f"{change_text(r['change'])}%p",
                "rate_text": f"{_precise_number(r['rate'], 1) if version2 else format_numeric_value(r['rate'])}% ({r['suspected']}/{r['cohort']})",
            }
            for r in selection
        ]
        overall_label = (
            (f"{_precise_number(overall, 1)}%" if overall is not None else "미관측")
            if version2
            else f"{_f(overall)}%"
        )
        if version2:
            comparison_month = f"비교월 {last}" if len(months) >= 2 else "비교월 미관측"
            cohort_months = (
                follow["start"].dt.strftime("%Y-%m").unique().sort().to_list()
            )
            cohort_month_label = (
                f"30일 관측가능 코호트 시작월 {', '.join(cohort_months)}"
                if cohort_months
                else "30일 관측가능 코호트 미관측"
            )
            rate_basis = (
                f"{_precise_number(overall, 1)}% ({suspected:,}/{len(follow):,}건)"
                if len(follow)
                else "미관측 (0/0건)"
            )
            facts["scatter_caption"] = (
                f"분야·유형 {len(combo)}개 · {comparison_month} · "
                f"{cohort_month_label} · 전체 중단 의심률 {rate_basis} · "
                "점 크기=비교 월 시작 수"
            )
        else:
            facts["scatter_caption"] = (
                f"분야·유형 {len(combo)}개 · 점 크기=비교 월 시작 수 · 전체 중단 의심률 {overall_label}"
            )
        suspect = follow.filter(pl.col("suspected"))
        bins = []
        for lo, hi, label in [
            (0, 20, "0~20% 미만" if version2 else "20% 미만"),
            (20, 50, "20~50% 미만" if version2 else "20~50%"),
            (50, 80, "50~80% 미만" if version2 else "50~80%"),
            (80, 101, "80% 이상"),
        ]:
            count = suspect.filter(
                pl.col("maximum").is_between(lo, hi, closed="left")
            ).height
            bins.append(
                {"label": label, "count": count, "share": _pct(count, len(suspect), 3)}
            )
        _append(report, "suspected-progress", "중단 의심 최대 진도 분포", bins, source)
        peak = max(bins, key=lambda r: r["count"])
        count_unit = "건" if version2 else "개"
        facts["progress_note"] = (
            f"중단 의심 {len(suspect):,}{count_unit} 중 {peak['label']} {peak['count']:,}{count_unit}({format_numeric_value(peak['share'])}%)로 최다입니다."
            if len(suspect)
            else "중단 의심이 관측되지 않았습니다."
        )
        candidates = []
        for (cid,), g in outcome.group_by("content_id"):
            if len(g) < 30:
                continue
            r = g.row(0, named=True)
            k = int(g["suspected"].sum())
            rate = k / len(g) * 100
            candidates.append(
                {
                    "id": cid,
                    "label": cid.removeprefix("CONTENT_") + " / " + r["track_name"],
                    "type": translations.get(r["content_type"], r["content_type"])
                    + "·"
                    + difficulty.get(r["difficulty"], r["difficulty"]),
                    "rate": rate,
                    "cohort": len(g),
                    "rate_text": f"{format_numeric_value(rate)}% ({k}/{len(g)})",
                    "comment": "완료 기준·학습 경로 확인",
                }
            )
        candidates.sort(key=lambda r: (-r["rate"], -r["cohort"], r["id"]))
        facts["candidates"] = candidates[:6]
        plans = []
        for r in pos:
            selected = (
                outcome.filter(
                    (pl.col("track_name") == r["track"])
                    & (pl.col("content_type") == r["kind"])
                )
                .group_by("content_id")
                .agg(pl.len().alias("n"), pl.col("suspected").sum().alias("k"))
                .sort(["n", "content_id"], descending=[True, False])
                .row(0, named=True)
            )
            selected_demand = demand.filter(
                pl.col("content_id") == selected["content_id"]
            )
            first_starts = selected_demand.filter(pl.col("_month") == first).height
            last_starts = selected_demand.filter(pl.col("_month") == last).height
            plans.append(
                {
                    **(
                        {
                            "content_id": selected["content_id"],
                            "track": r["track"],
                            "content_type": translations.get(r["kind"], r["kind"]),
                        }
                        if version2
                        else {}
                    ),
                    "title": r["track"]
                    + " "
                    + translations.get(r["kind"], r["kind"])
                    + " 개선안(가제)",
                    "basis": format_plan_basis(
                        selected["content_id"],
                        first,
                        first_starts,
                        last,
                        last_starts,
                        selected["k"],
                        selected["n"],
                    )
                    if version2
                    else f"{selected['content_id']} · {selected['k']}/{selected['n']} 중단 의심",
                    "composition": "짧은 모듈·단계 확인·해설 연결",
                }
            )
        facts["plans"] = plans
        facts["proposal"] = (
            "편성 제안: 비중 상승 조합은 소규모 검증, 중단 의심이 높은 조합은 개편을 우선 검토합니다."
        )
        facts["execution"] = (
            "계획: 강의·노출 확인 → 시제품·개편 → 비교 출시. 시작·완료율과 비용을 확인한 뒤 확대를 결정합니다."
        )
        facts["planning_note"] = (
            "가제·편성 방향은 검토 제안입니다. 실제 제작 결정이나 개선 효과가 아닙니다."
        )
        report["warnings"] = [w for w in report["warnings"] if "부트스트랩" not in w]
        report["calculation_notes"].append(
            "분야별 비중 변화 구간은 학습자 묶음 재표집 400회, seed=20251209, 2.5·97.5 백분위수. 원본 예시의 미공개 난수 결과와 동일하다고 주장하지 않음."
        )
        return report
    keys = ["user_id", "content_id"]

    def select_at(cutoff):
        past = vd.filter(pl.col("_time") <= cutoff)
        state = (
            past.sort(["_time", "log_id"])
            .group_by(keys)
            .agg(
                pl.col("_time").max().alias("last"),
                pl.col("progress_status").max().alias("maximum"),
                (pl.col("event_name") == "course_complete").any().alias("complete"),
                pl.col("progress_status").last().alias("progress"),
            )
        )
        incomplete = state.filter(~pl.col("complete"))
        idle = (pl.lit(cutoff) - pl.col("last")).dt.total_seconds() / 86400
        marked = incomplete.with_columns(
            pl.when((pl.col("progress") >= 70) & (idle >= 7))
            .then(1)
            .when(pl.col("progress").is_between(20, 70, closed="left") & (idle >= 14))
            .then(2)
            .when((pl.col("progress") < 20) & (idle >= 14))
            .then(3)
            .otherwise(0)
            .alias("priority")
        )
        eligible = marked.filter(pl.col("priority") > 0)
        recent = set(
            past.filter(pl.col("_time") >= cutoff - timedelta(days=7))["user_id"]
        )
        selected = (
            eligible.filter(~pl.col("user_id").is_in(sorted(recent)))
            .sort(
                ["priority", "progress", "content_id"], descending=[False, True, False]
            )
            .unique("user_id", keep="first", maintain_order=True)
        )
        return marked, eligible, selected, recent

    marked, eligible, selected, recent = select_at(end)
    before = unique_count(eligible["user_id"])
    after = len(selected)
    recent_excluded = before - after
    p1_before = unique_count(eligible.filter(pl.col("priority") == 1)["user_id"])
    p1 = int((selected["priority"] == 1).sum())
    facts["retention_reference_caption"] = (
        "목적 | 미완료 학습자의 재참여 유도 및 학습 완료율 개선"
        f" · 기준일 {end:%Y.%m.%d}"
    )
    display_rules = {
        "P1 완료 임박": "최신 진도 ≥70%, 7일 이상 미활동",
        "P2 중간 정체": "진도 20~70% 미만, 14일 이상 미활동",
        "P3 초기 정체": "진도 20% 미만, 14일 이상 미활동",
    }
    for row in ts["campaign"]["rows"]:
        row["target_label"] = f"{row['label']} {row['count']:,}명"
        row["rule_display"] = display_rules[row["label"]]
        row["value_label"] = (
            f"{row['count']:,}명 ({_precise_number(Decimal(row['count']) * 100 / after, 1)}%)"
            if after
            else None
        )
    activity = ts["activity"]["rows"]
    pair = next(
        (
            (a, b)
            for a, b in reversed(list(zip(activity, activity[1:])))
            if b["retained"] is not None
        ),
        None,
    )
    retention_rows = []
    retention_note = None
    comparison_month = None
    if pair:
        a, b = pair
        comparison_month = int(b["label"].split("-")[1])
        retained = b["retained"]
        lost = a["count"] - retained
        retention_rows = [
            {
                "label": a["label"] + " 활동자",
                "population": a["count"],
                "retained": retained,
                "lost": lost,
            }
        ]
        retention_note = f"{a['label']} 활동자 {a['count']:,}명 중 {b['label']} 활동 {retained:,}명, 미관측 {lost:,}명({format_numeric_value(lost / a['count'] * 100)}%). 실제 해지율이 아닙니다."
    facts["retention_population_caption"] = (
        f"{retention_rows[0]['retained']:,} / {retention_rows[0]['population']:,}명"
        if retention_rows
        else None
    )
    _append(report, "retention-stack", "기준 월 활동 유지", retention_rows, source)
    segments = [
        {
            "id": field,
            "label": label,
            "count": cohort[field],
            "display_label": (
                f"{comparison_month}월에도 활동"
                if field == "retained"
                else f"{comparison_month}월 활동 기록 없음"
            ),
        }
        for cohort in retention_rows
        for field, label in (("retained", "다음 달 활동"), ("lost", "다음 달 미관측"))
    ]
    _append(report, "retention-segments", "기준월 활동자 구성", segments, source)
    facts.update(
        retention_note=retention_note,
        eligibility=f"정체 후보 {before:,}명 중 최근 7일 활동자 {recent_excluded:,}명 제외. 우선순위와 진도 순으로 1인 1강의를 선정합니다.",
        campaign_note=f"총 {after:,}명. 완료 임박 {p1_before:,}명 중 최근 활동자 {p1_before - p1:,}명 제외 → {p1:,}명.",
        other_note=f"분류 기준에 해당하지 않는 기타 미완료 {int((marked['priority'] == 0).sum()):,}개 조합은 캠페인 대상에서 제외하고 관찰한다. 동일 우선순위의 복수 강의는 진도가 높은 강의를 우선한다.",
        proposal=f"핵심 제안: 완료 임박 {p1:,}명을 우선 검토해 개인별 선정 강의의 이어하기를 지원합니다.",
    )
    # Retrospective audit, with no intervention labels. Snapshot only uses data <= cutoff.
    backtest = []
    base = end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for day in (1, 8, 15):
        cutoff = base.replace(day=day, hour=23, minute=59, second=59)
        if cutoff + timedelta(days=7) > end:
            continue
        _, _, cohort, _ = select_at(cutoff)
        cohort = cohort.filter(pl.col("priority") == 1)
        future = (
            vd.filter(
                (pl.col("_time") > cutoff)
                & (pl.col("_time") <= cutoff + timedelta(days=7))
            )
            .select(keys)
            .unique()
        )
        resumed = cohort.join(future, on=keys, how="inner").height
        low, high = _wilson(resumed, len(cohort))
        backtest.append(
            {
                "label": cutoff.strftime("%m/%d"),
                "display_label": f"{cutoff.month}월 {cutoff.day}일 기준",
                "count": len(cohort),
                "resumed": resumed,
                "point": resumed / len(cohort) * 100 if len(cohort) else None,
                "value_label": (
                    f"{_precise_number(Decimal(resumed) * 100 / len(cohort), 1)}% "
                    f"({resumed:,}/{len(cohort):,})"
                    if len(cohort)
                    else None
                ),
                "low": low,
                "high": high,
            }
        )
    _append(report, "campaign-backtest", "이후 7일 선정 강의 재개", backtest, source)
    rates = [r["point"] for r in backtest if r["point"] is not None]
    facts["backtest_note"] = (
        f"사후 기준일별 7일 재개율 {format_numeric_value(min(rates))}~{format_numeric_value(max(rates))}% · 95% Wilson 참고 구간. 무개입 대조군 성과가 아닙니다."
        if rates
        else "관측 가능한 7일 추적 기준일이 없습니다."
    )
    # Two-sided arcsine effect-size approximation (Cohen h), alpha=.05, power=.80, equal allocation.
    p0 = 0.04
    p1_target = 0.09
    effect = 2 * asin(sqrt(p1_target)) - 2 * asin(sqrt(p0))
    per_group = ceil(2 * (1.959963984540054 + 0.8416212335729143) ** 2 / effect**2)
    facts["experiment_plan"] = [
        "기획안: 학습자 단위 무작위 1:1 배정, 기존 운영과 이어하기 안내를 비교합니다.",
        "기획 목표: 선정 강의 7일 재개율 +5%p. 실제 관측 효과가 아닙니다.",
        "기획 목표: 30일 완료율 +3%p; 수신 거부·불만도 함께 점검합니다.",
        f"기준 4%→9%, 검정력 80%, 양측 α=.05 가정: 총 {per_group * 2:,}명. 현재 P1 {p1:,}명.",
        "개선·완료율과 수신 거부를 확인합니다. 표본 부족 시 추가 모집합니다.",
    ]
    facts["schedule"] = (
        "계획: 후보·동의·배정 확인 → 파일럿 및 7일 추적 → 30일 완료율 평가."
    )
    report["warnings"] = [w for w in report["warnings"] if "7일 재개율" not in w]
    report["calculation_notes"].append(
        "실험 표본수는 양측 α=.05, 검정력 .80, 동일 배정, Cohen h=2asin√p1−2asin√p0에 따른 정규 근사이며 실제 실험 결과가 아님."
    )
    report["calculation_notes"].append(
        "사후 재개율: 각 기준일 23:59:59까지의 유효 로그로 동일 후보 규칙 적용 후 선정 강의의 향후 7일 이벤트를 확인. 효과 추정이 아님."
    )
    return report


def seed_drafts(report, tid):
    facts = report.get("layout_facts", {})
    targets = {
        "D05-01": {"p01_line063": "operation"},
        "D05-02": {"p01_line064": "operation"},
        "D05-03": {"p01_line064": "operation"},
        "D05-04": {"p01_line042": "operation"},
        "D05-05": {"p01_line039": "operation"},
        "D06-02": {"p02_line043": "action_hypothesis", "p02_line044": "action_metric"},
        "D09-01": {"content_proposal": "proposal", "execution": "execution"},
    }
    report["draft_values"] = {
        ident: facts[key] for ident, key in targets.get(tid, {}).items()
    }
    return report
