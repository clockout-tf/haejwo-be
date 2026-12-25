"""Distribution and comparison values calculated from measured runs."""

import math
from collections import Counter
from datetime import datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from statistics import median

import polars as pl

from app.core.contracts import digest
from app.modules.report.numeric_display import format_numeric_value, format_percentage

TESTS = [
    ("cpu_prime_64k", "CPU"),
    ("fio_rand_read", "디스크 읽기"),
    ("fio_rand_write", "디스크 쓰기"),
    ("iperf_bandwidth", "네트워크"),
    ("mem_stream_copy", "메모리"),
]


def _transition_matrices(transitions: list[dict]) -> dict:
    """Keep every measured test as a column before the shared transpose view."""
    names = list(
        dict.fromkeys(row["test"] for group in transitions for row in group["tests"])
    )
    columns = [
        {
            "id": "test_" + digest(name),
            "label": name,
            "highlight": int(
                any(
                    row["test"] == name
                    and row["change"] is not None
                    and row["change"] <= -10
                    for group in transitions
                    for row in group["tests"]
                )
            ),
        }
        for name in names
    ]
    changes, degraded = [], []
    for group in transitions:
        identity = "transition_" + digest([group["before"], group["after"]])
        label = (
            group["before"].removeprefix("v") + "→" + group["after"].removeprefix("v")
        )
        values = {row["test"]: row for row in group["tests"]}
        change = {"id": identity, "transition": label}
        counts = {"id": identity, "transition": label}
        for column in columns:
            value = values.get(column["label"])
            change[column["id"]] = value["change"] if value else None
            counts[column["id"]] = (
                f"{value['degraded']}/{value['hosts']}"
                if value and value["hosts"]
                else None
            )
        changes.append(change)
        degraded.append(counts)
    return {
        "matrix_columns": columns,
        "transition_matrix": changes,
        "degraded_matrix": degraded,
    }


def quant(series, q, digits=3):
    value = series.quantile(q, interpolation="linear") if len(series) else None
    return (
        (float(value) if digits is None else round(float(value), digits))
        if value is not None and math.isfinite(value)
        else None
    )


def number(value, digits=0, sign=False):
    return (
        "—"
        if value is None
        else format_numeric_value(
            value,
            display_decimals=digits,
            thousands_separator=True,
            show_positive_sign=sign,
        )
    )


def reference_number(value, digits):
    if value is None:
        return "—"
    number = Decimal(str(value)).quantize(
        Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP
    )
    return format(abs(number) if number == 0 else number, f",.{digits}f")


def percent(numerator, denominator, digits=2):
    return round(100 * numerator / denominator, digits) if denominator else None


