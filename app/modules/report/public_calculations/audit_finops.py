"""D10 access-risk scoring and D11 cost accounting use separate domain rules."""

import calendar as cal
from datetime import datetime, timedelta
from decimal import Decimal

import polars as pl

from app.modules.report.numeric_display import format_numeric_value

from .fact_helpers import (
    chart,
    date_column,
    finite,
    group_frames,
    grouped_sum,
    is_missing,
    metric,
    numeric,
    pct,
    require_table,
    require_unique,
    section,
    select_period,
    table,
    unique_count,
)


def _join(frame, right, key, name):
    require_unique(right, key, name)
    missing = ~frame[key].is_in(right[key].implode()).fill_null(False)
    if missing.any():
        raise ValueError(
            f"{name}.{key}에 연결되지 않는 원본 행 {int(missing.sum())}건이 있습니다."
        )
    return frame.join(
        right,
        on=key,
        how="left",
        validate="m:1",
        suffix="_master",
        maintain_order="left",
    )


def _audit_frame(tables, *, require_profile: bool):
    log_columns = [
        "request_id",
        "timestamp",
        "user_id",
        "resource_id",
        "action",
        "result",
        "role_after",
        "ip_address",
    ]
    user_columns = ["user_id", "base_role", "department"]
    if require_profile:
        log_columns.extend(["fail_reason", "auth_method", "role_before", "user_agent"])
        user_columns.extend(["segment", "home_ip", "default_auth_method", "user_agent"])
    logs = require_table(tables, "audit_access_logs", log_columns)
    labels = require_table(tables, "audit_log_labels", ["request_id", "scenario_type"])
    users = require_table(tables, "audit_users", user_columns)
    resources = require_table(
        tables,
        "audit_resources",
        ["resource_id", "resource_type", "owner_team", "criticality"],
    )
    require_unique(logs, "request_id", "audit_access_logs")
    profile = [
        {
            "file": name,
            "rows": len(frame),
            "columns": len(frame.columns),
            "duplicate_keys": int((~frame[key].is_first_distinct()).sum()),
        }
        for name, frame, key in [
            ("audit_access_logs", logs, "request_id"),
            ("audit_log_labels", labels, "request_id"),
            ("audit_users", users, "user_id"),
            ("audit_resources", resources, "resource_id"),
        ]
    ]
    frame = _join(
        _join(
            _join(logs, labels, "request_id", "audit_log_labels"),
            users,
            "user_id",
            "audit_users",
        ),
        resources,
        "resource_id",
        "audit_resources",
    )
    if (
        not frame["scenario_type"]
        .is_in(
            [
                "normal",
                "burst_failed_login",
                "after_hours_access",
                "privilege_escalation",
            ]
        )
        .fill_null(False)
        .all()
    ):
        raise ValueError("audit_log_labels의 scenario_type 분류를 확인하세요.")
    if not frame["result"].is_in(["Success", "Fail"]).fill_null(False).all():
        raise ValueError("audit_access_logs.result는 Success 또는 Fail이어야 합니다.")
    frame = date_column(frame, "timestamp", timezone="Asia/Seoul").sort(
        ["_time", "request_id"], maintain_order=True
    )
    frame = frame.with_columns(
        (pl.col("scenario_type") != "normal").alias("_abnormal"),
        (pl.col("result") == "Success").alias("_success"),
    )
    frame = frame.with_columns(
        (
            pl.col("_abnormal") & pl.col("_success") & (pl.col("criticality") == "high")
        ).alias("_important"),
        (
            (pl.col("scenario_type") == "privilege_escalation") & pl.col("_success")
        ).alias("_priv_success"),
    )
    burst = frame.filter(pl.col("scenario_type") == "burst_failed_login")
    intervals = (
        pl.col("_time")
        .diff()
        .over(["_day", "user_id", "ip_address"])
        .dt.total_seconds()
    )
    starts = burst.with_columns(
        (intervals.is_null() | (intervals > 300)).alias("_event_start")
    ).select("request_id", "_event_start")
    frame = frame.join(
        starts, on="request_id", how="left", validate="1:1", maintain_order="left"
    ).with_columns(pl.col("_event_start").fill_null(False))
    off = pl.col("scenario_type") == "after_hours_access"
    privilege = pl.col("scenario_type") == "privilege_escalation"
    score = (
        pl.when(off)
        .then(pl.when(pl.col("_success")).then(5).otherwise(3))
        .when(privilege)
        .then(pl.when(pl.col("_success")).then(10).otherwise(5))
        .otherwise(0)
    )
    frame = frame.with_columns(
        (
            score
            + pl.col("_event_start").cast(pl.Int64) * 2
            + pl.col("_important").cast(pl.Int64) * 5
        ).alias("_risk")
    )
    return (frame, profile, users, resources)


def _risk_name(score):
    return (
        "낮음"
        if score < 25
        else "주의"
        if score < 50
        else "높음"
        if score < 75
        else "심각"
    )


def _daily(frame):
    rows = []
    for day, group in group_frames(frame, "_day"):
        raw = int(group["_risk"].sum())
        score = min(100, raw)
        rows.append(
            {
                "date": day,
                "count": len(group),
                "users": int(unique_count(group["user_id"])),
                "abnormal": int(group["_abnormal"].sum()),
                "abnormal_rate": pct(int(group["_abnormal"].sum()), len(group)),
                "burst_events": int(group["_event_start"].sum()),
                "important": int(group["_important"].sum()),
                "priv_success": int(group["_priv_success"].sum()),
                "important_priv": int(
                    (group["_important"] & group["_priv_success"]).sum()
                ),
                "score": score,
                "raw_score": raw,
                "level": _risk_name(score),
            }
        )
    return rows


def _audit_stats(frame):
    days = _daily(frame)
    return {
        "count": len(frame),
        "abnormal": int(frame["_abnormal"].sum()),
        "burst_events": int(frame["_event_start"].sum()),
        "important": int(frame["_important"].sum()),
        "priv_success": int(frame["_priv_success"].sum()),
        "important_priv": int((frame["_important"] & frame["_priv_success"]).sum()),
        "observed_days": len(days),
        "risk": finite(sum((d["score"] for d in days)) / len(days), 2)
        if days
        else None,
        "high_days": sum((d["score"] >= 50 for d in days)),
        "critical_days": sum((d["score"] >= 75 for d in days)),
    }


AUDIT_SOURCE = "audit_access_logs + audit_log_labels + audit_users + audit_resources"
SCENARIOS = {
    "burst_failed_login": "반복 로그인 실패",
    "after_hours_access": "비업무시간 접근",
    "privilege_escalation": "권한 상승",
}


def _audit_types(frame):
    rows = []
    for key, label in SCENARIOS.items():
        group = frame.filter(frame["scenario_type"] == key)
        rows.append(
            {
                "label": label,
                "count": len(group),
                "success": int(group["_success"].sum()),
                "important": int(group["_important"].sum()),
                "events": int(group["_event_start"].sum())
                if key == "burst_failed_login"
                else None,
                "risk": int(group["_risk"].sum()),
            }
        )
    return table(
        "audit-types",
        "이상 유형 및 위험도 기여",
        [
            ("label", "유형"),
            ("count", "로그(건)"),
            ("success", "성공(건)"),
            ("important", "중요 성공"),
            ("events", "반복 사건"),
            ("risk", "위험 원점수"),
        ],
        rows,
        AUDIT_SOURCE,
        "일일 상한 적용 전 점수. 라벨은 사고 확정값이 아닙니다.",
    )


