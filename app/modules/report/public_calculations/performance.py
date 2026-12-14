"""Server and GPU benchmark calculations from the verified handoff definitions."""

import math
import re
from decimal import Decimal
from pathlib import PurePosixPath
from statistics import median

import polars as pl

from ..numeric_display import format_numeric_value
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
    unique_count,
)
from .performance_facts import report_window_facts, server_facts, vllm_facts


def _quantile(values, q, scale=1, digits=3):
    return (
        finite(values.quantile(q, interpolation="linear") / scale, digits)
        if len(values)
        else None
    )


def _verified_join(left, right, key, right_name):
    require_unique(right, key, right_name)
    if not left[key].is_in(right[key].implode()).fill_null(False).all():
        count = int((~left[key].is_in(right[key].implode()).fill_null(False)).sum())
        raise ValueError(
            f"{right_name}에서 {key} {count:,}건의 연결 자료를 찾을 수 없습니다."
        )
    return left.join(
        right, on=key, how="left", validate="m:1", suffix="_meta", maintain_order="left"
    )


def _formatted_group_quantile(
    group, column, quantile, *, scale=1, decimals=2, thousands_separator=False
):
    values = group[column].drop_nulls()
    raw_value = (
        values.quantile(quantile, interpolation="linear") if len(values) else None
    )
    if raw_value is None or not math.isfinite(float(raw_value)):
        return None
    value = Decimal(str(raw_value)) / Decimal(str(scale))
    return format_numeric_value(
        value,
        fixed_decimals=decimals,
        thousands_separator=thousands_separator,
    )


