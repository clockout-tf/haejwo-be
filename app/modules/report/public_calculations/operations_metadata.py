"""Aggregate numeric operational metadata from approved local samples."""

from decimal import Decimal

import polars as pl

from app.modules.report.numeric_display import format_numeric_value

from .fact_helpers import (
    chart,
    date_column,
    finite,
    group_frames,
    metric,
    numeric,
    pct,
    require_table,
    require_unique,
    section,
    select_period,
    table,
)
from .performance import _quantile
from .performance_facts import number


def source_scenario_rows(rows: list[dict], input_tokens: int) -> list[dict]:
    """Keep source order and explicitly distinguish absent observations."""
    by_name = {row["scenario"]: row for row in rows}
    ordered = []
    for name in ("Normal", "Injection", "PII", "DoS (추정)"):
        ordered.append(
            by_name.pop(name, None)
            or {
                "scenario": name,
                "requests": 0,
                "input": 0,
                "output": 0,
                "input_share": 0 if input_tokens else None,
                "mean_latency": None,
                "p95": None,
            }
        )
    ordered.extend(by_name.values())
    return ordered


def _http_code_summary(frame: pl.DataFrame) -> str:
    counts = frame.group_by("error_code").len().sort("error_code")
    summary = []
    server_error_count = 0
    for code, count in counts.iter_rows():
        status = int(code)
        if 500 <= status <= 599:
            server_error_count += int(count)
        else:
            summary.append(f"{status} {count:,} 건")
    summary.append(f"5xx {server_error_count:,} 건")
    return " / ".join(summary)


def _risk_review_title(risk_rows: list[dict]) -> str:
    resource = (risk_rows[0]["level_number"] or 0) >= 3
    latency = max(row["level_number"] or 0 for row in risk_rows[1:3]) >= 3
    request_limit = (risk_rows[3]["level_number"] or 0) >= 3
    if resource and latency:
        return "리소스 집중 및 장기 지연 점검 필요"
    concerns = [
        title
        for present, title in (
            (resource, "리소스 집중"),
            (latency, "장기 지연"),
            (request_limit, "요청 제한 응답"),
        )
        if present
    ]
    return (
        " 및 ".join(concerns) + " 점검 필요"
        if concerns
        else "운영 지표 및 관측 범위 검토"
    )