def _audit_systems(frame):
    rows = []
    for name, group in group_frames(frame, "resource_type"):
        rows.append(
            {
                "system": name,
                "count": len(group),
                "abnormal": int(group["_abnormal"].sum()),
                "rate": pct(int(group["_abnormal"].sum()), len(group)),
                "important": int(group["_important"].sum()),
                "priv_success": int(group["_priv_success"].sum()),
            }
        )
    rows.sort(key=lambda r: (-r["important"], r["system"]))
    return table(
        "audit-systems",
        "시스템별 위험 노출",
        [
            ("system", "시스템"),
            ("count", "전체 로그"),
            ("abnormal", "이상 로그"),
            ("rate", "이상 비율(%)"),
            ("important", "중요 성공"),
            ("priv_success", "권한 상승 성공"),
        ],
        rows,
        AUDIT_SOURCE,
    )


def _previous_month(month):
    value = datetime.fromisoformat(month + "-01") - timedelta(days=1)
    return value.strftime("%Y-%m")


def _previous_quarter(period):
    year, quarter = (int(period[:4]), int(period[-1]))
    return f"{year}-Q{quarter - 1}" if quarter > 1 else f"{year - 1}-Q4"


def _calendar(frame, period):
    if len(period) == 10:
        start = datetime.fromisoformat(period)
        end = start
    elif "-Q" in period:
        year, quarter = (int(period[:4]), int(period[-1]))
        start = datetime(year, quarter * 3 - 2, 1)
        end = datetime(year, quarter * 3, cal.monthrange(year, quarter * 3)[1])
    elif len(period) == 7:
        start = datetime.fromisoformat(period + "-01")
        end = start.replace(day=cal.monthrange(start.year, start.month)[1])
    else:
        start = datetime.fromisoformat(frame["_day"].min())
        end = datetime.fromisoformat(frame["_day"].max())
    return [
        (start + timedelta(days=day)).strftime("%Y-%m-%d")
        for day in range((end - start).days + 1)
    ]