def gpu_benchmark_report(template_id, tables, scope):
    source = "vllm_serving_benchmark + vllm_serving_labels (request_id)"
    frame = require_table(
        tables,
        "vllm_serving_benchmark",
        [
            "request_id",
            "timestamp",
            "input_tokens",
            "output_tokens",
            "latency_ms",
            "throughput_rps",
            "gpu_util",
            "vram_used",
            "error_code",
        ],
    )
    labels = require_table(
        tables, "vllm_serving_labels", ["request_id", "scenario_type"]
    )
    require_unique(frame, "request_id", "vllm_serving_benchmark")
    frame = _verified_join(frame, labels, "request_id", "vllm_serving_labels")
    frame = numeric(
        frame,
        [
            "input_tokens",
            "output_tokens",
            "latency_ms",
            "throughput_rps",
            "gpu_util",
            "vram_used",
        ],
        nonnegative=True,
    )
    if (frame["gpu_util"] > 100).any():
        raise ValueError("gpu_util의 0~100 범위를 확인하세요.")
    if (
        not frame["scenario_type"]
        .is_in(["normal", "oom", "timeout", "service_unavailable", "gpu_throttle"])
        .fill_null(False)
        .all()
    ):
        raise ValueError("vllm_serving_labels의 알 수 없는 scenario_type을 확인하세요.")
    frame = date_column(frame, "timestamp")
    frame = select_period(frame, scope.get("period"))
    frame = frame.with_columns(
        pl.col("_time").dt.strftime("%m-%d %H:00").alias("_hour"),
        (pl.col("scenario_type") != "normal").alias("_abnormal"),
    )
    normal = frame.filter(~frame["_abnormal"]).clone()
    errors = frame["error_code"].cast(pl.String) != "200"
    p95 = _quantile(frame["latency_ms"], 0.95, 1000)
    normal_p95 = _quantile(normal["latency_ms"], 0.95, 1000)
    names = {
        "normal": "정상",
        "oom": "OOM",
        "timeout": "Timeout",
        "service_unavailable": "Service Unavailable",
        "gpu_throttle": "GPU Throttle",
    }
    scenarios = []
    for name, group in group_frames(frame, "scenario_type"):
        scenarios.append(
            {
                "scenario": names[name],
                "count": len(group),
                "all_share": pct(len(group), len(frame), 1),
                "abnormal_share": pct(len(group), int(frame["_abnormal"].sum()), 1)
                if name != "normal"
                else None,
                "latency_p95": _quantile(group["latency_ms"], 0.95, 1000),
                "gpu_p50": _quantile(group["gpu_util"], 0.5, digits=1),
                "vram_p50": _quantile(group["vram_used"], 0.5, digits=2),
                "rps_p50": _quantile(group["throughput_rps"], 0.5, digits=2),
            }
        )
    scenarios.sort(key=lambda x: (-x["count"], x["scenario"]))
    breakdown = table(
        "vllm-scenarios",
        "시나리오별 관측 지표",
        [
            ("scenario", "라벨"),
            ("count", "요청(건)"),
            ("all_share", "전체 비율(%)"),
            ("abnormal_share", "이상 내 비율(%)"),
            ("latency_p95", "지연 P95(초)"),
            ("gpu_p50", "GPU P50(%)"),
            ("vram_p50", "VRAM P50(원본단위)"),
            ("rps_p50", "처리량 P50(RPS)"),
        ],
        scenarios,
        source,
        "VRAM의 실제 단위와 총용량은 제공되지 않았습니다.",
    )
    bin_labels = ["≤256", "257–512", "513–1,024", "1,025–2,048", "≥2,049"]
    normal = normal.with_columns(
        pl.when(pl.col("input_tokens") <= 256)
        .then(pl.lit(bin_labels[0]))
        .when(pl.col("input_tokens") <= 512)
        .then(pl.lit(bin_labels[1]))
        .when(pl.col("input_tokens") <= 1024)
        .then(pl.lit(bin_labels[2]))
        .when(pl.col("input_tokens") <= 2048)
        .then(pl.lit(bin_labels[3]))
        .otherwise(pl.lit(bin_labels[4]))
        .alias("_bin")
    )
    thresholds = normal.group_by("_bin").agg(
        pl.col("latency_ms").quantile(0.95, interpolation="linear").alias("_threshold")
    )
    normal = normal.join(
        thresholds, on="_bin", how="left", validate="m:1", maintain_order="left"
    ).with_columns(
        (pl.col("latency_ms") > pl.col("_threshold")).alias("_adjusted_exceeds")
    )
    hourly_rows = []
    for hour, group in group_frames(frame, "_hour"):
        norm = normal.filter(normal["_hour"] == hour)
        hourly_rows.append(
            {
                "hour": hour,
                "count": len(group),
                "gpu_p50": _quantile(group["gpu_util"], 0.5, digits=1),
                "latency_p95": _quantile(group["latency_ms"], 0.95, 1000),
                "normal_count": len(norm),
                "normal_input_p50": _quantile(norm["input_tokens"], 0.5, digits=1),
                "adjusted_exceed_rate": pct(
                    int(norm["_adjusted_exceeds"].sum()), len(norm), 1
                ),
            }
        )
    if template_id == "D07-02":
        last = frame["_time"].max()
        last_hour = last.strftime("%m-%d %H:00")
        last_hour_partial = last.minute < 59 or last.second < 59
        for row in hourly_rows:
            is_partial_hour = row["hour"] == last_hour and last_hour_partial
            display_hour = row["hour"].rsplit(" ", 1)[-1].split(":", 1)[0]
            if is_partial_hour:
                display_hour += "*"
            row["display_hour"] = display_hour
            row["observation_state"] = "partial" if is_partial_hour else "complete"
    hourly_columns = [
        ("hour", "시간(원본 시간대)"),
        ("count", "요청(건)"),
        ("gpu_p50", "GPU P50(%)"),
        ("latency_p95", "전체 P95(초)"),
        ("normal_count", "정상(건)"),
        ("normal_input_p50", "정상 입력 P50(토큰)"),
        ("adjusted_exceed_rate", "정상 토큰보정 초과율(%)"),
    ]
    if template_id == "D07-02":
        hourly_columns.insert(1, ("display_hour", "표시 시간"))
    hourly = table(
        "vllm-hours",
        "시간대별 부하 신호",
        hourly_columns,
        hourly_rows,
        source,
        "토큰보정 초과율은 정상 입력토큰 구간별 동일 표본 P95를 초과한 정상 요청 / 해당 시간 정상 요청. 독립 검증값이 아닙니다.",
    )
    window_facts = report_window_facts(frame, scope)
    coverage = window_facts["coverage_percent"]
    coverage_label = f"{coverage:.1f}%" if coverage is not None else "산출 불가"
    summary = f"관측 요청 {len(frame):,}건 중 이상 라벨 {int(frame['_abnormal'].sum()):,}건({pct(int(frame['_abnormal'].sum()), len(frame), 1)}%), 명시 오류 {int(errors.sum()):,}건입니다. 전체 지연 P95는 {p95}초입니다."
    base_metrics = [
        metric(
            "requests",
            "전체 요청",
            len(frame),
            "건",
            "선택 범위 request_id 행 수",
            source,
        ),
        metric(
            "abnormal_rate",
            "이상 요청 비율",
            pct(int(frame["_abnormal"].sum()), len(frame), 1),
            "%",
            "scenario_type != normal / 전체 요청 × 100",
            source,
        ),
        metric(
            "explicit_error_rate",
            "명시 오류 응답",
            pct(int(errors.sum()), len(frame), 1),
            "%",
            "error_code != 200 / 전체 요청 × 100",
            source,
        ),
        metric(
            "latency_p95",
            "전체 지연 P95",
            p95,
            "초",
            "latency_ms 95백분위수(linear) / 1000",
            source,
        ),
    ]
    token_rows = [
        {
            "bin": label,
            "count": len(group),
            "latency_p95": _quantile(group["latency_ms"], 0.95, 1000),
        }
        for label in bin_labels
        for group in [normal.filter(pl.col("_bin") == label)]
        if len(group)
    ]
    display_facts = vllm_facts(frame, normal, hourly_rows, token_rows)
    display_facts["coverage_note"] = window_facts["coverage_note"]
    if template_id == "D07-01":
        abnormalities = [row for row in scenarios if row["scenario"] != "정상"]
        scenario_groups = {
            names[scenario_type]: group
            for scenario_type, group in group_frames(frame, "scenario_type")
        }
        actions_by_scenario = {
            "OOM": "메모리·KV Cache·동시 요청 확인 후 제한/분산 검토",
            "Timeout": "대기열·TTFT 점검, 동시성/유입 제어 검토",
            "Service Unavailable": "Pod·Readiness·Endpoint 점검 및 복구",
            "GPU Throttle": "온도·전력·클럭 확인 후 원인별 조치",
        }

        def source_basis(row):
            scenario = row["scenario"]
            group = scenario_groups[scenario]
            if scenario == "OOM":
                value = _formatted_group_quantile(
                    group,
                    "vram_used",
                    0.5,
                    decimals=0,
                    thousands_separator=True,
                )
                return f"VRAM P50 {value if value is not None else '미측정'}*"
            if scenario == "Timeout":
                value = _formatted_group_quantile(
                    group, "latency_ms", 0.95, scale=1000, decimals=2
                )
                return f"지연 P95 {value if value is not None else '미측정'}초"
            if scenario == "Service Unavailable":
                value = _formatted_group_quantile(
                    group,
                    "throughput_rps",
                    0.5,
                    decimals=2,
                )
                count = format_numeric_value(
                    len(group), fixed_decimals=0, thousands_separator=True
                )
                return (
                    f"{count}건 / 처리량 P50 "
                    f"{value if value is not None else '미측정'} RPS"
                )
            if scenario == "GPU Throttle":
                value = _formatted_group_quantile(
                    group, "gpu_util", 0.5, decimals=1
                )
                return f"GPU P50 {value if value is not None else '미측정'}%"
            return f"{row['count']}건 / 지연 P95 {row['latency_p95']}초"

        priority = table(
            "incident-priority",
            "장애 감소 우선순위",
            [
                ("scenario", "시나리오"),
                ("count", "요청(건)"),
                ("abnormal_share", "이상 내 비율(%)"),
                ("all_share", "전체 대비(%)"),
            ],
            abnormalities,
            source,
        )
        actions = []
        for row in abnormalities:
            scenario = row["scenario"]
            actions.append(
                {
                    "scenario": scenario,
                    "basis": f"{row['count']}건 / 지연 P95 {row['latency_p95']}초",
                    "action": {
                        "OOM": "메모리·KV Cache·동시 요청을 점검",
                        "Timeout": "대기열·TTFT·유입 제한 정책 점검",
                        "Service Unavailable": "정상 replica·readiness·라우팅 점검",
                        "GPU Throttle": "장비별 클럭·온도·전력 제한 확인",
                    }[scenario],
                    "source_basis": source_basis(row),
                    "source_action": actions_by_scenario[scenario],
                    "status": "검토 제안 · 실행 미확인",
                }
            )
        sections = [
            section(
                "overview",
                "장애 감소 우선순위",
                summary,
                base_metrics,
                [priority],
                [
                    chart(
                        "incident-chart",
                        "이상 시나리오별 요청",
                        "incident-priority",
                        "scenario",
                        "count",
                        "건",
                    )
                ],
            ),
            section(
                "actions",
                "다음 근무조 실행 계획",
                "우선순위는 관측 라벨 빈도와 명시 오류를 바탕으로 한 검토 제안입니다. 장애 원인과 조치 효과는 확인되지 않았습니다.",
                tables=[
                    table(
                        "incident-actions",
                        "관측 근거와 실행 검토",
                        [
                            ("scenario", "유형"),
                            ("basis", "현재 기준"),
                            ("action", "확인 사항"),
                            ("status", "상태"),
                        ],
                        actions,
                        source,
                    )
                ],
            ),
            section(
                "details",
                "성능 및 관측 범위",
                f"실제 관측은 {frame['_time'].min()} ~ {frame['_time'].max()}. 보고 구간 대비 관측 간격 {coverage_label}. 이 비율은 가동률이 아닙니다.",
                tables=[breakdown, hourly],
                charts=[
                    chart(
                        "incident-hours",
                        "시간대별 요청",
                        "vllm-hours",
                        "hour",
                        "count",
                        "건",
                        "line",
                    )
                ],
            ),
        ]
        title = "12시간 장애 관리 보고서"
    else:
        high = frame.filter(frame["gpu_util"] >= 90)
        token_rows = [
            {
                "bin": label,
                "count": len(group),
                "latency_p95": _quantile(group["latency_ms"], 0.95, 1000),
            }
            for label in bin_labels
            for group in [normal.filter(pl.col("_bin") == label)]
            if len(group)
        ]
        token_table = table(
            "token-reference",
            "정상 요청의 입력 규모별 지연 기준",
            [
                ("bin", "입력 토큰"),
                ("count", "정상 표본(건)"),
                ("latency_p95", "P95(초)"),
            ],
            token_rows,
            source,
            "정상 라벨 표본에서 계산한 참조선으로 운영 SLO가 아닙니다.",
        )
        correlation = []
        for a, b in [
            ("input_tokens", "latency_ms"),
            ("gpu_util", "vram_used"),
            ("latency_ms", "throughput_rps"),
            ("gpu_util", "latency_ms"),
        ]:
            correlation.append(
                {
                    "pair": f"{a} ↔ {b}",
                    "all": finite(frame.select(pl.corr(a, b)).item(), 3),
                    "normal": finite(normal.select(pl.corr(a, b)).item(), 3)
                    if len(normal) > 1
                    else None,
                }
            )
        correlation_table = table(
            "correlations",
            "전체 vs 정상 상관관계",
            [("pair", "변수"), ("all", "전체 Pearson r"), ("normal", "정상 Pearson r")],
            correlation,
            source,
            "요청 행 기준 상관이며 장비 증설에 관한 인과 추론이 아닙니다.",
        )
        cap_metrics = [
            metric(
                "gpu_p50",
                "GPU 사용률 P50",
                _quantile(frame["gpu_util"], 0.5, digits=1),
                "%",
                "요청 행 gpu_util 중앙값",
                source,
            ),
            metric(
                "gpu_high_abnormal",
                "GPU 90% 이상 요청의 이상률",
                pct(int(high["_abnormal"].sum()), len(high), 1),
                "%",
                "gpu_util>=90 중 이상 라벨 / gpu_util>=90 요청 × 100",
                source,
            ),
            metric(
                "normal_p95",
                "정상 요청 P95",
                normal_p95,
                "초",
                "normal 라벨 latency_ms P95 / 1000",
                source,
            ),
        ]
        sections = [
            section(
                "load",
                "시간대별 부하 신호",
                summary,
                cap_metrics,
                [hourly],
                [
                    chart(
                        "capacity-counts",
                        "기록 요청 수",
                        "vllm-hours",
                        "hour",
                        "count",
                        "건",
                        "line",
                    ),
                    chart(
                        "capacity-gpu",
                        "GPU 사용률 P50",
                        "vllm-hours",
                        "hour",
                        "gpu_p50",
                        "%",
                        "line",
                    ),
                ],
            ),
            section(
                "gate",
                "증설 의사결정 게이트",
                "장비별 GPU UUID·총 VRAM·포화 지속시간·대기열·목표 수요가 없어 증설 여부와 대수는 산출할 수 없습니다. 본문 수치는 요청 행 기준 탐색 지표입니다.",
            ),
            section("correlation", "전체 vs 정상 상관관계", tables=[correlation_table]),
            section(
                "reference",
                "정상 요청의 입력 규모별 지연 기준",
                tables=[token_table],
                charts=[
                    chart(
                        "token-chart",
                        "입력 규모별 정상 P95",
                        "token-reference",
                        "bin",
                        "latency_p95",
                        "초",
                    )
                ],
            ),
            section(
                "next",
                "증설 결정을 위해 추가 확인할 데이터",
                "GPU UUID, 총 VRAM, 클럭·온도·전력, 대기열, KV Cache, TTFT, 모델, 정상 replica 수, 목표 피크 유입량, 합의된 SLO가 필요합니다.",
            ),
        ]
        sections[-2]["tables"].append(
            table(
                "vllm-token-bars",
                "입력 구간별 지연",
                [("label", "입력 토큰과 표본"), ("latency_p95", "P95 (초)")],
                [
                    {
                        "label": f"{r['bin']} 토큰 · n={r['count']:,}",
                        "latency_p95": r["latency_p95"],
                    }
                    for r in token_rows
                ],
                source,
            )
        )
        title = "GPU 용량 및 증설 판단 보고서"
    return {
        "layout_facts": display_facts,
        "title": title,
        "subtitle": window_facts["caption"],
        "summary": summary,
        "sections": sections,
        "warnings": [
            "벤치마크 라벨은 실제 운영 장애 확정값이 아닙니다.",
            "관측 밖 시간과 부분 시간대의 값을 임의로 외삽하지 않았습니다.",
            "VRAM 단위·총용량 및 장비별 연속 측정이 없어 메모리 점유율·증설 대수는 산출하지 않습니다.",
        ]
        + ([window_facts["warning"]] if window_facts["warning"] else []),
        "calculation_notes": [
            "benchmark와 labels는 request_id로 중복 없는 N:1 결합을 검증합니다.",
            "P50/P95는 요청 행별 Polars linear 보간 분위수입니다. 정상 P95는 normal 라벨만 사용합니다.",
            "GPU>=90% 조건의 분모는 조건을 만족하는 요청 수이며 가동시간이 아닙니다.",
            "토큰 구간 경계는 256,512,1024,2048, 각 상한 포함입니다.",
        ],
        "verification": {
            "level": "raw_computed",
            "notes": "원본 benchmark/labels를 결합하여 집계. 예시 숫자 미사용.",
            "module": "d07-performance-v1",
        },
    }