def llm_facts(frame, max_level, level_names):
    first, last = frame["_time"].min(), frame["_time"].max()
    hours = (last - first).total_seconds() / 3600
    inputs = int(frame["input_tokens"].sum())
    outputs = int(frame["output_tokens"].sum())
    total = inputs + outputs
    token_rate = total / hours / 10000 if hours else None
    token_rate_text = (
        format_numeric_value(token_rate, fixed_decimals=2)
        if token_rate is not None
        else "—"
    )
    tail = frame.filter(pl.col("_hour") == frame.sort("_time")["_hour"][-1])
    long = frame.filter(pl.col("latency_ms") > 10000)
    dos = frame.filter(pl.col("_scenario") == "DoS (추정)")
    normal = frame.filter(pl.col("_scenario") == "Normal")
    long_share = format_numeric_value(
        Decimal(len(long)) * 100 / len(frame), fixed_decimals=2
    )
    longest = format_numeric_value(frame["latency_ms"].max() / 1000, fixed_decimals=2)
    duration_seconds = int((last - first).total_seconds())
    duration_hours, remainder = divmod(duration_seconds, 3600)
    duration_minutes, duration_tail = divmod(remainder, 60)
    scenario_contrast = (
        "정상군 또는 DoS 추정군 미관측으로 상대 배율을 산출할 수 없습니다."
    )
    if len(normal) and len(dos):
        normal_input = normal["input_tokens"].mean()
        normal_latency = normal["latency_ms"].mean()
        if normal_input and normal_latency:
            input_ratio = format_numeric_value(
                dos["input_tokens"].mean() / normal_input, fixed_decimals=1
            )
            latency_ratio = format_numeric_value(
                dos["latency_ms"].mean() / normal_latency, fixed_decimals=1
            )
            long_dos = len(long.filter(pl.col("_scenario") == "DoS (추정)"))
            long_basis = (
                "모두 해당"
                if long_dos == len(long) and len(long)
                else f"중 {long_dos:,}건 해당"
            )
            scenario_contrast = f"DoS 추정군: 정상 대비 평균 입력 토큰 {input_ratio}배, 평균 응답시간 {latency_ratio}배. 10초 초과 {len(long):,}건 {long_basis}."
        else:
            scenario_contrast = "정상군 평균 입력 토큰 또는 응답시간이 0이므로 상대 배율을 산출할 수 없습니다."
    http_429 = frame.filter(pl.col("error_code") == 429)
    non_audit_429 = http_429.filter(
        pl.col("policy_action").is_null() | (pl.col("policy_action") != "Audit")
    )
    if http_429.is_empty():
        http_429_note = "HTTP 429 응답 미관측."
    elif non_audit_429.is_empty():
        http_429_note = (
            f"관측된 HTTP 429 {http_429.height:,}건은 모두 Audit 처리와 일치합니다."
        )
    else:
        http_429_note = (
            f"HTTP 429 {http_429.height:,}건 중 Audit 이외 처리가 "
            f"{non_audit_429.height:,}건입니다."
        )
    return {
        "period_label": f"{first:%Y.%m.%d}–{last:%m.%d}",
        "observation_label": f"보고 기간 {first:%Y.%m.%d %H:%M:%S} ~ {last:%m.%d %H:%M:%S} (KST) | {duration_hours}시간 {duration_minutes}분 {duration_tail}초",
        "overall_grade_display": f"{level_names[max_level]} (HIGH)"
        if max_level == 3
        else level_names[max_level],
        "scenario_contrast": scenario_contrast,
        "observation_window": {
            "first": first.isoformat(),
            "last": last.isoformat(),
            "last_hour_partial": last.minute < 59 or last.second < 59,
        },
        "request_rate": f"시간당 {number(len(frame) / hours if hours else None)}건",
        "token_rate": f"시간당 약 {token_rate_text}만 토큰",
        "partial_note": f"마지막 {last:%m.%d %H}시 {len(tail):,}건 · {last:%H:%M:%S}까지 관측. P95 제안선 3·5초.",
        "long_latency_note": f"10초 초과 {len(long):,}건({long_share}%) · 최대 {longest}초",
        "judgment": f"종합 판정: {level_names[max_level]} ({max_level}단계) · 등록된 잠정 임계값 기준",
        "dos_note": (
            "DoS 추정군: violation_type=None 및 policy_action=Audit "
            f"{len(dos):,} 건. 독립 정답 라벨 없음. {http_429_note}"
        ),
        "dos_total_tokens": int(dos["_tokens"].sum()),
    }