def _audit(template_id, tables, scope):
    full, profile, users, resources = _audit_frame(
        tables, require_profile=template_id == "D10-01"
    )
    period = str(scope.get("period") or "all")
    if period == "all" and template_id != "D10-01":
        period = (
            full["_day"].max()
            if template_id == "D10-02"
            else full["_month"].max()
            if template_id == "D10-03"
            else f"{full['_time'].max().year}-Q{(full['_time'].max().month - 1) // 3 + 1}"
        )
    current = select_period(full, period)
    stats = _audit_stats(current)
    days = _daily(current)
    calendar = _calendar(current, period)
    day_lookup = {row["date"]: row for row in days}
    series = [
        day_lookup.get(
            day,
            {
                "date": day,
                "count": None,
                "abnormal": None,
                "burst_events": None,
                "score": None,
                "level": "미평가",
                "important": None,
                "priv_success": None,
            },
        )
        for day in calendar
    ]
    missing_days = len(calendar) - len(days)
    source = AUDIT_SOURCE
    risk = stats["risk"]
    summary = f"전체 접근 {len(current):,}건 중 이상 라벨 {stats['abnormal']:,}건({pct(stats['abnormal'], len(current))}%)입니다. 관측일 평균 위험도 {risk}점, 중요 자원 이상 성공 {stats['important']}건입니다."
    metrics = [
        metric(
            "count",
            "전체 접근",
            len(current),
            "건",
            "선택 기간 원본 request_id 수",
            source,
        ),
        metric(
            "anomalies",
            "이상 라벨",
            stats["abnormal"],
            "건",
            "scenario_type != normal",
            source,
        ),
        metric(
            "important",
            "중요 자원 이상 성공",
            stats["important"],
            "건",
            "이상 라벨 AND Success AND criticality=high",
            source,
        ),
        metric(
            "risk",
            "평균 일일 위험도",
            risk,
            "점",
            "관측일별 min(100, 위험 원점수)의 산술평균",
            source,
        ),
    ]
    types = _audit_types(current)
    systems = _audit_systems(current)
    daily_table = table(
        "audit-days",
        "일일 위험도 추이",
        [
            ("date", "KST 날짜"),
            ("count", "전체 로그"),
            ("abnormal", "이상 로그"),
            ("burst_events", "반복 사건"),
            ("score", "위험도"),
            ("level", "등급"),
            ("important", "중요 성공"),
            ("priv_success", "권한 상승 성공"),
        ],
        series,
        source,
        "로그 없는 날짜는 null(미평가)이며 위험도 0점으로 채우지 않습니다.",
    )
    title = {
        "D10-01": "접근 감사 로그 EDA 보고서",
        "D10-02": "일일 접근 위험도 보고서",
        "D10-03": "월간 접근 위험도 보고서",
        "D10-04": "분기 접근 위험도 보고서",
    }[template_id]
    if template_id == "D10-01":
        month_rows = []
        for month, group in group_frames(current, "_month"):
            values = _audit_stats(group)
            month_rows.append(
                {
                    "month": month,
                    "count": len(group),
                    "abnormal": values["abnormal"],
                    "rate": pct(values["abnormal"], len(group)),
                    "risk": values["risk"],
                }
            )
        monthly = table(
            "audit-months",
            "월별 접근 및 이상 로그",
            [
                ("month", "월"),
                ("count", "전체 로그"),
                ("abnormal", "이상 로그"),
                ("rate", "이상 비율(%)"),
                ("risk", "위험도 평균"),
            ],
            month_rows,
            source,
        )
        missing_rows = [
            {
                "column": key,
                "missing": int(current[key].is_null().sum()),
                "meaning": text,
            }
            for key, text in [
                ("fail_reason", "성공 접근의 실패 사유 없음 가능"),
                ("role_before", "Grant_Role 외 행동 미기록 가능"),
                ("role_after", "성공 Grant_Role 외 미기록 가능"),
            ]
        ]
        sections = [
            section(
                "profile",
                "데이터 품질 및 결합 검증",
                summary,
                metrics,
                [
                    table(
                        "audit-profile",
                        "원본 파일과 키 정합성",
                        [
                            ("file", "파일"),
                            ("rows", "원본 행"),
                            ("columns", "원본 열"),
                            ("duplicate_keys", "키 중복"),
                        ],
                        profile,
                        source,
                    ),
                    table(
                        "audit-missing",
                        "구조적 결측값",
                        [("column", "열"), ("missing", "결측 행"), ("meaning", "해석")],
                        missing_rows,
                        source,
                    ),
                ],
            ),
            section(
                "distribution",
                "이상 접근 및 결과 분포",
                f"반복 실패 {int((current['scenario_type'] == 'burst_failed_login').sum()):,}건은 같은 KST 날짜·사용자·IP, 인접 간격 5분 이하 기준 {stats['burst_events']:,}개 사건으로 계산됩니다.",
                tables=[types],
                charts=[
                    chart(
                        "audit-type-chart",
                        "이상 유형별 로그",
                        "audit-types",
                        "label",
                        "count",
                        "건",
                    )
                ],
            ),
            section(
                "temporal",
                "시계열 및 접속 환경 특성",
                f"관측일 {len(days)}/{len(calendar)}일, 로그 미관측 {missing_days}일입니다. 미관측일은 정상 또는 누락으로 확정할 수 없습니다.",
                tables=[monthly],
                charts=[
                    chart(
                        "audit-month-chart",
                        "월별 이상 로그",
                        "audit-months",
                        "month",
                        "abnormal",
                        "건",
                    )
                ],
            ),
            section(
                "entities",
                "사용자·자원 위험 특성",
                f"등록 사용자 {len(users):,}명, 등록 자원 {len(resources):,}개. 현재 범위 관측 사용자는 {unique_count(current['user_id']):,}명입니다.",
                tables=[systems],
            ),
            section(
                "risk",
                "일일 위험도 산정 및 활용 기준",
                "가중치는 예시 양식의 기획 규칙이며 검증된 사고 확률이 아닙니다. 승인·처리 상태를 임의로 생성하지 않습니다.",
                tables=[daily_table],
                charts=[
                    chart(
                        "audit-risk-chart",
                        "일일 위험도",
                        "audit-days",
                        "date",
                        "score",
                        "점",
                        "line",
                    )
                ],
            ),
        ]
    elif template_id == "D10-02":
        if len(period) != 10:
            raise ValueError("일일 접근 보고서는 YYYY-MM-DD 날짜를 선택하세요.")
        hourly = []
        for hour in range(24):
            group = current.filter(current["_time"].dt.hour() == hour)
            hourly.append(
                {
                    "hour": f"{hour:02d}시",
                    "abnormal": int(group["_abnormal"].sum()),
                    "burst": int(
                        (group["scenario_type"] == "burst_failed_login").sum()
                    ),
                    "after_hours": int(
                        (group["scenario_type"] == "after_hours_access").sum()
                    ),
                    "privilege": int(
                        (group["scenario_type"] == "privilege_escalation").sum()
                    ),
                }
            )
        evidence_limit = scope.get("_registered_parameters", {}).get(
            "evidence_limit", 20
        )
        if type(evidence_limit) is not int or not 1 <= evidence_limit <= 1000:
            raise ValueError("상세 근거 표시 한도는 1~1000건의 정수여야 합니다.")
        evidence = []
        for row in (
            current.filter(
                pl.col("_abnormal") & (pl.col("scenario_type") != "burst_failed_login")
            )
            .sort(["_risk", "_time"], descending=[True, False], maintain_order=True)
            .head(evidence_limit)
            .iter_rows(named=True)
        ):
            evidence.append(
                {
                    "time": row["_time"].strftime("%H:%M:%S"),
                    "type": SCENARIOS[row["scenario_type"]],
                    "user": row["user_id"],
                    "resource": row["resource_id"],
                    "result": row["result"],
                    "owner": row["owner_team"],
                    "request": row["request_id"],
                    "risk": int(row["_risk"]),
                }
            )
        prev_day = str(datetime.fromisoformat(period).date() - timedelta(days=1))
        previous = full.filter(full["_day"] == prev_day)
        before30 = full.filter(
            (
                full["_day"]
                >= str((datetime.fromisoformat(period) - timedelta(days=30)).date())
            )
            & (full["_day"] < period)
        )
        prior_risk = _audit_stats(previous)["risk"] if len(previous) else None
        baseline_risk = _audit_stats(before30)["risk"] if len(before30) else None
        risk_note = f"당일 위험도 {risk}점({_risk_name(risk)}). 전일 {(prior_risk if prior_risk is not None else '미평가')}점, 직전 30개 달력일 관측일 평균 {(baseline_risk if baseline_risk is not None else '미평가')}점입니다."
        sections = [
            section("overview", "일일 접근 위험도", risk_note, metrics),
            section(
                "hourly",
                "시간대별 이상 접근 로그",
                tables=[
                    table(
                        "audit-hours",
                        "0–23시 이상 로그",
                        [
                            ("hour", "KST 시간"),
                            ("abnormal", "이상 합계"),
                            ("burst", "반복 실패"),
                            ("after_hours", "시간외"),
                            ("privilege", "권한 상승"),
                        ],
                        hourly,
                        source,
                    )
                ],
                charts=[
                    chart(
                        "audit-hour-chart",
                        "시간대별 이상 로그",
                        "audit-hours",
                        "hour",
                        "abnormal",
                        "건",
                    )
                ],
            ),
            section("types", "이상 유형 및 위험도 기여", tables=[types]),
            section(
                "evidence",
                "우선 검토 증적",
                tables=[
                    table(
                        "audit-evidence",
                        f"비반복 이상 위험점 상위 {evidence_limit}건",
                        [
                            ("time", "시각"),
                            ("type", "유형"),
                            ("user", "사용자"),
                            ("resource", "자원"),
                            ("result", "결과"),
                            ("owner", "담당팀"),
                            ("request", "원본 request_id"),
                            ("risk", "위험점"),
                        ],
                        evidence,
                        source,
                    )
                ],
            ),
            section(
                "actions",
                "당일 조치 권고 (실행 여부 미확인)",
                f"중요 자원 이상 성공 {stats['important']}건의 접근 목적과 승인 이력을 확인합니다. 반복 실패 {stats['burst_events']}개 사건은 계정 단위로 점검합니다.",
            ),
        ]
    else:
        if template_id == "D10-03":
            if len(period) != 7 or "Q" in period:
                raise ValueError("월간 보고서는 YYYY-MM을 선택하세요.")
            previous_period = _previous_month(period)
        else:
            if "-Q" not in period:
                raise ValueError("분기 보고서는 YYYY-Q1 형식으로 선택하세요.")
            previous_period = _previous_quarter(period)
        try:
            previous = select_period(full, previous_period)
        except ValueError:
            previous = full.head(0)
        old = _audit_stats(previous) if len(previous) else None
        compare_labels = {
            "count": "전체 접근 로그",
            "abnormal": "이상 라벨 로그",
            "burst_events": "반복 실패 사건",
            "priv_success": "이상 권한 상승 성공",
            "important": "중요 자원 이상 성공",
            "important_priv": "중요 자원 권한 상승 성공",
            "high_days": "높음 이상 일수(50점+)",
            "critical_days": "심각 일수(75점+)",
            "risk": "평균 일일 위험도",
        }
        compare_rows = [
            {
                "label": label,
                "unit": (
                    "점"
                    if key == "risk"
                    else "일"
                    if key in ("high_days", "critical_days")
                    else "건"
                ),
                "previous": old[key] if old else None,
                "current": stats[key],
                "delta": finite(stats[key] - old[key], 2)
                if old and old[key] is not None
                else None,
            }
            for key, label in compare_labels.items()
        ]
        high = sorted(days, key=lambda item: (-item["score"], item["date"]))[:5]
        sections = [
            section(
                "trend",
                "일일 위험도 추이",
                summary,
                metrics,
                [daily_table],
                [
                    chart(
                        "audit-period-risk",
                        "일일 위험도",
                        "audit-days",
                        "date",
                        "score",
                        "점",
                        "line",
                    )
                ],
            ),
            section(
                "comparison",
                "직전 기간 대비 핵심 지표",
                f"현재 {period}, 직전 {previous_period}. 현재 관측일 {len(days)}/{len(calendar)}일, 미관측일은 평균에서 제외합니다.",
                tables=[
                    table(
                        "audit-period-compare",
                        "직전 기간 대비",
                        [
                            ("label", "지표"),
                            ("previous", "직전 기간"),
                            ("current", "현재 기간"),
                            ("delta", "증감"),
                        ],
                        compare_rows,
                        source,
                    )
                ],
            ),
            section("types", "유형별 위험 기여", tables=[types]),
            section("systems", "시스템별 위험 노출", tables=[systems]),
            section(
                "concentration",
                "기간 내 위험 집중 구간",
                tables=[
                    table(
                        "audit-top-days",
                        "일일 위험도 상위 5일",
                        [
                            ("date", "날짜"),
                            ("score", "위험도"),
                            ("level", "등급"),
                            ("abnormal", "이상 로그"),
                            ("burst_events", "반복 사건"),
                            ("priv_success", "권한 성공"),
                            ("important", "중요 성공"),
                        ],
                        high,
                        source,
                    )
                ],
            ),
            section(
                "actions",
                "후속 조치 권고",
                f"중요 자원 이상 성공 {stats['important']}건, 이상 권한 상승 성공 {stats['priv_success']}건의 승인 증적을 확인합니다. 반복 실패 {stats['burst_events']}개 사건의 처리 상태는 제공되지 않았습니다.",
            ),
        ]
    from .audit_display import audit_facts, d10_02_request_id_short_lookup

    display, extra, drafts = audit_facts(
        template_id, full, current, stats, days, calendar, users, resources, profile
    )
    if template_id == "D10-02":
        display["request_id_short_lookup"] = d10_02_request_id_short_lookup(evidence)
        display["kpi_supplement"] = {
            "daily_prior_risk": prior_risk,
            "risk_delta_previous": risk - prior_risk
            if prior_risk is not None
            else None,
        }
        grade = display["audit_fields"]["p01_line007"]
        delta = display["kpi_supplement"]["risk_delta_previous"]
        comparison = (
            f"전일 {format_numeric_value(delta, fixed_decimals=0, show_positive_sign=True)}점"
            if delta is not None
            else "전일 미평가"
        )
        display["audit_fields"]["p01_line007"] = f"{grade} · {comparison}"
    if template_id == "D10-04":
        previous_days = _daily(previous)
        current_mean = sum(day["score"] for day in days) / len(days) if days else None
        previous_mean = (
            sum(day["score"] for day in previous_days) / len(previous_days)
            if previous_days
            else None
        )
        display["kpi_supplement"] = {
            "risk_delta_previous": (
                current_mean - previous_mean
                if current_mean is not None and previous_mean is not None
                else None
            ),
            "anomaly_rate": stats["abnormal"] * 100 / len(current)
            if len(current)
            else None,
            "anomaly_user_count": unique_count(
                current.filter(pl.col("_abnormal"))["user_id"]
            ),
            "important_privilege_success": stats["important_priv"],
        }
    if extra:
        sections.append(section("display-evidence", "양식 계산 근거", tables=extra))
    return {
        "layout_facts": display,
        "draft_values": drafts,
        "title": title,
        "subtitle": f"{(period if period != 'all' else '전체')} · KST · 실제 관측 {current['_day'].min()} ~ {current['_day'].max()}",
        "summary": summary,
        "sections": sections,
        "warnings": [
            "scenario_type은 사후 평가 라벨이며 실제 사고 확정 또는 실시간 탐지 성능을 뜻하지 않습니다.",
            "일일 위험 점수는 기획 가중치이며 검증된 사고 확률이 아닙니다.",
            f"기간 내 로그가 없는 {missing_days}일은 0점으로 채우지 않고 미평가로 둡니다.",
        ],
        "calculation_notes": [
            "request_id 1:1, user_id/resource_id N:1 연결과 키 중복/미연결을 검사합니다.",
            "동일 KST 날짜·사용자·IP의 반복 실패 라벨을 정렬하여 인접 간격이 5분을 초과하면 새 사건으로 분리합니다.",
            "위험 원점수=2×반복 사건 + 시간외 실패/성공 3/5 + 권한상승 실패/성공 5/10 + 중요 자원 이상 성공 5; 일일 상한 100.",
            "위험 등급: 0≤낮음<25, 25≤주의<50, 50≤높음<75, 75≤심각≤100. 기간은 관측일 평균.",
            "KST 날짜 경계를 사용하며 미관측일은 평균 분모에서 제외합니다.",
        ],
        "verification": {
            "level": "raw_computed",
            "notes": "원본 CSV 4종을 결합하고 라벨·사건·기획 위험점수를 재계산. 예시 숫자를 입력으로 쓰지 않음.",
            "module": "d10-audit-v1",
            **stats,
        },
    }