TEST_NAMES = {
    "cpu_prime_64k": "CPU",
    "fio_rand_read": "디스크 읽기",
    "fio_rand_write": "디스크 쓰기",
    "iperf_bandwidth": "네트워크",
    "mem_stream_copy": "메모리",
}


SOURCE_FILE_ROLES = (
    "korean_server_benchmark_logs",
    "korean_server_host_metadata",
)


def _safe_source_basename(filename: str | None) -> tuple[str | None, str | None]:
    if not filename or not filename.strip():
        return None, "업로드 메타데이터에 filename 값이 없음"

    basename = PurePosixPath(filename.replace("\\", "/")).name
    if basename in {"", ".", ".."} or any(
        ord(character) < 32 or ord(character) == 127 for character in basename
    ):
        return None, "안전한 basename을 추출할 수 없음"
    return basename, None


def _source_file_labels(
    source_filenames: dict[str, str | None],
) -> tuple[dict[str, str | None], dict[str, str]]:
    labels, issues = {}, {}
    for role_id in SOURCE_FILE_ROLES:
        label, issue = _safe_source_basename(source_filenames.get(role_id))
        labels[role_id] = label
        if issue:
            issues[role_id] = issue
    return labels, issues


def _tag_key(tag):
    return tuple((int(value) for value in re.findall("\\d+", str(tag))))