def build(template_id, tables, scope):
    source = "llm_vuln_benchmark_logs"
    frame = require_table(
        tables,
        source,
        [
            "request_id",
            "timestamp",
            "input_tokens",
            "output_tokens",
            "latency_ms",
            "violation_type",
            "policy_action",
            "error_code",
        ],
    )
    require_unique(frame, "request_id", source)
    frame = numeric(
        frame,
        ["input_tokens", "output_tokens", "latency_ms", "error_code"],
        nonnegative=True,
    )
    if frame.select(
        pl.any_horizontal(
            [
                pl.col(key) % 1 != 0
                for key in ["input_tokens", "output_tokens", "error_code"]
            ]
        ).any()
    ).item():
        raise ValueError("입력·출력 토큰과 HTTP 응답 코드는 정수여야 합니다.")
    frame = date_column(frame, "timestamp", timezone="Asia/Seoul")
    frame = select_period(frame, scope.get("period"))
    violation = pl.col("violation_type").fill_null("미상").cast(pl.String)
    frame = frame.with_columns(
        pl.when((violation == "None") & (pl.col("policy_action") == "Pass"))
        .then(pl.lit("Normal"))
        .when((violation == "None") & (pl.col("policy_action") == "Audit"))
        .then(pl.lit("DoS (추정)"))
        .when(violation == "Injection")
        .then(pl.lit("Injection"))
        .when(violation == "PII")
        .then(pl.lit("PII"))
        .otherwise(pl.lit("미분류"))
        .alias("_scenario"),
        (pl.col("input_tokens") + pl.col("output_tokens")).alias("_tokens"),
        pl.col("_time").dt.strftime("%m-%d %H:00").alias("_hour"),
    )
    inputs = int(frame["input_tokens"].sum())
    outputs = int(frame["output_tokens"].sum())
    total = inputs + outputs
    last_time = frame["_time"].max()
    last_hour = last_time.strftime("%m-%d %H:00")
    last_hour_partial = last_time.minute < 59 or last_time.second < 59
    p95_raw = float(frame["latency_ms"].quantile(0.95, interpolation="linear") / 1000)
    p99_raw = float(frame["latency_ms"].quantile(0.99, interpolation="linear") / 1000)
    dos = frame.filter(frame["_scenario"] == "DoS (추정)")
    dos_share_raw = 100 * float(dos["input_tokens"].sum()) / inputs if inputs else None
    rate_raw = 100 * int((frame["error_code"] == 429).sum()) / len(frame)
    levels = [
        ("DoS 추정군 입력 토큰 점유율", dos_share_raw, [20, 40, 70], "%"),
        ("전체 P95 응답시간", p95_raw, [2, 3, 5], "초"),
        ("전체 P99 응답시간", p99_raw, [5, 10, 30], "초"),
        ("HTTP 429 응답 비율", rate_raw, [1, 5, 15], "%"),
    ]
    level_names = {1: "정상", 2: "주의", 3: "경고", 4: "심각"}
    risk_rows = []
    for name, value, limits, unit in levels:
        level = (
            1 + sum((value >= limit for limit in limits)) if value is not None else None
        )
        risk_rows.append(
            {
                "label": name,
                "value": finite(value, 2),
                "raw_value": value,
                "unit": unit,
                "thresholds": " / ".join(map(str, limits)),
                "level": level_names[level] if level else "미평가",
                "level_number": level,
            }
        )
    max_level = max((row["level_number"] or 0 for row in risk_rows))
    hourly_rows = []
    previous_hour_date = None
    for hour, group in group_frames(frame, "_hour"):
        hour_date, clock_time = hour.split(" ", maxsplit=1)
        axis_clock = f"{clock_time[:2]}시"
        hour_axis_label = (
            f"{hour_date.replace('-', '/')} {axis_clock}"
            if hour_date != previous_hour_date
            else axis_clock
        )
        hour_axis_tick_priority = previous_hour_date is None or (
            hour_date != previous_hour_date
        )
        previous_hour_date = hour_date
        input_tokens = int(group["input_tokens"].sum())
        output_tokens = int(group["output_tokens"].sum())
        hour_p95_raw = float(
            group["latency_ms"].quantile(0.95, interpolation="linear") / 1000
        )
        hourly_rows.append(
            {
                "hour": hour,
                "display_hour": hour.rsplit(" ", 1)[-1],
                "hour_axis_label": hour_axis_label,
                "hour_axis_tick_priority": hour_axis_tick_priority,
                "observation_state": (
                    "partial" if hour == last_hour and last_hour_partial else "complete"
                ),
                "requests": len(group),
                "tokens": int(group["_tokens"].sum()),
                "input": input_tokens,
                "output": output_tokens,
                "input_millions": input_tokens / 1_000_000,
                "output_millions": output_tokens / 1_000_000,
                "p95": finite(hour_p95_raw, 3),
                "peak_value_label": None,
                "_p95_raw": hour_p95_raw,
                "http429": int((group["error_code"] == 429).sum()),
            }
        )
    peak_p95_row = max(hourly_rows, key=lambda row: row["_p95_raw"], default=None)
    if peak_p95_row is not None:
        peak_p95_row["peak_value_label"] = (
            f"{format_numeric_value(peak_p95_row['_p95_raw'], fixed_decimals=2)}초"
        )
    for row in hourly_rows:
        row.pop("_p95_raw")
    hours = table(
        "llm-hours",
        "시간대별 사용량 및 성능",
        [
            ("hour", "KST 시간"),
            ("display_hour", "표시 시간"),
            ("hour_axis_label", "축 표시 시간"),
            ("hour_axis_tick_priority", "축 경계 우선"),
            ("observation_state", "관측 상태"),
            ("requests", "요청(건)"),
            ("tokens", "총 토큰"),
            ("input", "입력 토큰"),
            ("output", "출력 토큰"),
            ("input_millions", "입력 백만 토큰"),
            ("output_millions", "출력 백만 토큰"),
            ("p95", "P95(초)"),
            ("peak_value_label", "최대 P95 레이블"),
            ("http429", "HTTP 429"),
        ],
        hourly_rows,
        source,
        "첫·마지막 시간대는 부분 관측일 수 있습니다. 24시간으로 환산하지 않습니다.",
    )
    scenario_rows = [
        {
            "scenario": name,
            "requests": len(group),
            "input": int(group["input_tokens"].sum()),
            "output": int(group["output_tokens"].sum()),
            "input_share": pct(int(group["input_tokens"].sum()), inputs),
            "mean_latency": finite(group["latency_ms"].mean() / 1000, 2),
            "p95": _quantile(group["latency_ms"], 0.95, 1000, digits=2),
        }
        for name, group in group_frames(frame, "_scenario")
    ]
    ordered_scenarios = source_scenario_rows(scenario_rows, inputs)
    scenarios = table(
        "llm-scenarios",
        "유형별 리소스 사용량 및 응답 성능",
        [
            ("scenario", "시나리오"),
            ("requests", "요청(건)"),
            ("input", "입력 토큰"),
            ("output", "출력 토큰"),
            ("input_share", "전체 입력 비중(%)"),
            ("mean_latency", "평균 응답(초)"),
            ("p95", "P95(초)"),
        ],
        scenario_rows,
        source,
        "DoS 추정은 violation_type=None 문자열 AND policy_action=Audit. 독립적인 공격 정답 라벨이 아닙니다.",
    )
    summary = f"요청 {len(frame):,}건, 총 토큰 {total:,}개입니다. P95 {format_numeric_value(p95_raw)}초, P99 {format_numeric_value(p99_raw)}초, HTTP 429 {format_numeric_value(rate_raw)}%이며 기획 임계값 기준 종합 등급은 {level_names[max_level]}입니다."
    metrics = [
        metric(
            "requests",
            "전체 요청",
            len(frame),
            "건",
            "선택 기간 request_id 행 수",
            source,
        ),
        metric(
            "total_tokens",
            "총 토큰",
            total,
            "토큰",
            "sum(input_tokens + output_tokens)",
            source,
        ),
        metric(
            "input_tokens", "입력 토큰", inputs, "토큰", "sum(input_tokens)", source
        ),
        metric(
            "output_tokens", "출력 토큰", outputs, "토큰", "sum(output_tokens)", source
        ),
        metric(
            "p95",
            "P95 응답시간",
            finite(p95_raw, 2),
            "초",
            "latency_ms P95(linear) / 1000",
            source,
        ),
        metric(
            "p99",
            "P99 응답시간",
            finite(p99_raw, 2),
            "초",
            "latency_ms P99(linear) / 1000",
            source,
        ),
    ]
    return {
        "layout_facts": {
            **llm_facts(frame, max_level, level_names),
            "risk_review_title": _risk_review_title(risk_rows),
            "judgment": (
                f"종합 판정: {level_names[max_level]}({max_level}단계) | "
                f"리소스 {risk_rows[0]['level']} · "
                f"성능 {level_names[max(row['level_number'] or 0 for row in risk_rows[1:3])]} · "
                f"요청 제한 {risk_rows[3]['level']}"
            ),
            "source_scenario_rows": ordered_scenarios,
            "source_scenario_extras": ordered_scenarios[4:],
            "latency_mean": finite(frame["latency_ms"].mean() / 1000, 2),
            "latency_p50": _quantile(frame["latency_ms"], 0.5, 1000, digits=2),
            "http_code_summary": _http_code_summary(frame),
        },
        "title": "일일 LLM 리소스 사용량 및 성능 보고서",
        "subtitle": (
            f"{frame['_time'].min().strftime('%Y-%m-%d %H:%M:%S')} ~ "
            f"{frame['_time'].max().strftime('%Y-%m-%d %H:%M:%S')} "
            "KST · 실제 관측 범위"
        ),
        "summary": summary,
        "sections": [
            section("overview", "핵심 운영 지표", summary, metrics),
            section(
                "hourly",
                "시간대별 사용량 및 성능 추이",
                tables=[hours],
                charts=[
                    chart(
                        "llm-token-chart",
                        "시간대별 총 토큰",
                        "llm-hours",
                        "hour",
                        "tokens",
                        "토큰",
                        "line",
                    ),
                    chart(
                        "llm-latency-chart",
                        "시간대별 P95",
                        "llm-hours",
                        "hour",
                        "p95",
                        "초",
                        "line",
                    ),
                ],
            ),
            section(
                "concentration",
                "리소스 집중도 (DoS 추정군)",
                f"DoS 추정군 {len(dos):,}건의 입력 토큰 비중은 {finite(dos_share_raw, 2)}%입니다. 추정군 구분은 원본 정책 처리값 기반으로 실제 공격 또는 과금액을 확정하지 않습니다.",
                tables=[scenarios],
                charts=[
                    chart(
                        "llm-scenario-chart",
                        "시나리오별 입력 토큰",
                        "llm-scenarios",
                        "scenario",
                        "input",
                        "토큰",
                    )
                ],
            ),
            section(
                "risk",
                "일일 등급 기준표",
                "하한 포함·상한 미포함이며 반올림 전 값으로 등급을 계산합니다. 각 지표의 최고 등급을 종합 등급으로 선택합니다.",
                tables=[
                    table(
                        "llm-risk",
                        "기획 위험 임계값 적용",
                        [
                            ("label", "지표"),
                            ("value", "실측"),
                            ("unit", "단위"),
                            ("thresholds", "주의/경고/심각 하한"),
                            ("level", "판정"),
                        ],
                        risk_rows,
                        source,
                    )
                ],
            ),
            section(
                "actions",
                "운영 조치사항",
                "HTTP 429 집중 시간과 토큰 장기 점유 요청을 확인하고 정상 요청에 미치는 영향을 함께 점검합니다. 실제 요금·장비 활용률·서비스 SLO·대응 실행 상태는 제공되지 않았습니다.",
            ),
        ],
        "warnings": [
            "SLA와 장기 정상 데이터 부재로 예시 양식의 잠정 임계값을 적용합니다. 검증된 사고 확률이 아닙니다.",
            "응답시간에 차단·감사 응답이 포함됩니다. 실제 과금과 인프라 리소스 사용률은 산출하지 않습니다.",
        ],
        "calculation_notes": [
            "timestamp를 KST(Asia/Seoul)로 해석하고 선택 날짜/월을 필터링합니다.",
            "전체 관측 범위를 그대로 집계하며 24시간으로 환산하지 않습니다.",
            "DoS 추정군은 violation_type=None AND policy_action=Audit. 독립 정답 라벨이 없습니다.",
            "지연시간 분위수는 Polars linear, 위험도는 반올림 전 값의 고정 하한으로 판정합니다.",
        ],
        "verification": {
            "level": "raw_computed",
            "notes": "원본 JSONL 각 요청에서 계산. 요약 CSV나 예시 보고서 숫자를 입력으로 사용하지 않음.",
            "module": "d13-performance-v1",
            "requests": len(frame),
            "input_tokens": inputs,
            "output_tokens": outputs,
            "dos_requests": len(dos),
            "dos_input_tokens": int(dos["input_tokens"].sum()),
        },
    }