def report_window_facts(frame, scope):
    """Project an optional local-clock report window without filtering observations."""
    first, last = frame["_time"].min(), frame["_time"].max()
    first_day, last_day = first.date(), last.date()
    same_day = first_day == last_day and frame["_day"].n_unique() == 1
    observed_range = (
        f"{first:%H:%M:%S}–{last:%H:%M:%S}"
        if same_day
        else f"{first:%Y-%m-%d %H:%M:%S}–{last:%Y-%m-%d %H:%M:%S}"
    )
    observed_seconds = int((last - first).total_seconds())
    hours, remainder = divmod(observed_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    duration = " ".join(
        part
        for part in (
            f"{hours}시간" if hours else "",
            f"{minutes}분" if minutes or hours else "",
            f"{seconds}초",
        )
        if part
    )
    start_value = scope.get("report_window_start")
    end_value = scope.get("report_window_end")
    unobserved_from = last.replace(second=0, microsecond=0)
    if last.second or last.microsecond:
        unobserved_from += timedelta(minutes=1)
    tail = f"{unobserved_from:%H:%M} 이후 미관측 · 원본 시간대 미기재 · 벤치마크 표본(실서비스 여부 미확인)"

    if (start_value is None) != (end_value is None):
        raise ValueError("보고 구간 시작·종료 시각을 함께 입력해야 합니다.")
    if start_value is None:
        return {
            "caption": f"보고 시간 미제공 | 관측 {observed_range} (보고 구간 대비 관측률 산출 불가)",
            "coverage_note": f"보고 시간 미제공 · 관측률 산출 불가 · {tail}",
            "coverage_percent": None,
            "warning": "보고 구간이 제공되지 않아 계획 대비 관측률을 산출하지 않았습니다.",
        }

    try:
        start_time = time.fromisoformat(start_value)
        end_time = time.fromisoformat(end_value)
    except (TypeError, ValueError) as error:
        raise ValueError("보고 구간은 HH:MM 형식이어야 합니다.") from error
    if start_time >= end_time:
        raise ValueError("보고 구간 시작 시각은 종료 시각보다 앞서야 합니다.")

    if not same_day:
        return {
            "caption": f"보고 구간 {start_value}–{end_value} | 관측 {observed_range} (관측일이 여러 날짜라 관측률 산출 불가)",
            "coverage_note": f"관측일이 여러 날짜라 보고 시각과 비교할 수 없음 · 관측률 산출 불가 · {tail}",
            "coverage_percent": None,
            "warning": "관측 행이 여러 날짜에 걸쳐 있어 HH:MM 보고 구간과 비교하지 않았습니다.",
        }

    planned_start = datetime.combine(first_day, start_time)
    planned_end = datetime.combine(first_day, end_time)
    overlap_start = max(first, planned_start)
    overlap_end = min(last, planned_end)
    overlap_seconds = max(0.0, (overlap_end - overlap_start).total_seconds())
    planned_seconds = (planned_end - planned_start).total_seconds()
    coverage = percent(overlap_seconds, planned_seconds, 1)
    return {
        "caption": f"보고 구간 {start_value}–{end_value} | 관측 {observed_range} ({duration}, {coverage:.1f}%)",
        "coverage_note": tail,
        "coverage_percent": coverage,
        "warning": None,
    }


def corr(frame, a, b, method="pearson", digits=8):
    v = frame.select(pl.corr(a, b, method=method)).item() if len(frame) > 1 else None
    return (
        (float(v) if digits is None else round(float(v), digits))
        if v is not None and math.isfinite(v)
        else None
    )


def rank_server_errors(frame, *, raw_precision=True, rate_digits: int | None = None):
    rows = []
    for key, label in TESTS:
        group = frame.filter(pl.col("test_name") == key)
        errors, total = int(group["_error"].sum()), len(group)
        rate = (
            (100 * errors / total if total else None)
            if raw_precision
            else percent(errors, total)
        )
        if rate is not None and rate_digits is not None:
            rate = round(rate, rate_digits)
        rows.append(
            {
                "test": label,
                "errors": errors,
                "total": total,
                "rate": rate,
            }
        )
    if not raw_precision:
        return sorted(
            rows, key=lambda row: -(row["errors"] / row["total"] if row["total"] else 0)
        )
    return sorted(
        rows,
        key=lambda row: (
            not row["total"],
            -Fraction(row["errors"], row["total"]) if row["total"] else Fraction(0),
        ),
    )


def anomaly_test_error_rows(frame):
    """Return error counts keyed by every test present in the assessed input."""
    grouped = (
        frame.group_by("test_name")
        .agg(pl.col("_error").sum().alias("errors"))
        .sort("test_name")
    )
    labels = dict(TESTS)
    return [
        {
            "test": labels.get(row["test_name"], row["test_name"]),
            "errors": int(row["errors"]),
        }
        for row in grouped.iter_rows(named=True)
    ]


def server_time_unit_quality(*, reference_contract: bool) -> dict[str, str]:
    result = (
        "계산 기준에 실행 시각·P95 지연 단위 미지정"
        if reference_contract
        else "실행 시각 없음 / 지연 단위 미명시"
    )
    return {"result": result, "judgment": "보완 필요"}


def rank_anomaly_hosts(rows: list[dict]) -> list[dict]:
    return sorted(
        rows,
        key=lambda row: (
            -row["detected"],
            row["rate"] is None,
            -(row["rate"] if row["rate"] is not None else 0),
            row["host"],
        ),
    )


def _rank_host_detection_display(rows: list[dict]) -> list[dict]:
    def exact_rate(row):
        count = row.get("count")
        if count is not None:
            return Fraction(row["detected"], count) if count else None
        rate = row.get("rate")
        return Fraction(str(rate)) if rate is not None else None

    def order_key(row):
        rate = exact_rate(row)
        return (
            -row["detected"],
            rate is None,
            -(rate or Fraction(0)),
            row["host"],
        )

    return sorted(rows, key=order_key)


def _server_display_limits(scope: dict) -> tuple[int, int] | None:
    parameters = scope.get("_registered_parameters")
    if parameters is None:
        return None
    if not isinstance(parameters, dict):
        raise ValueError("registered calculation parameters must be an object")

    host_key = "host_detection_display_n"
    outlier_key = "unlogged_outliers_display_n"
    configured = (host_key in parameters, outlier_key in parameters)
    if not any(configured):
        return None
    if not all(configured):
        raise ValueError("both D08-03 display limits must be registered")

    host_limit = parameters[host_key]
    outlier_limit = parameters[outlier_key]
    if type(host_limit) is not int or host_limit < 1:
        raise ValueError(f"{host_key} must be a positive integer")
    if type(outlier_limit) is not int or outlier_limit < 1:
        raise ValueError(f"{outlier_key} must be a positive integer")
    return host_limit, outlier_limit


def _select_host_detection_display(rows: list[dict], limit: int) -> list[dict]:
    positive_rows = [row for row in rows if row["detected"] > 0]
    ordered = _rank_host_detection_display(positive_rows)
    if len(ordered) <= limit:
        return ordered

    boundary_count = ordered[limit - 1]["detected"]
    return [row for row in ordered if row["detected"] >= boundary_count]


def _select_unlogged_outlier_display(rows: list[dict], limit: int) -> list[dict]:
    return rows[:limit]


def _correlation_interpretation(matrices):
    comparisons = (
        ("GPU–VRAM 상관은 전체", matrices["all"][4][5], matrices["normal"][4][5]),
        ("입력–지연은", matrices["all"][0][2], matrices["normal"][0][2]),
    )
    sentences = []
    for label, all_value, normal_value in comparisons:
        if all_value is None or normal_value is None:
            direction = "비교할 수 없다"
        elif normal_value < all_value:
            direction = "낮아진다"
        elif normal_value > all_value:
            direction = "높아진다"
        else:
            direction = "같다"
        left = (
            "—"
            if all_value is None
            else format_numeric_value(
                all_value, fixed_decimals=2, thousands_separator=True
            )
        )
        right = (
            "—"
            if normal_value is None
            else format_numeric_value(
                normal_value, fixed_decimals=2, thousands_separator=True
            )
        )
        if label.startswith("GPU"):
            sentences.append(f"{label} {left} → 정상 {right}으로 {direction}.")
        else:
            sentences.append(f"{label} {left} → {right}으로 {direction}.")
    return (
        " ".join(sentences)
        + " 장애 라벨 혼합과 요청 길이의 영향을 분리해야 하며, "
        + "상관관계 자체는 증설의 인과적 근거가 아니다."
    )


def vllm_facts(frame, normal, hours, token_rows):
    first, last = frame["_time"].min(), frame["_time"].max()
    high = frame.filter(pl.col("gpu_util") >= 90)
    ok = frame.filter(pl.col("error_code").cast(pl.String) == "200")
    throttle = ok.filter(pl.col("scenario_type") == "gpu_throttle").height
    columns = [
        "input_tokens",
        "output_tokens",
        "latency_ms",
        "throughput_rps",
        "gpu_util",
        "vram_used",
    ]
    matrices = {
        name: [[corr(f, a, b) for b in columns] for a in columns]
        for name, f in [("all", frame), ("normal", normal)]
    }
    a, b = hours[0], hours[min(2, len(hours) - 1)]
    note = (
        f"{a['hour']}→{b['hour']}: 요청 {number((b['count'] / a['count'] - 1) * 100, 1, True)}%, "
        f"GPU {number(a['gpu_p50'], 1)}→{number(b['gpu_p50'], 1)}%, 입력 {number(a['normal_input_p50'])}→{number(b['normal_input_p50'])}토큰."
    )
    return {
        "explicit_errors": frame.filter(
            pl.col("error_code").cast(pl.String) != "200"
        ).height,
        "coverage_note": f"{last:%H:%M} 이후 미관측 · 원본 시간대 미기재 · 실서비스 여부 미확인",
        "report_range": f"{first:%Y.%m.%d %H:%M}–{last:%Y.%m.%d %H:%M} · 관측 범위",
        "observation_window": {
            "first": first.isoformat(),
            "last": last.isoformat(),
            "last_hour_partial": last.minute < 59 or last.second < 59,
        },
        "request_count": len(frame),
        "normal_count": len(normal),
        "abnormal_count": int(frame["_abnormal"].sum()),
        "high_count": len(high),
        "high_abnormal": int(high["_abnormal"].sum()),
        "http200_throttle_note": f"HTTP 200 {len(ok):,}건 중 GPU Throttle {throttle:,}건({format_percentage(throttle, len(ok))}%). 지연·GPU 지표를 함께 점검합니다.",
        "http200_throttle_source_note": (
            f"HTTP 200 응답 {len(ok):,}건 중 {throttle:,}건"
            f"({format_percentage(throttle, len(ok))}%)은 GPU Throttle 라벨. "
            "응답 코드뿐 아니라 지연시간과 GPU 지표를 함께 확인한다."
            if len(ok)
            else "HTTP 200 응답이 관측되지 않아 GPU Throttle 비율을 계산할 수 없다. "
            "응답 코드뿐 아니라 지연시간과 GPU 지표를 함께 확인한다."
        ),
        "hour_note": f"마지막 {last:%H}시는 {last.minute}분까지 부분 관측입니다. 요청 수와 요청 규모를 함께 비교합니다.",
        "hour_compare": note,
        "adjusted_note": f"정상 토큰보정 초과율 {number(a['adjusted_exceed_rate'], 1)}→{number(b['adjusted_exceed_rate'], 1)}%. 동일 표본 참조이며 독립 검증이 아닙니다.",
        "pearson": matrices,
        "correlation_note": _correlation_interpretation(matrices),
        "source_note": f"benchmark/labels {len(frame):,}건 request_id 결합. P50/P95: 요청 행별 linear 분위수.",
        "token_reference": token_rows,
    }


def server_facts(
    frame,
    hosts,
    source_columns,
    scope,
    evaluation,
    tag_key,
    *,
    fixed_decimals: bool = False,
):
    """Quality, distribution, hardware, paired releases and rule evaluation."""
    raw_precision = bool(scope.get("_reference_precision"))
    display_limits = _server_display_limits(scope)
    normal = frame.filter(~pl.col("_error"))
    errors = frame.filter(pl.col("_error"))
    tags = sorted(frame["git_tag"].unique(), key=tag_key)
    groups = normal.group_by(["host_id", "test_name", "git_tag"]).agg(
        pl.col(["metric_value", "p95_latency", "duration_s"]).median(),
        pl.len().alias("count"),
    )
    all_groups = frame.group_by(["host_id", "test_name", "git_tag"]).len()
    medians = {
        (r["host_id"], r["test_name"], r["git_tag"]): r
        for r in groups.iter_rows(named=True)
    }
    numeric = ["metric_value", "p95_latency", "duration_s"]
    cpu_mismatch = (
        frame.filter(pl.col("cpu_model") != pl.col("cpu_model_meta")).height
        if "cpu_model_meta" in frame.columns
        else 0
    )
    missing = sum(frame[c].null_count() for c in numeric)
    nonpositive = frame.select(
        pl.any_horizontal([pl.col(c) <= 0 for c in numeric]).sum()
    ).item()
    metadata_missing = sum(hosts.null_count().row(0))
    metadata_columns = scope.get("_source_field_counts", {}).get(
        "korean_server_host_metadata", len(hosts.columns)
    )
    f = {
        "source_columns": source_columns,
        "metadata_columns": metadata_columns,
        "runs": len(frame),
        "hosts": len(hosts),
        "errors": len(errors),
        "normal_runs": len(normal),
        "source_shape": f"{len(frame):,} × {source_columns}",
        "metadata_shape": f"{len(hosts):,} × {metadata_columns}",
        "error_basis": f"{len(errors):,} / {len(frame):,}건",
        "quality": [
            {
                "result": f"{len(frame) - frame['run_id'].n_unique()} / {frame.select(frame.columns[:source_columns]).is_duplicated().sum()}건",
                "judgment": "양호",
            },
            {
                "result": f"{len(hosts) - hosts['host_id'].n_unique()}건",
                "judgment": "양호",
            },
            {
                "result": f"{len(frame):,}/{len(frame):,} / {cpu_mismatch}건",
                "judgment": "양호" if cpu_mismatch == 0 else "확인 필요",
            },
            {
                "result": f"{missing} / {nonpositive}건",
                "judgment": "양호" if missing + nonpositive == 0 else "확인 필요",
            },
            {"result": f"{len(normal):,}건", "judgment": "미기록 처리"},
            {
                "result": f"{metadata_missing}건",
                "judgment": "양호" if metadata_missing == 0 else "확인 필요",
            },
            {
                "result": f"{len(all_groups)}/{frame['host_id'].n_unique() * frame['test_name'].n_unique() * len(tags)}개 ({all_groups['len'].min()}~{all_groups['len'].max()}건)",
                "judgment": "양호"
                if len(all_groups)
                == frame["host_id"].n_unique()
                * frame["test_name"].n_unique()
                * len(tags)
                else "일부 조합 없음",
            },
            server_time_unit_quality(reference_contract=raw_precision),
        ],
        "error_rank": rank_server_errors(
            frame,
            raw_precision=raw_precision,
            rate_digits=2 if fixed_decimals else None,
        ),
        "distribution": [],
        "profile": [],
        "cpu": [],
        "disk": [],
        "network": [],
        "error_types": [
            {"message": msg, "count": n}
            for msg, n in Counter(errors["error_log"].to_list()).most_common()
        ],
        "error_compare": [],
    }
    investigation = {
        "network packet loss burst": "NIC·스위치·패킷 손실",
        "i/o device reset": "디스크·컨트롤러",
        "memory benchmark aborted": "메모리·실행 환경",
        "fio timeout": "I/O 지연·타임아웃",
        "cpu thermal throttle detected": "CPU 온도·냉각",
    }
    for row in f["error_types"]:
        row["investigation"] = investigation.get(
            row["message"], "원본 로그·실행 환경 확인"
        )
    for key, label in TESTS:
        n = normal.filter(pl.col("test_name") == key)
        e = errors.filter(pl.col("test_name") == key)
        f["distribution"].append(
            {
                "test": label,
                "count": len(n),
                **{
                    name: quant(
                        n["metric_value"],
                        q,
                        2 if fixed_decimals else None if raw_precision else 2,
                    )
                    for name, q in [
                        ("min", 0),
                        ("q1", 0.25),
                        ("median", 0.5),
                        ("q3", 0.75),
                        ("max", 1),
                    ]
                },
                "p95": quant(
                    n["p95_latency"],
                    0.5,
                    2 if fixed_decimals else None if raw_precision else 3,
                ),
                "duration": quant(
                    n["duration_s"],
                    0.5,
                    2 if fixed_decimals else None if raw_precision else 2,
                ),
            }
        )
        comparison_digits = None if fixed_decimals else 8
        nm = quant(n["metric_value"], 0.5, comparison_digits)
        em = quant(e["metric_value"], 0.5, comparison_digits)
        change = (em / nm - 1) * 100 if em is not None and nm else None
        f["error_compare"].append(
            {
                "test": label,
                "normal": round(nm, 2) if fixed_decimals and nm is not None else nm,
                "error": round(em, 2) if fixed_decimals and em is not None else em,
                "unit": (
                    str(n["unit"][0] if len(n) else e["unit"][0])
                    if len(n) or len(e)
                    else None
                ),
                "normal_count": len(n),
                "error_count": len(e),
                "change": (
                    round(change, 1)
                    if fixed_decimals and change is not None
                    else change
                ),
            }
        )
    for key in [
        "cpu_model",
        "cpu_cores",
        "memory_gb",
        "disk_type",
        "network_gbps",
        "rack_zone",
    ]:
        vals = hosts[key].to_list()
        if key == "cpu_model":
            vals = [v.split()[0] for v in vals]
        if raw_precision and key == "network_gbps":
            vals = [
                int(value) if float(value).is_integer() else value for value in vals
            ]
        c = Counter(vals)
        f["profile"].append(
            " / ".join(
                f"{k}: {v}대" for k, v in sorted(c.items(), key=lambda item: item[0])
            )
        )
    cpu = normal.filter(pl.col("test_name") == "cpu_prime_64k")
    for cores in sorted(hosts["cpu_cores"].unique()):
        f["cpu"].append(
            {
                "label": f"{cores}코어",
                "value": quant(
                    cpu.filter(pl.col("cpu_cores") == cores)["metric_value"],
                    0.5,
                    2 if fixed_decimals else None if raw_precision else 0,
                ),
            }
        )
    f["cpu_correlation"] = corr(
        cpu, "cpu_cores", "metric_value", "spearman", 3 if raw_precision else 8
    )
    f["cpu_correlation_note"] = (
        f"코어 수–CPU 처리량 Spearman r={reference_number(f['cpu_correlation'], 3) if raw_precision else number(f['cpu_correlation'], 3)}. 반복 측정·CPU 모델 교란을 고려해야 합니다."
    )
    for key, label in TESTS[1:3]:
        a = quant(
            normal.filter(
                (pl.col("test_name") == key) & (pl.col("disk_type") == "NVMe")
            )["metric_value"],
            0.5,
            8,
        )
        b = quant(
            normal.filter(
                (pl.col("test_name") == key) & (pl.col("disk_type") == "SATA SSD")
            )["metric_value"],
            0.5,
            8,
        )
        f["disk"].append(
            {
                "test": label,
                "nvme": a,
                "sata": b,
                "ratio": a / b if a is not None and b else None,
            }
        )
    f["nvme_hosts"] = hosts.filter(pl.col("disk_type") == "NVMe").height
    f["sata_hosts"] = hosts.filter(pl.col("disk_type") == "SATA SSD").height
    f["nvme_header"] = f"NVMe ({f['nvme_hosts']}대)"
    f["sata_header"] = f"SATA SSD ({f['sata_hosts']}대)"
    for speed in sorted(hosts["network_gbps"].unique()):
        value = quant(
            normal.filter(
                (pl.col("test_name") == "iperf_bandwidth")
                & (pl.col("network_gbps") == speed)
            )["metric_value"],
            0.5,
            8,
        )
        f["network"].append(
            {
                "rating": speed,
                "value": value,
                "rate": percent(value, speed, 1) if value is not None else None,
            }
        )
    mem = normal.filter(pl.col("test_name") == "mem_stream_copy")
    mems = [
        (
            size,
            quant(
                mem.filter(pl.col("memory_gb") == size)["metric_value"],
                0.5,
                None if raw_precision else 2,
            ),
        )
        for size in sorted(hosts["memory_gb"].unique())
    ]
    f["memory_profile"] = (
        "메모리 "
        + " / ".join(
            f"{s}GB: {reference_number(v, 2) if raw_precision else number(v, 2)}"
            for s, v in mems
        )
        + " GB/s."
    )
    memory_all = frame.filter(pl.col("test_name") == "mem_stream_copy")
    concentration = memory_all.filter(
        (pl.col("metric_value") - pl.col("memory_gb") * 0.45).abs() < 1e-8
    ).height
    f["memory_concentration"] = (
        f"메모리 {len(memory_all):,}건 중 {concentration:,}건({format_percentage(concentration, len(memory_all))}%)이 memory_gb×0.45와 일치합니다."
    )
    disk_errors = errors.filter(
        pl.col("test_name").is_in(["fio_rand_read", "fio_rand_write"])
    ).height
    f["disk_error_note"] = (
        f"디스크 읽기·쓰기 오류 {disk_errors}건({format_percentage(disk_errors, len(errors))}%). 오류 문자열만으로 직접 원인을 확정하지 않습니다."
    )
    f["normal_group_note"] = (
        f"오류 미기록 {len(groups)}개 host×test×tag 조합; 조합당 {groups['count'].min()}~{groups['count'].max()}건."
    )
    # Every adjacent release is compared on the SAME host, test and absence-of-error criterion.
    transitions = []
    for before, after in zip(tags, tags[1:]):
        changes = []
        for key, label in TESTS:
            perhost = []
            for host in sorted(hosts["host_id"]):
                a, b = medians.get((host, key, before)), medians.get((host, key, after))
                if not a or not b:
                    continue
                vals = {
                    c: (b[c] / a[c] - 1) * 100 if a[c] > 0 else None for c in numeric
                }
                perhost.append({"host": host, **vals})
            valid = [
                x["metric_value"] for x in perhost if x["metric_value"] is not None
            ]
            changes.append(
                {
                    "test": label,
                    "change": median(valid) if valid else None,
                    "degraded": sum(v <= -10 for v in valid),
                    "hosts": len(valid),
                    "per_host": perhost,
                }
            )
        transitions.append(
            {
                "before": before,
                "after": after,
                "label": f"{before} → {after}",
                "tests": changes,
            }
        )
    f["transitions"] = transitions
    f.update(_transition_matrices(transitions))
    prior = [tag for tag in tags if tag_key(tag) < tag_key(evaluation)]
    baseline = str(scope.get("baseline_tag") or (prior[-1] if prior else ""))
    f["baseline_tag"] = baseline
    f["evaluation_tag"] = evaluation
    f["detail_heading"] = evaluation + " 세부 성능 평가"
    f["comparison_basis_caption"] = (
        f"비교 기준: {baseline} | 동일 서버 중앙값의 상대 변화율"
    )
    evaluated = frame.filter(pl.col("git_tag") == evaluation)
    f["evaluation_count"] = len(evaluated)
    f["evaluation_errors"] = int(evaluated["_error"].sum())
    # Release-specific full precision gates.
    release = []
    for key, label in TESTS:
        rows = []
        for host in sorted(hosts["host_id"]):
            a, b = (
                medians.get((host, key, baseline)),
                medians.get((host, key, evaluation)),
            )
            if a and b:
                rows.append(
                    {
                        "host": host,
                        **{
                            c: float(
                                (Decimal(str(b[c])) - Decimal(str(a[c])))
                                * 100
                                / Decimal(str(a[c]))
                            )
                            if a[c] > 0
                            else None
                            for c in numeric
                        },
                    }
                )
        vals = {
            c: median([r[c] for r in rows if r[c] is not None])
            if any(r[c] is not None for r in rows)
            else None
            for c in numeric
        }
        a = frame.filter((pl.col("git_tag") == baseline) & (pl.col("test_name") == key))
        b = evaluated.filter(pl.col("test_name") == key)
        ar = Decimal(int(a["_error"].sum())) * 100 / len(a) if len(a) else None
        br = Decimal(int(b["_error"].sum())) * 100 / len(b) if len(b) else None
        delta = float(br - ar) if ar is not None and br is not None else None
        observations = (
            (
                -vals["metric_value"] if vals["metric_value"] is not None else None,
                5,
                10,
            ),
            (vals["p95_latency"], 10, 20),
            (delta, 0.5, 1),
        )
        levels = [
            int(value >= watch) + int(value >= hold)
            for value, watch, hold in observations
            if value is not None
        ]
        level = max(levels, default=0)
        incomplete = len(levels) != len(observations)
        verdict = (
            "보류 검토 · 일부 지표 검증 불가"
            if incomplete and level == 2
            else "검증 불가"
            if incomplete
            else ["정상", "주의", "보류 검토"][level]
        )
        release.append(
            {
                "test": label,
                "error_delta": delta,
                "error_delta_display": number(delta, 2, True) + "%p",
                "baseline_basis": f"{a['_error'].sum()}/{len(a):,} ({number(ar, 2)}%)",
                "evaluation_basis": f"{b['_error'].sum()}/{len(b):,} ({number(br, 2)}%)",
                "verdict": verdict,
                "level": level if not incomplete or level == 2 else None,
                "comparison_complete": not incomplete,
                "basis": f"처리량 {number(vals['metric_value'], 2, True)}%, P95 {number(vals['p95_latency'], 2, True)}%, 오류율 {number(delta, 2, True)}%p",
                "hosts": sorted(
                    rows,
                    key=lambda r: (
                        r["metric_value"] if r["metric_value"] is not None else math.inf
                    ),
                ),
            }
        )
    f["release"] = release
    known_level = max(
        (r["level"] for r in release if r["level"] is not None), default=0
    )
    incomplete = any(not row["comparison_complete"] for row in release)
    decision = (
        "배포 보류 검토 · 일부 지표 검증 불가"
        if incomplete and known_level == 2
        else "검증 불가 · 비교 자료 부족"
        if incomplete
        else ["정상", "주의", "배포 보류 검토"][known_level]
    )
    f["release_decision"] = "권고 판정: " + decision + " (제안 기준)"
    comparable = [
        row
        for row in release
        if any(host["metric_value"] is not None for host in row["hosts"])
    ]
    worst = min(
        comparable,
        key=lambda x: (
            median(
                [r["metric_value"] for r in x["hosts"] if r["metric_value"] is not None]
            )
            if x["hosts"]
            else math.inf
        ),
        default={"test": "비교 자료 없음", "hosts": []},
    )
    f["release_worst"] = worst
    read = next(r for r in release if r["test"] == "디스크 읽기")
    a = normal.filter(
        (pl.col("test_name") == "fio_rand_read") & (pl.col("git_tag") == baseline)
    )
    b = normal.filter(
        (pl.col("test_name") == "fio_rand_read") & (pl.col("git_tag") == evaluation)
    )
    pooled = (
        (b["metric_value"].median() / a["metric_value"].median() - 1) * 100
        if len(a) and len(b) and a["metric_value"].median()
        else None
    )
    read_changes = [
        r["metric_value"] for r in read["hosts"] if r["metric_value"] is not None
    ]
    pairmed = median(read_changes) if read_changes else None
    f["composition_note"] = (
        f"디스크 읽기: 전체 실행 중앙값 변화 {number(pooled, 2, True)}%, 동일 서버 변화율 중앙값 {number(pairmed, 2, True)}%."
    )
    candidates = [
        (t, row) for t in transitions for row in t["tests"] if row["change"] is not None
    ]
    t, row = (
        min(candidates, key=lambda x: x[1]["change"]) if candidates else (None, None)
    )
    f["historical_title"] = (
        f"과거 회귀 후보: {t['after']} {row['test']}"
        if t
        else "비교 가능한 이전 태그 없음"
    )
    f["historical_note"] = (
        f"{t['before']} 대비 {number(row['change'], 2, True)}%, {row['degraded']}/{row['hosts']}대가 10% 이상 감소."
        if t
        else "같은 서버·테스트의 이전 버전 자료가 필요합니다."
    )
    # Baseline excludes the evaluation release and all error-recorded runs.
    base = normal.filter(pl.col("git_tag").is_in(prior))
    if len(base):
        bm = base.group_by(["host_id", "test_name"]).agg(
            *[pl.col(c).median().alias("_base_" + c) for c in numeric],
            pl.len().alias("_n"),
        )
        ev = evaluated.join(bm, on=["host_id", "test_name"], how="left", validate="m:1")
        ev = ev.with_columns(
            *[
                (
                    pl.col(c)
                    / pl.when(pl.col("_base_" + c) > 0)
                    .then(pl.col("_base_" + c))
                    .otherwise(None)
                ).alias("_ratio_" + c)
                for c in numeric
            ]
        )
        ev = ev.with_columns(
            pl.all_horizontal(
                [pl.col("_ratio_" + c).is_not_null() for c in numeric]
            ).alias("_evaluable")
        )
        f.update(
            baseline_range=f"{prior[0]} ~ {prior[-1]}",
            baseline_count=len(base),
            excluded_errors=frame.filter(
                pl.col("git_tag").is_in(prior) & pl.col("_error")
            ).height,
            baseline_groups=len(bm),
            baseline_min=int(bm["_n"].min()),
            baseline_max=int(bm["_n"].max()),
            baseline_mean=float(bm["_n"].mean()),
        )
        f["baseline_note"] = (
            f"서버 {len(hosts)}대 × 테스트 {len(TESTS)}종 중 {len(bm)}그룹. 그룹당 {f['baseline_min']}~{f['baseline_max']}건(평균 {number(f['baseline_mean'], 1)}건)."
        )
        sensitivity = []
        # These are explicit proposed rule variants from the registered form, not learned cutoffs.
        for throughput, p95, duration in [
            (0.5, 3.0, 1.5),
            (0.6, 3.0, 1.5),
            (0.7, 3.0, 1.5),
        ]:
            d = (
                (pl.col("_ratio_metric_value") < throughput)
                & (
                    (pl.col("_ratio_p95_latency") > p95)
                    | (pl.col("_ratio_duration_s") > duration)
                )
            ).fill_null(False)
            e = ev.filter(pl.col("_evaluable")).with_columns(d.alias("_detected"))
            tp = e.filter(pl.col("_detected") & pl.col("_error")).height
            fp = e.filter(pl.col("_detected") & ~pl.col("_error")).height
            fn = e.filter(~pl.col("_detected") & pl.col("_error")).height
            tn = e.filter(~pl.col("_detected") & ~pl.col("_error")).height
            sensitivity.append(
                {
                    "threshold": throughput,
                    "tp": tp,
                    "fp": fp,
                    "fn": fn,
                    "tn": tn,
                    "precision": percent(tp, tp + fp, 1),
                    "recall": percent(tp, tp + fn, 1),
                    "fpr": percent(fp, fp + tn, 2),
                }
            )
        f["sensitivity"] = sensitivity
        c = sensitivity[1]
        f["assessment"] = {
            **c,
            "evaluated": len(ev),
            "assessed": int(ev["_evaluable"].sum()),
            "errors": c["tp"] + c["fn"],
            "no_error": c["fp"] + c["tn"],
            "candidates": c["tp"] + c["fp"],
            "f1": 2 * c["tp"] / (2 * c["tp"] + c["fp"] + c["fn"]) if c["tp"] else 0,
        }
        e = ev.with_columns(
            (
                (pl.col("_ratio_metric_value") < 0.6)
                & (
                    (pl.col("_ratio_p95_latency") > 3)
                    | (pl.col("_ratio_duration_s") > 1.5)
                )
                & pl.col("_evaluable")
            )
            .fill_null(False)
            .alias("_detected")
        )
        hostrows = []
        for host in sorted(hosts["host_id"]):
            g = e.filter(pl.col("host_id") == host)
            n = int(g["_detected"].sum())
            hostrows.append(
                {
                    "host": host,
                    "count": len(g),
                    "detected": n,
                    "rate": percent(n, len(g), 2),
                    "errors": int(g["_error"].sum()),
                }
            )
        f["anomaly_hosts"] = rank_anomaly_hosts(hostrows)
        if display_limits:
            f["host_detection_display"] = _select_host_detection_display(
                hostrows, display_limits[0]
            )

        def details(rows):
            return [
                {
                    "request": r["run_id"],
                    "prefix": r["run_id"][:8],
                    "host": r["host_id"],
                    "test": dict(TESTS).get(r["test_name"], r["test_name"]),
                    "throughput": r["_ratio_metric_value"],
                    "p95": r["_ratio_p95_latency"],
                    "duration": r["_ratio_duration_s"],
                }
                for r in rows.sort(["_ratio_metric_value", "run_id"]).iter_rows(
                    named=True
                )
            ]

        false_positives = details(e.filter(pl.col("_detected") & ~pl.col("_error")))
        f["false_positives"] = false_positives
        if display_limits:
            f["unlogged_outliers_display"] = _select_unlogged_outlier_display(
                false_positives, display_limits[1]
            )
        f["false_negatives"] = details(
            e.filter(~pl.col("_detected") & pl.col("_error") & pl.col("_evaluable"))
        )
        f["anomaly_test_errors"] = anomaly_test_error_rows(e)
        f["host_note"] = (
            f"서버 {sum(r['detected'] > 0 for r in hostrows)}/{len(hostrows)}대에서 탐지 후보 관측. 실행 수와 실제 서비스 영향을 함께 확인합니다."
        )
        fnrows = f["false_negatives"]
        f["missed_note"] = (
            f"미탐지 {len(fnrows)}건. P95 기준선비 범위 {number(min((r['p95'] for r in fnrows), default=None), 2)}~{number(max((r['p95'] for r in fnrows), default=None), 2)}배."
        )
    return f