def server_benchmark_report(
    template_id, tables, scope, source_filenames: dict[str, str | None] | None = None
):
    source = "korean_server_benchmark_logs + korean_server_host_metadata (host_id)"
    frame = require_table(
        tables,
        "korean_server_benchmark_logs",
        [
            "run_id",
            "host_id",
            "git_tag",
            "test_name",
            "metric_value",
            "unit",
            "p95_latency",
            "duration_s",
            "error_log",
        ],
    )
    hosts = require_table(
        tables,
        "korean_server_host_metadata",
        [
            "host_id",
            "cpu_model",
            "cpu_cores",
            "memory_gb",
            "disk_type",
            "network_gbps",
            "rack_zone",
        ],
    )
    source_column_count = scope.get("_source_field_counts", {}).get(
        "korean_server_benchmark_logs", len(frame.columns)
    )
    require_unique(frame, "run_id", "korean_server_benchmark_logs")
    frame = _verified_join(frame, hosts, "host_id", "korean_server_host_metadata")
    frame = numeric(
        frame, ["metric_value", "p95_latency", "duration_s"], nonnegative=True
    )
    frame = frame.with_columns(
        (
            pl.col("error_log").cast(pl.String).fill_null("").str.strip_chars() != ""
        ).alias("_error")
    )
    tags = sorted(frame["git_tag"].drop_nulls().unique(), key=_tag_key)
    if not tags:
        raise ValueError("git_tag 값이 필요합니다.")
    evaluation = str(scope.get("evaluation_tag") or tags[-1])
    if evaluation not in tags:
        raise ValueError("평가 Git 태그가 원본에 없습니다.")
    version_rows = [
        {
            "tag": tag,
            "count": len(group),
            "errors": int(group["_error"].sum()),
            "error_rate": pct(int(group["_error"].sum()), len(group)),
        }
        for tag, group in group_frames(frame, "git_tag")
    ]
    versions = table(
        "server-versions",
        "버전별 실행 및 오류 기록 현황",
        [
            ("tag", "Git 태그"),
            ("count", "실행(건)"),
            ("errors", "오류 기록(건)"),
            ("error_rate", "오류 기록률(%)"),
        ],
        version_rows,
        source,
    )
    test_rows = []
    for name, group in group_frames(frame, "test_name"):
        units = group["unit"].drop_nulls().unique()
        if len(units) != 1:
            raise ValueError(
                f"{name}의 측정 단위가 일치하지 않습니다. 단위를 맞춘 후 업로드하세요."
            )
        test_rows.append(
            {
                "test": TEST_NAMES.get(name, name),
                "unit": str(units[0]),
                "count": len(group),
                "errors": int(group["_error"].sum()),
                "error_rate": (
                    int(group["_error"].sum()) * 100 / len(group)
                    if template_id == "D08-01" and scope.get("_reference_precision")
                    else pct(int(group["_error"].sum()), len(group))
                ),
                "metric_median": _quantile(
                    group.filter(~pl.col("_error"))["metric_value"], 0.5
                ),
            }
        )
    tests = table(
        "server-tests",
        "테스트 구성과 오류 기록률",
        [
            ("test", "테스트"),
            ("unit", "단위"),
            ("count", "실행 수"),
            ("errors", "오류 기록"),
            ("error_rate", "오류 기록률(%)"),
            ("metric_median", "오류 미기록 처리량 P50"),
        ],
        test_rows,
        source,
        "오류 미기록은 정상·성공을 확정하는 정답 라벨이 아닙니다. 서로 다른 처리량 단위는 합산하지 않습니다.",
    )
    sections = []
    checks = {"runs": len(frame), "errors": int(frame["_error"].sum())}
    if template_id == "D08-01":
        title = "서버 벤치마크 EDA 보고서"
        summary = f"전체 실행 {len(frame):,}건, 관측 서버 {unique_count(frame['host_id'])}대, 오류 기록 {int(frame['_error'].sum()):,}건({pct(int(frame['_error'].sum()), len(frame))}%)입니다."
        host_rows = []
        for host, group in group_frames(frame, "host_id"):
            row = group.row(0, named=True)
            host_rows.append(
                {
                    "host": host,
                    "cpu": row.get("cpu_model_meta", row.get("cpu_model")),
                    "cores": int(row["cpu_cores"]),
                    "memory": int(row["memory_gb"]),
                    "disk": row["disk_type"],
                    "count": len(group),
                    "errors": int(group["_error"].sum()),
                }
            )
        sections = [
            section(
                "overview",
                "테스트 구성과 오류 기록률",
                summary,
                [
                    metric(
                        "runs", "전체 실행", len(frame), "건", "run_id 행 수", source
                    ),
                    metric(
                        "hosts",
                        "관측 서버",
                        int(unique_count(frame["host_id"])),
                        "대",
                        "고유 host_id 수",
                        source,
                    ),
                    metric(
                        "error_rate",
                        "오류 기록률",
                        (
                            int(frame["_error"].sum()) * 100 / len(frame)
                            if scope.get("_reference_precision")
                            else pct(int(frame["_error"].sum()), len(frame))
                        ),
                        "%",
                        "error_log 비공백 행 / 전체 실행 × 100",
                        source,
                    ),
                ],
                [tests],
                [
                    chart(
                        "server-errors",
                        "테스트별 오류 기록률",
                        "server-tests",
                        "test",
                        "error_rate",
                        "%",
                    )
                ],
            ),
            section("versions", "버전별 실행 및 오류 기록 현황", tables=[versions]),
            section(
                "hosts",
                "서버 사양 및 데이터 결합 품질",
                f"모든 실행의 host_id가 메타데이터와 연결되었습니다. 등록 {len(hosts)}대 중 관측 {unique_count(frame['host_id'])}대입니다.",
                tables=[
                    table(
                        "server-hosts",
                        "서버별 관측 현황",
                        [
                            ("host", "서버"),
                            ("cpu", "CPU"),
                            ("cores", "코어"),
                            ("memory", "메모리 GB"),
                            ("disk", "디스크"),
                            ("count", "실행"),
                            ("errors", "오류 기록"),
                        ],
                        host_rows,
                        source,
                    )
                ],
            ),
            section(
                "limits",
                "분석 한계 및 후속 검증",
                "실행 시각이 없어 월별 추세·배포 전후 시점·향후 장애를 판단하지 않습니다. 테스트 종류별 단위를 분리하고 동일 서버·태그·조건 비교로 후속 확인합니다.",
            ),
        ]
    elif template_id == "D08-02":
        comparison_digits = None if scope.get("_reference_precision") else 2

        def comparison_value(value):
            if comparison_digits is not None:
                return finite(value, comparison_digits)
            if value is None:
                return None
            value = float(value)
            return value if math.isfinite(value) else None

        prior = [tag for tag in tags if _tag_key(tag) < _tag_key(evaluation)]
        baseline = str(scope.get("baseline_tag") or (prior[-1] if prior else ""))
        if baseline not in tags or baseline == evaluation:
            raise ValueError("평가 태그와 다른 기준 Git 태그가 필요합니다.")
        normal = frame.filter(~frame["_error"])
        medians = {
            tuple((row[key] for key in ("host_id", "test_name", "git_tag"))): row
            for row in normal.group_by(["host_id", "test_name", "git_tag"])
            .agg(pl.col(["metric_value", "p95_latency", "duration_s"]).median())
            .iter_rows(named=True)
        }
        comparisons = []
        host_changes = []
        for test in sorted(frame["test_name"].unique()):
            ratios = {key: [] for key in ["metric_value", "p95_latency", "duration_s"]}
            for host in sorted(frame["host_id"].unique()):
                bk = (host, test, baseline)
                ek = (host, test, evaluation)
                if bk not in medians or ek not in medians:
                    continue
                row = {"host": host, "test": TEST_NAMES.get(test, test)}
                for key in ratios:
                    a, b = (float(medians[ek][key]), float(medians[bk][key]))
                    value = (
                        float(
                            (Decimal(str(a)) - Decimal(str(b))) * 100 / Decimal(str(b))
                        )
                        if b > 0 and comparison_digits is None
                        else (a / b - 1) * 100
                        if b > 0
                        else None
                    )
                    if value is not None:
                        ratios[key].append(value)
                    row[key] = comparison_value(value)
                host_changes.append(row)
            base_group = frame.filter(
                (frame["git_tag"] == baseline) & (frame["test_name"] == test)
            )
            eval_group = frame.filter(
                (frame["git_tag"] == evaluation) & (frame["test_name"] == test)
            )
            comparisons.append(
                {
                    "test": TEST_NAMES.get(test, test),
                    "hosts": len(ratios["metric_value"]),
                    "throughput_change": comparison_value(
                        median(ratios["metric_value"])
                        if ratios["metric_value"]
                        else None,
                    ),
                    "p95_change": comparison_value(
                        median(ratios["p95_latency"])
                        if ratios["p95_latency"]
                        else None,
                    ),
                    "duration_change": comparison_value(
                        median(ratios["duration_s"]) if ratios["duration_s"] else None,
                    ),
                    "degraded_hosts": sum((v <= -10 for v in ratios["metric_value"])),
                    "baseline_error": pct(
                        int(base_group["_error"].sum()), len(base_group)
                    ),
                    "evaluation_error": pct(
                        int(eval_group["_error"].sum()), len(eval_group)
                    ),
                }
            )
        comparison = table(
            "release-comparison",
            "동일 서버 성능 변화",
            [
                ("test", "테스트"),
                ("hosts", "대응 서버"),
                ("throughput_change", "처리량 변화(%)"),
                ("p95_change", "P95 지연 변화(%)"),
                ("duration_change", "실행시간 변화(%)"),
                ("degraded_hosts", "처리량 10% 이상 저하 서버"),
                ("baseline_error", "기준 오류율(%)"),
                ("evaluation_error", "평가 오류율(%)"),
            ],
            comparisons,
            source,
            "오류 미기록 실행의 host×test×tag 중앙값 비율 → 서버별 변화율의 중앙값. 오류율은 오류 포함 전체 실행 기준.",
        )
        evaluated = frame.filter(frame["git_tag"] == evaluation)
        title = "소프트웨어 배포 성능 보고서"
        summary = f"평가 태그 {evaluation}, 기준 태그 {baseline}. 평가 실행 {len(evaluated):,}건, 오류 기록 {int(evaluated['_error'].sum()):,}건입니다. 동일 서버별 변화율을 계산했습니다."
        sections = [
            section(
                "overview", "버전별 실행 및 오류 기록 현황", summary, tables=[versions]
            ),
            section(
                "comparison",
                "평가 설계 및 테스트별 성능 변화",
                tables=[comparison],
                charts=[
                    chart(
                        "release-delta",
                        "동일 서버 처리량 변화 중앙값",
                        "release-comparison",
                        "test",
                        "throughput_change",
                        "%",
                    )
                ],
            ),
            section(
                "details",
                "서버별 재시험 대상",
                tables=[
                    table(
                        "release-hosts",
                        "동일 서버의 기준 대비 변화",
                        [
                            ("host", "서버"),
                            ("test", "테스트"),
                            ("metric_value", "처리량 변화(%)"),
                            ("p95_latency", "P95 변화(%)"),
                            ("duration_s", "시간 변화(%)"),
                        ],
                        sorted(
                            host_changes,
                            key=lambda row: (
                                row["metric_value"] is None,
                                row["metric_value"] or 0,
                                row["host"],
                            ),
                        ),
                        source,
                    )
                ],
            ),
            section(
                "decision",
                "배포 판단 및 검증 한계",
                "실제 배포 시점·배포 성공 여부·환경 변경 이력이 없습니다. 태그 의미 순서의 동일 서버 비교로 재시험 우선순위를 정하며 배포 승인이나 인과관계를 확정하지 않습니다.",
            ),
        ]
        checks.update(
            {
                "evaluation_tag": evaluation,
                "baseline_tag": baseline,
                "paired_comparisons": comparisons,
            }
        )
    else:
        earlier_tags = [tag for tag in tags if _tag_key(tag) < _tag_key(evaluation)]
        baseline = frame.filter(
            pl.col("git_tag").is_in(earlier_tags) & ~pl.col("_error")
        )
        if baseline.is_empty():
            raise ValueError(
                "이상 탐지의 기준선에 사용할 평가 이전 태그의 오류 미기록 자료가 없습니다."
            )
        columns = ["metric_value", "p95_latency", "duration_s"]
        medians = baseline.group_by(["host_id", "test_name"]).agg(
            [pl.col(key).median().alias("_base_" + key) for key in columns]
        )
        evaluated = frame.filter(pl.col("git_tag") == evaluation).join(
            medians,
            on=["host_id", "test_name"],
            how="left",
            validate="m:1",
            maintain_order="left",
        )
        evaluated = evaluated.with_columns(
            pl.all_horizontal(
                [(pl.col("_base_" + key) > 0).fill_null(False) for key in columns]
            ).alias("_evaluable"),
            *[
                (
                    pl.col(key)
                    / pl.when(pl.col("_base_" + key) > 0)
                    .then(pl.col("_base_" + key))
                    .otherwise(None)
                ).alias("_ratio_" + key)
                for key in columns
            ],
        )
        evaluated = evaluated.with_columns(
            (
                pl.col("_evaluable")
                & (pl.col("_ratio_metric_value") < 0.6)
                & (
                    (pl.col("_ratio_p95_latency") > 3)
                    | (pl.col("_ratio_duration_s") > 1.5)
                )
            )
            .fill_null(False)
            .alias("_detected")
        )
        valid = evaluated["_evaluable"]
        assessed = evaluated.filter(valid)
        tp = int((assessed["_detected"] & assessed["_error"]).sum())
        fp = int((assessed["_detected"] & ~assessed["_error"]).sum())
        fn = int((~assessed["_detected"] & assessed["_error"]).sum())
        tn = int((~assessed["_detected"] & ~assessed["_error"]).sum())
        precision = pct(tp, tp + fp, 1)
        recall = pct(tp, tp + fn, 1)
        summary = f"평가 {len(evaluated):,}건 중 판정 가능 {len(assessed):,}건, 이상 후보 {tp + fp}건입니다. 오류 기록 대리 라벨 기준 정밀도 {precision}%, 재현율 {recall}%입니다."
        confusion = table(
            "anomaly-confusion",
            "탐지 성능 검증",
            [
                ("decision", "규칙 판정"),
                ("error", "오류 기록 있음"),
                ("no_error", "오류 미기록"),
                ("total", "합계"),
            ],
            [
                {
                    "decision": "이상 후보",
                    "error": tp,
                    "no_error": fp,
                    "total": tp + fp,
                },
                {"decision": "미탐지", "error": fn, "no_error": tn, "total": fn + tn},
            ],
            source,
            "오류 문자열은 기준선의 제외 조건 및 평가 라벨에만 사용하며 탐지 입력으로 사용하지 않습니다.",
        )
        by_test = []
        for test, group in group_frames(assessed, "test_name"):
            t = int((group["_detected"] & group["_error"]).sum())
            f = int((group["_detected"] & ~group["_error"]).sum())
            n = int((~group["_detected"] & group["_error"]).sum())
            by_test.append(
                {
                    "test": TEST_NAMES.get(test, test),
                    "count": len(group),
                    "detected": int(group["_detected"].sum()),
                    "tp": t,
                    "fp": f,
                    "fn": n,
                    "recall": pct(t, t + n, 1),
                }
            )
        detail = []
        for row in (
            evaluated.filter(pl.col("_detected") | pl.col("_error"))
            .sort("_ratio_metric_value", nulls_last=True, maintain_order=True)
            .head(100)
            .iter_rows(named=True)
        ):
            detail.append(
                {
                    "request": row["run_id"],
                    "host": row["host_id"],
                    "test": TEST_NAMES.get(row["test_name"], row["test_name"]),
                    "throughput": finite(row["_ratio_metric_value"], 3),
                    "p95": finite(row["_ratio_p95_latency"], 3),
                    "duration": finite(row["_ratio_duration_s"], 3),
                    "candidate": bool(row["_detected"]),
                    "error": str(row["error_log"]) if row["_error"] else "기록 없음",
                }
            )
        title = "서버 성능 이상 탐지 보고서"
        sections = [
            section(
                "overview",
                "기준선 및 평가 데이터 분리",
                summary,
                [
                    metric(
                        "baseline_rows",
                        "기준선 실행",
                        len(baseline),
                        "건",
                        "평가 이전 Git 태그 AND error_log 미기록",
                        source,
                    ),
                    metric(
                        "candidates",
                        "탐지 후보",
                        tp + fp,
                        "건",
                        "처리량비<0.60 AND (P95비>3 OR 시간비>1.5)",
                        source,
                    ),
                    metric(
                        "precision",
                        "정밀도",
                        precision,
                        "%",
                        "TP / (TP+FP) × 100; 오류 기록 대리 라벨",
                        source,
                    ),
                    metric(
                        "recall",
                        "재현율",
                        recall,
                        "%",
                        "TP / (TP+FN) × 100; 판정 가능 자료",
                        source,
                    ),
                ],
            ),
            section(
                "validation",
                "탐지 성능 검증",
                f"기준선 없음 또는 분모 0인 {int((~valid).sum())}건은 미평가입니다.",
                tables=[
                    confusion,
                    table(
                        "anomaly-tests",
                        "테스트별 탐지 결과",
                        [
                            ("test", "테스트"),
                            ("count", "평가"),
                            ("detected", "탐지"),
                            ("tp", "정탐*"),
                            ("fp", "오탐*"),
                            ("fn", "미탐*"),
                            ("recall", "재현율(%)"),
                        ],
                        by_test,
                        source,
                    ),
                ],
                charts=[
                    chart(
                        "anomaly-counts",
                        "테스트별 이상 후보",
                        "anomaly-tests",
                        "test",
                        "detected",
                        "건",
                    )
                ],
            ),
            section(
                "triage",
                "이상 사례 및 우선 점검 대상",
                tables=[
                    table(
                        "anomaly-details",
                        "후보 또는 오류 기록 실행(최대 100건)",
                        [
                            ("request", "원본 run_id"),
                            ("host", "서버"),
                            ("test", "테스트"),
                            ("throughput", "처리량비"),
                            ("p95", "P95비"),
                            ("duration", "시간비"),
                            ("candidate", "이상 후보"),
                            ("error", "오류 원문"),
                        ],
                        detail,
                        source,
                    )
                ],
            ),
            section(
                "limits",
                "운영 적용 계획 및 검증 한계",
                "기획 고정 임계치(0.60/3.0/1.5)를 적용한 PoC입니다. 오류 미기록은 확정 정상 라벨이 아니며 태그 분리가 독립적인 시간 외 검증을 의미하지 않습니다. 실제 장애·원인·자동 조치를 확정하지 않습니다.",
            ),
        ]
        checks.update(
            {
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "tn": tn,
                "baseline_rows": len(baseline),
                "evaluation_tag": evaluation,
            }
        )
    display_facts = server_facts(
        frame, hosts, source_column_count, scope, evaluation, _tag_key
    )
    source_file_labels, source_file_label_issues = _source_file_labels(
        source_filenames or {}
    )
    display_tables = [
        table(
            "server-error-bars",
            "오류 기록률 비교",
            [("test", "테스트"), ("rate", "오류 기록률 (%)")],
            display_facts["error_rank"],
            source,
        ),
        table(
            "server-cpu-bars",
            "CPU 코어별 처리량",
            [("label", "코어"), ("value", "처리량")],
            display_facts["cpu"],
            source,
        ),
    ]
    if template_id == "D08-02":
        display_tables.append(
            table(
                "server-release-worst",
                "재시험 우선 서버",
                [("host", "서버"), ("metric_value", "처리량 변화 (%)")],
                display_facts["release_worst"]["hosts"][:6],
                source,
            )
        )
    sections.append(
        section("registered_visuals", "양식 시각화 계산 자료", tables=display_tables)
    )
    return {
        "source_file_labels": source_file_labels,
        "source_file_label_issues": source_file_label_issues,
        "layout_facts": display_facts,
        "title": title,
        "subtitle": f"전체 실행 로그·서버 사양 · {len(frame):,}건 · 실행 시각 미제공",
        "summary": summary,
        "sections": sections,
        "warnings": [
            "실행 시각이 없어 월별 분석과 실제 배포 전후 인과 비교를 수행하지 않습니다.",
            "오류 기록 유무는 장애 확정 라벨이 아닙니다.",
        ],
        "calculation_notes": [
            "서버 메타데이터는 host_id 중복/누락 없이 N:1 연결합니다.",
            "오류 기록은 error_log의 비공백 문자열. 성능 비교의 중앙값은 오류 미기록 실행만 사용합니다.",
            "같은 서버·테스트의 기준/평가 태그 중앙값 비율을 산출한 다음 서버 변화율 중앙값을 계산합니다.",
            "분모 0, 표본 없음, 기준선 없는 그룹은 null 또는 미평가이며 정상으로 대체하지 않습니다.",
        ],
        "verification": {
            "level": "raw_computed",
            "notes": "원천 실행 CSV와 서버 JSON에서 계산. 예시 보고서 숫자는 입력으로 쓰지 않음.",
            "module": "d08-performance-v1",
            **checks,
        },
    }