def _cost_units(frame, key):
    values = []
    for value in frame[key]:
        try:
            amount = Decimal(str(value)) * 10000
            if not amount.is_finite() or amount != amount.to_integral_value():
                raise ValueError
            values.append(int(amount))
        except ValueError, ArithmeticError:
            raise ValueError(
                f"{key}는 비어 있지 않은 소수 4자리 이내 금액이어야 합니다."
            ) from None
    if sum((abs(value) for value in values)) > 2**63 - 1:
        raise ValueError("비용 합계가 64비트 정수 범위를 초과합니다.")
    return frame.with_columns(pl.Series("_cost_units", values, dtype=pl.Int64))


def _cost(value, digits=2):
    from .finops_precision import cost

    return cost(value, digits)


def _tag_classes(frame):
    team = frame["tag_team"].fill_null("").cast(pl.String).str.strip_chars() != ""
    env = frame["tag_env"].fill_null("").cast(pl.String).str.strip_chars() != ""
    return [
        ("완전 분류", team & env),
        ("환경만 누락", team & ~env),
        ("팀만 누락", ~team & env),
        ("둘 다 누락", ~team & ~env),
    ]


def _cost_groups(frame, column, total, limit=None):
    label = pl.col(column).cast(pl.String).fill_null("").str.strip_chars()
    grouped = (
        frame.with_columns(
            pl.when(label == "").then(pl.lit("미분류")).otherwise(label).alias("_label")
        )
        .group_by("_label")
        .agg(pl.col("_cost_units").sum())
        .sort(["_cost_units", "_label"], descending=[True, False])
    )
    if limit:
        grouped = grouped.head(limit)
    return [
        {
            "label": label,
            "cost": _cost(int(value)),
            "share": _finops_percentage(int(value), total),
        }
        for label, value in grouped.iter_rows()
    ]


FINOPS_SOURCE = "finops_billing_raw (원장) / finops_cost_mart_daily (대사)"


def _finops_percentage(numerator, denominator):
    from .finops_precision import percentage

    return percentage(numerator, denominator)


def _finops(template_id, tables, scope):
    from .finops_precision import is_exact, metric, table
    from .finops_precision import percentage as pct

    raw = require_table(
        tables,
        "finops_billing_raw",
        [
            "line_item_id",
            "usage_date",
            "invoice_month",
            "account_id",
            "project_id",
            "service",
            "sku",
            "region",
            "usage_amount",
            "cost",
            "resource_id",
            "tag_team",
            "tag_env",
        ],
    )
    mart = require_table(
        tables,
        "finops_cost_mart_daily",
        [
            "usage_date",
            "invoice_month",
            "account_id",
            "project_id",
            "service",
            "region",
            "tag_team",
            "tag_env",
            "total_cost",
            "line_item_count",
        ],
    )
    require_unique(raw, "line_item_id", "finops_billing_raw")
    raw = _cost_units(raw, "cost")
    mart = _cost_units(mart, "total_cost")
    mart = numeric(mart, ["line_item_count"], nonnegative=True)
    if (mart["line_item_count"] % 1 != 0).any():
        raise ValueError("마트의 line_item_count는 정수여야 합니다.")
    raw = date_column(raw, "usage_date")
    mart = date_column(mart, "usage_date")
    month = str(scope.get("period") or scope.get("month") or raw["_month"].min())
    if month == "all" or len(month) != 7 or (not month[5:].isdigit()):
        raise ValueError("FinOps 보고서는 YYYY-MM 기간을 선택하세요.")
    current = select_period(raw, month)
    current_mart = mart.filter(mart["_month"] == month).clone()
    total = int(current["_cost_units"].sum())
    mart_total = int(current_mart["_cost_units"].sum())
    if total <= 0:
        raise ValueError(
            "선택 기간 총비용이 0 이하입니다. 비용 비중·최적화 기준을 확인하세요."
        )
    days_in_month = cal.monthrange(int(month[:4]), int(month[5:]))[1]
    daily = grouped_sum(raw, "_day", "_cost_units")
    current_daily = {
        day: value for day, value in daily.items() if day.startswith(month)
    }
    months = grouped_sum(raw.filter(pl.col("_month") <= month), "_month", "_cost_units")
    prior_month = _previous_month(month)
    prior = months.get(prior_month)
    classes = _tag_classes(current)
    complete = int(current.filter(classes[0][1])["_cost_units"].sum())
    missing_amount = total - complete
    tag_rows = [
        {
            "label": label,
            "count": int(mask.sum()),
            "cost": _cost(int(current.filter(mask)["_cost_units"].sum())),
            "share": pct(int(current.filter(mask)["_cost_units"].sum()), total),
        }
        for label, mask in classes
    ]
    tags_table = table(
        "finops-tag-quality",
        "팀·환경 태그의 상호 배타적 분류",
        [
            ("label", "태그 상태"),
            ("count", "원장 행"),
            ("cost", "비용"),
            ("share", "총비용 비중(%)"),
        ],
        tag_rows,
        FINOPS_SOURCE,
        "누락 범위는 겹치지 않습니다. 태그 보완 자체를 실제 비용 절감으로 합산하지 않습니다.",
    )
    current_daily_rows = [
        {
            "date": day,
            "cost": _cost(int(value)),
            "daily_average": _cost(Decimal(total) / days_in_month),
        }
        for day, value in current_daily.items()
    ]
    daily_table = table(
        "finops-daily",
        "일별 비용 추이",
        [("date", "사용 날짜"), ("cost", "비용"), ("daily_average", "월 달력일 평균")],
        current_daily_rows,
        FINOPS_SOURCE,
    )
    monthly_rows = [
        {
            "month": m,
            "total": _cost(int(value)),
            "daily_average": _cost(
                Decimal(int(value)) / cal.monthrange(int(m[:4]), int(m[5:]))[1]
            ),
        }
        for m, value in months.items()
    ]
    if template_id == "D11-01":
        same_year = len({row["month"][:4] for row in monthly_rows}) <= 1
        for row in monthly_rows:
            row["month_state"] = "selected" if row["month"] == month else "previous"
            row["month_axis_label"] = (
                row["month"][-2:] if same_year else row["month"][2:]
            )
            total_value = Decimal(int(months[row["month"]])) / 10000
            row["total_label"] = (
                format_numeric_value(total_value / 1000, display_decimals=1) + "k"
                if abs(total_value) >= 1000
                else format_numeric_value(
                    total_value, display_decimals=0, thousands_separator=True
                )
            )
            row["daily_average_label"] = format_numeric_value(
                total_value
                / cal.monthrange(int(row["month"][:4]), int(row["month"][5:]))[1],
                display_decimals=0,
                thousands_separator=True,
            )
    monthly_table = table(
        "finops-months",
        "월별 총비용 및 일평균 비용",
        [("month", "월"), ("total", "총비용"), ("daily_average", "달력일 일평균")],
        monthly_rows,
        FINOPS_SOURCE,
        "현재 월까지 관측된 자료만 사용합니다. 일평균 분모는 월 달력일 수입니다.",
    )
    source = FINOPS_SOURCE
    warnings = [
        "원본 cost의 통화가 명시되지 않아 원·달러로 변환하거나 표기하지 않았습니다.",
        "외부 청구서·세금·할인·예산·실제 자원 사용률과의 대사는 제공 자료만으로 할 수 없습니다.",
    ]
    if len(current_daily) < days_in_month:
        warnings.append(
            f"{days_in_month}개 달력일 중 {len(current_daily)}일만 비용 행이 관측되었습니다. 미관측일의 수집 완전성을 확인하세요."
        )
    if total != mart_total:
        warnings.append(
            f"원장과 마트의 합계가 {_cost(total - mart_total)}만큼 다릅니다. 본문은 원장 기준이며 마트 불일치를 숨기지 않습니다."
        )
    if int(current_mart["line_item_count"].sum()) != len(current):
        warnings.append("마트 line_item_count 합계와 원장 행 수가 다릅니다.")
    mismatch_dates = current["invoice_month"].cast(pl.String) != current["_month"]
    if mismatch_dates.any():
        warnings.append(
            f"invoice_month와 사용 날짜 월이 다른 {int(mismatch_dates.sum())}행을 usage_date 월 기준으로 집계했습니다."
        )
    verification = {
        "level": "raw_computed",
        "notes": "원장으로 계산하고 마트 합계·행 수를 별도 대사. 예시 숫자 미사용.",
        "module": "d11-finops-v1",
        "raw_rows": len(current),
        "mart_rows": len(current_mart),
        "total_cost_4dp": _cost(total, 4),
        "mart_total_cost_4dp": _cost(mart_total, 4),
        "mart_line_count": int(current_mart["line_item_count"].sum()),
        "reconciled": total == mart_total
        and int(current_mart["line_item_count"].sum()) == len(current),
    }
    if template_id == "D11-01":
        title = "비용 개요 보고서"
        summary = f"{month} 총비용 {format_numeric_value(_cost(total), thousands_separator=True)}, 달력일 평균 {format_numeric_value(_cost(Decimal(total) / days_in_month), thousands_separator=True)}입니다. 팀·환경 태그 완전 비용 비중은 {pct(complete, total)}%입니다."
        groups = []
        for identifier, heading, column, limit in [
            ("services", "서비스별 비용 구성", "service", None),
            ("teams", "팀별 비용 순위", "tag_team", None),
            ("environments", "환경별 비용", "tag_env", None),
            ("skus", "상위 5개 SKU", "sku", 5),
            ("projects", "상위 5개 프로젝트", "project_id", 5),
        ]:
            tab = table(
                "finops-" + identifier,
                heading,
                [("label", "항목"), ("cost", "비용"), ("share", "총비용 비중(%)")],
                _cost_groups(current, column, total, limit),
                source,
            )
            groups.append(
                section(
                    identifier,
                    heading,
                    tables=[tab],
                    charts=[
                        chart(
                            "chart-" + identifier,
                            heading,
                            tab["id"],
                            "label",
                            "cost",
                            "cost 원본 단위",
                        )
                    ],
                )
            )
        sections = [
            section(
                "overview",
                "일별 비용 추이",
                summary,
                [
                    metric(
                        "total",
                        "월간 총비용",
                        _cost(total),
                        "cost 원본 단위",
                        "sum(cost), 원장 소수4자리 정수화 후 합산",
                        source,
                    ),
                    metric(
                        "daily_average",
                        "일평균 비용",
                        _cost(Decimal(total) / days_in_month),
                        "cost 원본 단위",
                        f"월 비용 / {days_in_month}개 달력일",
                        source,
                    ),
                    metric(
                        "tag_completeness",
                        "팀·환경 태그 완전성",
                        pct(complete, total),
                        "%",
                        "두 태그가 있는 원장 비용 / 전체 비용 × 100",
                        source,
                    ),
                    metric(
                        "month_change",
                        "전월 비용 증감률",
                        pct(total - prior, prior) if prior is not None else None,
                        "%",
                        "(당월 비용/직전 달력월 비용−1)×100",
                        source,
                    ),
                ],
                [daily_table],
                [
                    chart(
                        "finops-daily-chart",
                        "일별 비용",
                        "finops-daily",
                        "date",
                        "cost",
                        "cost 원본 단위",
                        "line",
                    )
                ],
            ),
            section(
                "months",
                "월별 총비용 및 일평균 비용",
                tables=[monthly_table],
                charts=[
                    chart(
                        "finops-month-chart",
                        "월별 총비용",
                        "finops-months",
                        "month",
                        "total",
                        "cost 원본 단위",
                    )
                ],
            ),
            *groups,
            section(
                "tags",
                "비용 배분 품질",
                f"원장 {len(current):,}행, 마트 {len(current_mart):,}행. 합계 차이 {format_numeric_value(_cost(total - mart_total, 4), thousands_separator=True)}. 고유 계정 {unique_count(current['account_id'])}, 프로젝트 {unique_count(current['project_id'])}, 리소스 {unique_count(current['resource_id'])}개입니다.",
                tables=[tags_table],
            ),
        ]
    elif template_id == "D11-02":
        title = "이상 비용 분석 보고서"
        detection = []
        for day, actual in current_daily.items():
            preceding = [
                (datetime.fromisoformat(day) - timedelta(days=7 * week)).strftime(
                    "%Y-%m-%d"
                )
                for week in range(1, 5)
            ]
            evaluated = all((value in daily for value in preceding))
            base = (
                Decimal(sum((int(daily[d]) for d in preceding))) / 4
                if evaluated
                else None
            )
            threshold = (
                max(base * Decimal("1.20"), base + Decimal(5000000))
                if base is not None
                else None
            )
            candidate = bool(Decimal(int(actual)) > threshold) if evaluated else None
            detection.append(
                {
                    "date": day,
                    "actual": _cost(int(actual)),
                    "baseline": _cost(base) if base is not None else None,
                    "threshold": _cost(threshold) if threshold is not None else None,
                    "excess": _cost(Decimal(int(actual)) - base)
                    if base is not None
                    else None,
                    "increase": (
                        (Decimal(int(actual)) / base - 1) * 100
                        if is_exact()
                        else finite((Decimal(int(actual)) / base - 1) * 100, 2)
                    )
                    if base is not None and base
                    else None,
                    "candidate": candidate,
                    "status": "탐지 후보"
                    if candidate
                    else "미충족"
                    if evaluated
                    else "미평가(과거 4주 부족)",
                    "_excess_units": Decimal(int(actual)) - base
                    if candidate
                    else Decimal(0),
                }
            )
        candidates = [row for row in detection if row["candidate"]]
        evaluated = sum((row["candidate"] is not None for row in detection))
        excess = sum((row["_excess_units"] for row in detection), Decimal(0))
        for row in detection:
            row.pop("_excess_units")
        tab = table(
            "finops-anomaly-days",
            "실제 일비용·기준 비용·탐지 임계선",
            [
                ("date", "일자"),
                ("actual", "실제 비용"),
                ("baseline", "직전 동일요일 4주 평균"),
                ("threshold", "탐지 임계선"),
                ("excess", "실제−기준"),
                ("increase", "증가율(%)"),
                ("status", "판정"),
            ],
            detection,
            source,
            "직전 7·14·21·28일 비용이 모두 있어야 평가. 실제>max(기준×1.20, 기준+500)일 때 후보. 경계는 초과(>)입니다.",
        )
        summary = f"{month} 관측 {len(detection)}일 중 평가 가능 {evaluated}일, 탐지 후보 {len(candidates)}일입니다. 후보일 실제−기준 순초과 합계는 {format_numeric_value(_cost(excess), thousands_separator=True)}입니다."
        sections = [
            section(
                "overview",
                "실제 일비용 · 기준 비용 · 탐지 임계선",
                summary,
                [
                    metric(
                        "candidates",
                        "탐지 후보",
                        len(candidates),
                        "일",
                        "4주 동일요일 비교 가능한 날 중 실제>max(기준×1.2,기준+500)",
                        source,
                    ),
                    metric(
                        "evaluated",
                        "평가 가능",
                        evaluated,
                        "일",
                        "직전 7/14/21/28일 비용이 모두 존재하는 날",
                        source,
                    ),
                    metric(
                        "excess",
                        "후보일 순초과 합계",
                        _cost(excess),
                        "cost 원본 단위",
                        "후보일의 (실제 비용−4주 기준) 합계",
                        source,
                    ),
                ],
                [tab],
                [
                    chart(
                        "finops-anomaly-actual",
                        "일별 실제 비용",
                        "finops-anomaly-days",
                        "date",
                        "actual",
                        "cost 원본 단위",
                        "line",
                    ),
                    chart(
                        "finops-anomaly-excess",
                        "일별 순초과 비용",
                        "finops-anomaly-days",
                        "date",
                        "excess",
                        "cost 원본 단위",
                    ),
                ],
            ),
            section(
                "observations",
                "후보일 및 관찰 대상",
                "미평가일은 정상 판정이 아닙니다. 임계치 미충족 역시 비용 적정성이나 이상 없음의 확정이 아닙니다.",
                tables=[
                    table(
                        "finops-anomaly-top",
                        "평가 가능일 순초과 상위",
                        [
                            ("date", "일자"),
                            ("baseline", "기준 비용"),
                            ("actual", "실제 비용"),
                            ("excess", "순초과"),
                            ("increase", "증가율(%)"),
                            ("status", "판정"),
                        ],
                        sorted(
                            [row for row in detection if row["candidate"] is not None],
                            key=lambda row: -(row["excess"] or 0),
                        )[:10],
                        source,
                    )
                ],
            ),
            section(
                "context",
                "서비스별 비용 및 검토 근거",
                tables=[
                    table(
                        "finops-anomaly-services",
                        "기간 서비스 비용",
                        [("label", "서비스"), ("cost", "비용"), ("share", "비중(%)")],
                        _cost_groups(current, "service", total),
                        source,
                    )
                ],
            ),
            section(
                "limits",
                "판정 및 해석",
                f"과거 비교가 불가능한 {len(detection) - evaluated}일을 미평가로 남겼습니다. 실제 장애·낭비·원인을 확정하지 않으며 서비스 변경과 사용량을 함께 확인해야 합니다.",
            ),
        ]
        verification.update(
            {
                "candidate_days": len(candidates),
                "evaluated_days": evaluated,
                "candidate_excess": _cost(excess),
            }
        )
    else:
        title = "비용 최적화 보고서"
        storage = current.filter(
            (current["service"] == "CloudStorage") & (current["sku"] == "standard")
        )
        nonprod = current.filter(
            current["service"].is_in(["AmazonEC2", "ManagedDB"])
            & current["tag_env"].is_in(["Dev", "Stage"])
        )
        storage_total = int(storage["_cost_units"].sum())
        nonprod_total = int(nonprod["_cost_units"].sum())
        scenario_rows = []
        for name, storage_rate, compute_rate in [
            ("보수", Decimal("0.05"), Decimal("0.10")),
            ("기본", Decimal("0.10"), Decimal("0.15")),
            ("공격", Decimal("0.15"), Decimal("0.20")),
        ]:
            saving = (
                Decimal(storage_total) * storage_rate
                + Decimal(nonprod_total) * compute_rate
            )
            scenario_rows.append(
                {
                    "label": name,
                    "storage_rate": float(storage_rate * 100),
                    "compute_rate": float(compute_rate * 100),
                    "saving": _cost(saving),
                    "share": saving / Decimal(total) * 100
                    if is_exact()
                    else finite(saving / Decimal(total) * 100, 2),
                    "after": _cost(Decimal(total) - saving),
                }
            )
        base_saving = Decimal(storage_total) * Decimal(".10") + Decimal(
            nonprod_total
        ) * Decimal(".15")
        scenario_table = table(
            "finops-scenarios",
            "절감률 시나리오별 월 절감액",
            [
                ("label", "가정"),
                ("storage_rate", "standard 가정률(%)"),
                ("compute_rate", "Dev·Stage EC2·DB 가정률(%)"),
                ("saving", "가정 절감액"),
                ("share", "총비용 비중(%)"),
                ("after", "가정 적용 후 비용"),
            ],
            scenario_rows,
            source,
            "실측 절감·보장액이 아닙니다. 범위가 서로 겹치지 않으며 적용 비용 외 나머지를 고정합니다.",
        )
        scope_rows = [
            {
                "label": "standard 스토리지",
                "cost": _cost(storage_total),
                "share": pct(storage_total, total),
            },
            {
                "label": "Dev·Stage EC2·DB",
                "cost": _cost(nonprod_total),
                "share": pct(nonprod_total, total),
            },
            {
                "label": "그 외 비용",
                "cost": _cost(total - storage_total - nonprod_total),
                "share": pct(total - storage_total - nonprod_total, total),
            },
        ]
        resources = []
        for identifier, heading, group in [
            ("storage", "standard 스토리지 상위 리소스", storage),
            ("nonprod", "Dev·Stage EC2·DB 상위 리소스", nonprod),
        ]:
            rows = []
            for resource, project, sku, cost in (
                group.drop_nulls(["resource_id", "project_id", "sku"])
                .group_by(["resource_id", "project_id", "sku"])
                .agg(pl.col("_cost_units").sum())
                .sort(
                    ["_cost_units", "resource_id", "project_id", "sku"],
                    descending=[True, False, False, False],
                )
                .head(5)
                .iter_rows()
            ):
                rows.append(
                    {
                        "resource": resource,
                        "project": project,
                        "sku": sku,
                        "cost": _cost(int(cost)),
                    }
                )
            resources.append(
                section(
                    identifier,
                    heading,
                    "비용 규모에 따른 검토 후보이며 낭비 확정 대상이 아닙니다.",
                    tables=[
                        table(
                            "finops-top-" + identifier,
                            heading,
                            [
                                ("resource", "리소스"),
                                ("project", "프로젝트"),
                                ("sku", "SKU"),
                                ("cost", "비용"),
                            ],
                            rows,
                            source,
                        )
                    ],
                )
            )
        observed = raw.filter(raw["_month"] <= month)
        candidates = {}
        for field in ["tag_team", "tag_env"]:
            valid = observed.filter(
                pl.col(field).cast(pl.String).fill_null("").str.strip_chars() != ""
            )
            grouped = valid.group_by("resource_id").agg(
                pl.col(field).n_unique().alias("_count"),
                pl.col(field).first().alias("_value"),
            )
            candidates[field] = dict(
                grouped.filter(pl.col("_count") == 1)
                .select("resource_id", "_value")
                .iter_rows()
            )
        restored_count = 0
        restored_cost = 0
        incomplete_records = current.filter(~classes[0][1])
        for row in incomplete_records.iter_rows(named=True):
            if all(
                (
                    not is_missing(row[field])
                    and str(row[field]).strip()
                    or row["resource_id"] in candidates[field]
                    for field in ["tag_team", "tag_env"]
                )
            ):
                restored_count += 1
                restored_cost += int(row["_cost_units"])
        summary = f"{month} 기본 가정 절감액 {format_numeric_value(_cost(base_saving), thousands_separator=True)}, 가정 적용 후 비용 {format_numeric_value(_cost(Decimal(total) - base_saving), thousands_separator=True)}입니다. 이는 실제 순절감액이 아닌 검토용 시나리오입니다."
        sections = [
            section(
                "scope",
                "비용 최적화 검토 범위",
                summary,
                [
                    metric(
                        "saving",
                        "가정상 월 절감액",
                        _cost(base_saving),
                        "cost 원본 단위",
                        "standard 비용×10% + Dev·Stage EC2·DB 비용×15%",
                        source,
                    ),
                    metric(
                        "after",
                        "가정 적용 후 비용",
                        _cost(Decimal(total) - base_saving),
                        "cost 원본 단위",
                        "월 비용−기본 가정 절감액",
                        source,
                    ),
                    metric(
                        "incomplete",
                        "태그 미완전 비용",
                        _cost(missing_amount),
                        "cost 원본 단위",
                        "tag_team 또는 tag_env 누락 원장 비용 합계",
                        source,
                    ),
                ],
                [
                    table(
                        "finops-optimization-scope",
                        "겹치지 않는 최적화 검토 범위",
                        [
                            ("label", "비용 범위"),
                            ("cost", "비용"),
                            ("share", "전체 비중(%)"),
                        ],
                        scope_rows,
                        source,
                    )
                ],
            ),
            section(
                "scenarios",
                "절감률 시나리오별 월 절감액",
                tables=[scenario_table],
                charts=[
                    chart(
                        "finops-scenario-chart",
                        "가정별 절감액",
                        "finops-scenarios",
                        "label",
                        "saving",
                        "cost 원본 단위",
                    )
                ],
            ),
            *resources,
            section(
                "tags",
                "태그 품질 및 비용 배분",
                f"월말까지 관측된 리소스별 일관 태그로 보완 가능한 후보는 {restored_count:,}행, 비용 {format_numeric_value(_cost(restored_cost), thousands_separator=True)}입니다. 실제 태그를 변경하지 않았으며 소유팀 확인이 필요합니다.",
                tables=[tags_table],
            ),
            section(
                "actions",
                "실행 과제 및 완료 기준",
                "스토리지 접근·보존기간·전환 수수료, EC2·DB 실제 사용률·가용성, 소유팀 확인이 필요합니다. 사용률과 요금 정책이 없어 자동 중지·삭제 또는 실제 절감 실행을 하지 않습니다.",
            ),
        ]
        verification.update(
            {
                "standard_cost": _cost(storage_total),
                "nonprod_ec2_db_cost": _cost(nonprod_total),
                "base_scenario_saving": _cost(base_saving),
                "tag_recovery_candidates": restored_count,
                "tag_incomplete_records": len(incomplete_records),
                "tag_recovery_cost": _cost(restored_cost),
            }
        )
    from .audit_display import finops_facts

    fields, extra, drafts = finops_facts(
        template_id,
        raw,
        current,
        month,
        total,
        current_daily,
        days_in_month,
        sections,
        verification,
    )
    if extra:
        sections.append(section("display-evidence", "양식 계산 근거", tables=extra))
    result = {
        "draft_values": drafts,
        "layout_facts": {
            "finops_fields": fields,
            "tag_incomplete_cost": _cost(missing_amount),
            "calendar_days": days_in_month,
            "observed_days": len(current_daily),
        },
        "title": f"{month} {title}",
        "subtitle": f"{month} · 사용 날짜 기준 · 비용은 원본 cost 단위(통화 미상)",
        "summary": summary,
        "sections": sections,
        "warnings": warnings,
        "calculation_notes": [
            "cost/total_cost를 1/10000 단위 정수로 변환하여 합산하고 계산 결과를 보존합니다. 표시는 최대 소수 1자리 HALF_UP입니다.",
            "월 범위는 usage_date의 달력월입니다. invoice_month 불일치는 경고합니다.",
            "팀·환경 태그 완전성의 분모는 원장 총비용이며 누락 분류는 상호 배타적입니다.",
            "이상 비용은 직전 7·14·21·28일이 모두 있을 때만 평가하고 실제>max(기준×1.20,기준+500) 규칙을 적용합니다.",
            "최적화율은 관측값이 아닌 양식의 가정(5/10, 10/15, 15/20%)이며 원본 원장으로 적용 범위만 계산합니다.",
        ],
        "verification": verification,
    }

    if template_id == "D11-01":
        result["layout_facts"]["calendar_basis_caption"] = f"{days_in_month}일 기준"
        year, month_number = month.split("-", 1)
        month_end = cal.monthrange(int(year), int(month_number))[1]
        date_range = f"{month}-01 ~ {month}-{month_end:02d}"
        result["layout_facts"]["report_period"] = (
            f"{date_range}   |   경영진 · 재무팀  |  결산 핵심 지표와 비용 추이"
        )
        result["layout_facts"]["detail_period"] = (
            f"{date_range}   |   경영진 · 재무팀  |  비용 배분과 주요 지출 대상"
        )
        result["layout_facts"]["report_month"] = month
        result["layout_facts"]["report_title"] = (
            f"{year}년 {int(month_number)}월 비용 개요 보고서"
        )
        has_earlier_observation = any(
            observed_month < month for observed_month in months
        )
        if current_daily:
            maximum_day, maximum_units = min(
                current_daily.items(), key=lambda item: (-item[1], item[0])
            )
            _, minimum_units = min(
                current_daily.items(), key=lambda item: (item[1], item[0])
            )
            maximum_amount = format_numeric_value(
                Decimal(maximum_units) / 10000,
                fixed_decimals=2,
                thousands_separator=True,
            )
            minimum_amount = format_numeric_value(
                Decimal(minimum_units) / 10000,
                fixed_decimals=2,
                thousands_separator=True,
            )
            result["layout_facts"]["daily_extrema_caption"] = (
                f"최고 비용일 {maximum_day[5:]} | {maximum_amount} · 최저 {minimum_amount}"
            )
        else:
            result["layout_facts"]["daily_extrema_caption"] = None
        if prior is None:
            result["layout_facts"]["month_change_caption"] = (
                "직전 월 자료 미관측 · 비교 불가"
                if has_earlier_observation
                else "첫 관측 월 · 비교 불가"
            )
            if has_earlier_observation:
                result["layout_facts"]["calendar_basis_caption"] = (
                    "직전 월 자료 미관측 · 비교 불가"
                )
        elif prior == 0:
            result["layout_facts"]["month_change_caption"] = (
                "전월 비용 0 · 증감률 산출 불가"
            )
            result["layout_facts"]["calendar_basis_caption"] = (
                "전월 일평균 비용 0 · 증감률 산출 불가"
            )
        else:
            change = pct(total - prior, prior)
            result["layout_facts"]["month_change_caption"] = (
                "전월 대비 "
                + format_numeric_value(
                    change, fixed_decimals=2, show_positive_sign=True
                )
                + "%"
            )
            previous_year, previous_month_number = prior_month.split("-", 1)
            previous_days = cal.monthrange(
                int(previous_year), int(previous_month_number)
            )[1]
            current_daily_average = Decimal(total) / days_in_month
            previous_daily_average = Decimal(prior) / previous_days
            daily_average_change = (
                (current_daily_average - previous_daily_average)
                * 100
                / previous_daily_average
            )
            result["layout_facts"]["calendar_basis_caption"] = (
                "전월 대비 "
                + format_numeric_value(
                    daily_average_change,
                    fixed_decimals=2,
                    show_positive_sign=True,
                )
                + "%"
            )

        top_service = _cost_groups(current, "service", total)[0]
        service_share = format_numeric_value(top_service["share"], fixed_decimals=1)
        service_focus = f"{top_service['label']}가 {service_share}%를 차지하여 우선 비용 검토 대상입니다."
        if not has_earlier_observation:
            close_rule_caption = (
                "첫 관측 월이므로 전월 증감은 계산하지 않습니다. "
                "이후 월 결산의 비교 기준으로 사용합니다. " + service_focus
            )
        elif prior is None:
            close_rule_caption = (
                "직전 월 자료가 없어 전월 증감은 계산하지 않습니다. "
                "이후 월 결산의 비교 기준으로 사용합니다. " + service_focus
            )
        elif prior == 0:
            close_rule_caption = (
                "전월 비용이 0이므로 총비용 증감률을 계산하지 않습니다. "
                "일평균 비용도 전월 값이 0이어서 증감률을 계산하지 않습니다. "
                + service_focus
            )
        else:
            previous_year, previous_month_number = prior_month.split("-", 1)
            previous_days = cal.monthrange(
                int(previous_year), int(previous_month_number)
            )[1]
            total_change = Decimal(total - prior) * 100 / Decimal(prior)
            current_daily_average = Decimal(total) / days_in_month
            previous_daily_average = Decimal(prior) / previous_days
            daily_average_change = (
                (current_daily_average - previous_daily_average)
                * 100
                / previous_daily_average
            )
            total_change_text = format_numeric_value(
                total_change, fixed_decimals=2, show_positive_sign=True
            )
            daily_average_change_text = format_numeric_value(
                daily_average_change, fixed_decimals=2, show_positive_sign=True
            )
            close_rule_caption = (
                f"총비용 {total_change_text}%, 일평균 {daily_average_change_text}%. "
                "월별 일수 차이를 고려해 일평균을 함께 평가해야 합니다. "
                + service_focus
            )
        result["layout_facts"]["close_rule_caption"] = close_rule_caption

    if template_id == "D11-01":
        from .finops_comparison import service_comparison

        comparison = service_comparison(raw, month)
        for display_table in extra:
            if display_table["id"] == "finops-service-daily":
                for row in display_table["rows"]:
                    row["color_state"] = row["label"]

        def comparison_color_state(row):
            delta = Decimal(str(row["delta"]))
            return "positive" if delta > 0 else "negative" if delta < 0 else "zero"

        comparison_rows = [
            {**row, "color_state": comparison_color_state(row)}
            for row in comparison["rows"]
        ]
        result["layout_facts"].update(
            finops_service_comparison_available=comparison["available"],
            finops_service_previous_period=comparison["previous_period"],
            finops_service_labels={
                "title": "서비스별 전월 순증감"
                if comparison["available"]
                else "서비스별 일평균 비용",
                "caption": (
                    f"전월 {comparison['previous_period']} · 당월 {month}"
                    if comparison["available"]
                    else "첫 관측 월 · 전월 비교 자료 없음"
                ),
            },
        )
        result["sections"].append(
            section(
                "finops-service-comparison",
                "서비스별 직전 달력월 비교 근거",
                tables=[
                    table(
                        "finops-service-changes",
                        "서비스별 전월 순증감",
                        [
                            ("label", "서비스"),
                            ("previous", "전월 비용"),
                            ("current", "당월 비용"),
                            ("delta", "순증감"),
                        ],
                        comparison_rows,
                        source,
                        "직전 달력월 자료가 있을 때만 집계. 미관측월을 비용 0인 월로 간주하지 않습니다.",
                    )
                ],
            )
        )

    if template_id == "D11-02":
        from .finops_variants import build_variant_facts

        variant = build_variant_facts(raw, detection, month)
        result["layout_facts"]["finops_variant"] = variant
        if variant["form_variant"]:
            result["form_variant"] = variant["form_variant"]
        investigation_tables = []
        for item in variant["tables"]:
            columns = (
                [(key, key) for key in item["rows"][0]]
                if item["rows"]
                else [("label", "항목")]
            )
            investigation_tables.append(
                table(item["id"], "후보일 원장 기여도", columns, item["rows"], source)
            )
        result["sections"].append(
            section(
                "finops-investigations",
                "후보일 상세 조사 근거",
                tables=investigation_tables,
            )
        )
        if variant["requires_additional_pages"]:
            result["warnings"].append(variant["notice"])
    return result


def build(
    template_id: str, tables: dict, scope: dict, *, finops_version: int = 1
) -> dict:
    if template_id in {"D10-01", "D10-02", "D10-03", "D10-04"}:
        return _audit(template_id, tables, scope)
    if template_id in {"D11-01", "D11-02", "D11-03"}:
        from .finops_precision import precision_mode

        with precision_mode(finops_version):
            return _finops(template_id, tables, scope)
    raise ValueError("지원하지 않는 감사/FinOps 양식입니다.")
