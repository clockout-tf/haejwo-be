"""Education operations, learning cohorts and exhibition event calculations."""

from __future__ import annotations

import calendar
from datetime import datetime, timedelta
from fractions import Fraction
from zoneinfo import ZoneInfo

import polars as pl

from .content import _chart, _metric, _report, _require, _section, _table
from .fact_helpers import (
    calendar_days,
    group_frames,
    grouped_count,
    is_missing,
    month_bounds,
    parse_datetimes,
    unique_count,
)
from .learning_display import (
    exhibition_facts,
    learning_facts,
    risk_groups,
    seed_drafts,
    smartwork_facts,
)


def _time(df, column, source):
    df = df.with_columns(parse_datetimes(df[column]).alias("_time"))
    if df["_time"].null_count():
        raise ValueError(
            f"{source}: 날짜 형식을 해석할 수 없는 행이 있습니다. {column} 열을 확인해 주세요."
        )
    return df


def _percent(n, d, digits=2):
    return round(100 * float(n) / float(d), digits) if d else None


def _month(df, scope):
    period = str(
        scope.get("month") or scope.get("period") or df["_time"].min().strftime("%Y-%m")
    )
    try:
        start, end = month_bounds(period)
    except ValueError, TypeError:
        raise ValueError("분석 월은 YYYY-MM 형식이어야 합니다.")
    return (start.strftime("%Y-%m"), start, end)


def _smartwork(template_id, tables, scope):
    source = "smartwork_edu_events_clean"
    raw = _require(
        tables,
        source,
        [
            "event_id",
            "event_time",
            "event_name",
            "user_id",
            "org_id",
            "course_id",
            "session_id",
            "progress_rate",
        ],
    )
    df = _time(raw, "event_time", source)
    if (~df["event_id"].is_first_distinct()).any():
        raise ValueError(
            "Clean 자료에 중복 event_id가 있습니다. 원본 중복을 정리해 주세요. Noisy 파일은 별도 비교 자료로 선택합니다."
        )
    period, start, end = _month(df, scope)
    month = df.filter((df["_time"] >= start) & (df["_time"] < end))
    if month.is_empty():
        raise ValueError(f"{period}의 교육 이벤트가 없습니다. 다른 월을 선택해 주세요.")
    df = df.with_columns(
        pl.col("progress_rate").cast(pl.Float64, strict=False).fill_nan(None)
    )
    ordered = df.sort(
        ["_time", "event_id"], descending=False, nulls_last=True, maintain_order=True
    )
    sessions = (
        ordered.group_by("session_id")
        .agg(
            pl.col("_time").min().alias("start"),
            pl.col("_time").max().alias("end"),
            pl.col("user_id").drop_nulls().first().alias("user"),
            pl.col("org_id").drop_nulls().first().alias("org"),
            pl.col("course_id").drop_nulls().first().alias("course"),
            (pl.col("event_name") == "course_complete").any().alias("complete"),
            (pl.col("event_name") == "quiz_submit").any().alias("quiz"),
        )
        .sort("session_id", nulls_last=True)
    )
    selected_sessions = sessions.filter(
        (sessions["start"] >= start) & (sessions["start"] < end)
    )
    notes = [
        "세션은 session_id별 최초 이벤트 시각의 월·주에 귀속합니다. 수료·퀴즈 여부는 해당 세션 내 이벤트 존재로 계산합니다.",
        "수료 발생률 = 수료 이벤트가 있는 세션 / 전체 학습 세션. 공식 교육 이수율과 다릅니다.",
        "주간 구간은 월요일~일요일이며 월 경계에서 나눕니다. 월간 고유 학습자는 주간 고유값 합과 다를 수 있습니다.",
    ]
    metrics = [
        _metric(
            "users",
            "활성 학습자",
            unique_count(month["user_id"]),
            "명",
            "선택 월 user_id 고유값",
            source,
        ),
        _metric(
            "sessions",
            "학습 세션",
            len(selected_sessions),
            "건",
            "최초 이벤트가 선택 월에 속한 고유 session_id",
            source,
        ),
        _metric(
            "completed",
            "수료 발생 세션",
            int(selected_sessions["complete"].sum()),
            "건",
            "세션 내 course_complete 존재",
            source,
        ),
        _metric(
            "rate",
            "수료 발생률",
            _percent(selected_sessions["complete"].sum(), len(selected_sessions)),
            "%",
            "수료 발생 세션 / 학습 세션 ×100",
            source,
        ),
    ]
    if template_id == "D05-01":
        rows = []
        cursor = start
        while cursor < end:
            stop = min(cursor + timedelta(days=7 - cursor.weekday()), end)
            events = month.filter((month["_time"] >= cursor) & (month["_time"] < stop))
            s = selected_sessions.filter(
                (selected_sessions["start"] >= cursor)
                & (selected_sessions["start"] < stop)
            )
            rows.append(
                {
                    "label": f"{cursor:%m/%d}~{stop - timedelta(days=1):%m/%d}",
                    "events": len(events),
                    "count": len(s),
                    "users": unique_count(events["user_id"]),
                    "complete": int(s["complete"].sum()),
                    "rate": _percent(s["complete"].sum(), len(s)),
                }
            )
            cursor = stop
        weekly = _table(
            "weekly",
            "주간 성과 세부 현황",
            [
                ("label", "주간 기간"),
                ("events", "이벤트"),
                ("count", "세션"),
                ("users", "활성 학습자"),
                ("complete", "수료 세션"),
                ("rate", "수료 발생률 %"),
            ],
            rows,
            source,
        )
        observed = month["_time"].dt.date().n_unique()
        days = calendar.monthrange(start.year, start.month)[1]
        median_minutes = (
            (selected_sessions["end"] - selected_sessions["start"])
            .dt.total_seconds()
            .median()
            / 60
            if len(selected_sessions)
            else float("nan")
        )
        report = _report(
            "교육 성과 및 운영 현황 보고서",
            f"{period} · 월간 관측 로그",
            f"활성 학습자 {unique_count(month['user_id']):,}명, 학습 세션 {len(selected_sessions):,}건, 수료 발생 세션 {int(selected_sessions['complete'].sum()):,}건입니다.",
            [
                _section(
                    "overview",
                    "교육 성과 및 운영 현황",
                    "선택 월에 관측된 학습 이용량과 수료 발생 현황입니다.",
                    metrics,
                ),
                _section(
                    "weekly",
                    "주별 학습 이용량",
                    tables=[weekly],
                    charts=[_chart("weekly_chart", "주간 학습 세션", "weekly")],
                ),
                _section(
                    "operations",
                    "운영 활용",
                    f"월 {days}일 중 로그 관측일은 {observed}일입니다. 세션 최초~최종 이벤트 간 시간 중앙값은 {median_minutes:.1f}분이며 실제 시청시간은 아닙니다. 월말 수집 범위와 수료 미발생 과정·조직을 확인합니다.",
                ),
            ],
            notes,
        )
        return smartwork_facts(
            report, template_id, df, month, selected_sessions, start, end, None
        )
    if template_id in ("D05-02", "D05-03"):
        group = "course" if template_id == "D05-02" else "org"
        label = "과정" if group == "course" else "조직"
        rows = []
        for key, g in group_frames(selected_sessions, group, drop_null=False):
            rows.append(
                {
                    "label": str(key) if not is_missing(key) else "미기재",
                    "users": unique_count(g["user"]),
                    "count": len(g),
                    "complete": int(g["complete"].sum()),
                    "rate": _percent(g["complete"].sum(), len(g)),
                    "quiz_rate": _percent(g["quiz"].sum(), len(g)),
                }
            )
        frame = pl.DataFrame(
            rows,
            schema={
                "label": pl.String,
                "users": pl.Int64,
                "count": pl.Int64,
                "complete": pl.Int64,
                "rate": pl.Float64,
                "quiz_rate": pl.Float64,
            },
        )
        top = frame.sort(
            ["count", "label"],
            descending=[True, False],
            nulls_last=True,
            maintain_order=True,
        ).head(5)
        inspect = frame.filter(frame["count"] >= 10).sort(
            ["rate", "count", "label"],
            descending=[False, True, False],
            nulls_last=True,
            maintain_order=True,
        )
        full = _table(
            "performance",
            f"{label}별 성과 집계",
            [
                ("label", f"{label} ID"),
                ("users", "활성 인원"),
                ("count", "세션"),
                ("complete", "수료 세션"),
                ("rate", "수료 발생률 %"),
                ("quiz_rate", "퀴즈 참여율 %"),
            ],
            inspect.to_dicts(),
            source,
            "10세션 이상 집단만 포함; 수료 발생률 오름차순, 세션 수 내림차순, ID 순으로 정렬.",
        )
        top_table = _table(
            "top",
            f"{label}별 학습 세션 상위 5개",
            [("label", f"{label} ID"), ("count", "세션")],
            top.select(["label", "count"]).to_dicts(),
            source,
        )
        no_complete = int((frame["complete"] == 0).sum())
        candidates = int(((frame["complete"] == 0) & (frame["count"] >= 10)).sum())
        report = _report(
            f"{('교육 과정별' if group == 'course' else '조직별 교육')} 성과 분석 보고서",
            f"{period} · {label}별 월간 관측",
            f"관측 {label} {len(frame):,}개 중 수료 미발생 {no_complete:,}개, 10세션 이상 수료 미발생 점검 후보 {candidates:,}개입니다.",
            [
                _section("overview", f"{label}별 교육 성과", metrics=metrics),
                _section(
                    "participation",
                    f"{label}별 학습 세션 상위 5개",
                    "세션 수는 관측된 참여 규모입니다. 대상자 수가 없어 참여율로 해석할 수 없습니다.",
                    tables=[top_table],
                    charts=[_chart("top_chart", f"{label}별 관측 규모", "top")],
                ),
                _section(
                    "inspection", f"수료 발생률 기준 우선 점검 {label}", tables=[full]
                ),
                _section(
                    "actions",
                    "운영 활용",
                    "수강 등록·기한·수료 조건과 원천 기록을 확인합니다. 대상 구성과 표본 수 차이가 있어 단순 집계만으로 품질 저하를 확정하지 않습니다.",
                ),
            ],
            notes,
        )
        report["layout_facts"] = {
            "active_groups": len(frame),
            "no_completion_groups": no_complete,
            "priority_groups": candidates,
            "inspection_groups": len(inspect),
            "quiz_rate": _percent(
                selected_sessions["quiz"].sum(), len(selected_sessions)
            ),
        }
        return smartwork_facts(
            report, template_id, df, month, selected_sessions, start, end, None
        )

    if template_id == "D05-04":
        groups = risk_groups(df, end)
        cutoff = end - timedelta(seconds=1)
        state = groups["state"]
        labels = [
            "기록 확인",
            "수료 직전 정체",
            "중간 정체",
            "초기 정체",
            "수료 확인",
            "관찰",
        ]
        rows = [{"label": s, "count": int((state == s).sum())} for s in labels]
        support = groups.filter(groups["state"].is_in(labels[:4]))
        t = _table(
            "risk",
            "지원 후보 분류",
            [("label", "분류"), ("count", "학습자×과정 조합")],
            rows,
            source,
        )
        candidate_rows = support.sort(
            ["state", "latest", "user_id"],
            descending=[False, True, False],
            nulls_last=True,
            maintain_order=True,
        ).head(30)
        detail = _table(
            "candidates",
            "지원 검토 후보 예시",
            [
                ("user_id", "학습자 ID"),
                ("course_id", "과정 ID"),
                ("state", "분류"),
                ("latest", "최신 진도 %"),
                ("last", "최종 활동 시각"),
            ],
            candidate_rows.select(
                ["user_id", "course_id", "state", "latest", "last"]
            ).to_dicts(),
            source,
            "전체 지원 후보 중 정렬된 상위 30개 조합. 발송·수신동의는 확인하지 않았습니다.",
        )
        report = _report(
            "학습 정체 및 위험군 관리 보고서",
            f"{period} 월말 누적 · {cutoff:%Y-%m-%d %H:%M:%S} 기준",
            f"누적 {len(groups):,}개 학습 조합 중 지원 검토 후보 {len(support):,}개, 고유 학습자 {unique_count(support['user_id']):,}명입니다.",
            [
                _section(
                    "overview",
                    "월말 누적 학습 상태",
                    metrics=[
                        _metric(
                            "pairs",
                            "누적 학습 조합",
                            len(groups),
                            "건",
                            "관측된 고유 user_id×course_id",
                            source,
                        ),
                        _metric(
                            "support",
                            "지원 검토 후보",
                            len(support),
                            "건",
                            "기록 확인+직전+중간+초기 정체",
                            source,
                        ),
                        _metric(
                            "users",
                            "후보 학습자",
                            unique_count(support["user_id"]),
                            "명",
                            "지원 후보 조합의 user_id 중복 제거",
                            source,
                        ),
                    ],
                ),
                _section(
                    "risk",
                    "지원 후보 분류 및 처리 기준",
                    tables=[t],
                    charts=[_chart("risk_chart", "지원 분류별 조합 수", "risk")],
                ),
                _section("candidates", "지원 검토 후보", tables=[detail]),
                _section(
                    "actions",
                    "운영 활용",
                    "등록·기한·최신 수료를 확인한 뒤 지원 여부를 결정합니다. 이 분류는 실제 이탈이나 알림 효과를 의미하지 않습니다.",
                ),
            ],
            notes
            + [
                "판정 우선순위: 수료 이벤트 → 최고 진도≥100 기록 확인 → 최신 진도≥90·7일 미활동 →25~90 미만·14일 →25 미만·14일 →관찰.",
                "최신 진도는 마지막 유효 progress_rate를 사용합니다. 활동 종료 후 월말 23:59:59까지 경과 일수로 판정합니다.",
            ],
        )
        return smartwork_facts(
            report, template_id, df, month, selected_sessions, start, end, None
        )
    noisy_source = "smartwork_edu_events_noisy"
    noisy = _time(
        _require(tables, noisy_source, ["event_id", "event_time", "event_name"]),
        "event_time",
        noisy_source,
    )
    noisy_month = noisy.filter((noisy["_time"] >= start) & (noisy["_time"] < end))
    days = calendar_days(start, end - timedelta(days=1))
    clean_daily = grouped_count(
        month.with_columns(pl.col("_time").dt.truncate("1d").alias("_date")), "_date"
    )
    noisy_daily = grouped_count(
        noisy_month.with_columns(pl.col("_time").dt.truncate("1d").alias("_date")),
        "_date",
    )
    rows = [
        {
            "label": d.strftime("%m/%d"),
            "calendar_date": d.strftime("%Y-%m-%d"),
            "count": int(clean_daily.get(d, 0)),
            "noisy": int(noisy_daily.get(d, 0)),
        }
        for d in days
    ]
    gaps = [d.strftime("%m/%d") for d in days if clean_daily.get(d, 0) == 0]
    daily = _table(
        "daily",
        "일별 로그 수집량",
        [("label", "일자"), ("count", "Clean 이벤트"), ("noisy", "Noisy 원천 행")],
        rows,
        source + " + " + noisy_source,
    )
    report = _report(
        "데이터 수집 이상 및 운영 안정성 보고서",
        f"{period} · Clean/Noisy 분리 비교",
        f"Clean {len(month):,}건, Noisy 원천 {len(noisy_month):,}행입니다. Clean 무로그일은 {len(gaps)}일입니다.",
        [
            _section(
                "overview",
                "월간 수집 관측 범위",
                metrics=[
                    _metric(
                        "clean",
                        "Clean 이벤트",
                        len(month),
                        "건",
                        "발생 시각이 선택 월인 원천 행",
                        source,
                    ),
                    _metric(
                        "noisy",
                        "Noisy 원천 행",
                        len(noisy_month),
                        "행",
                        "중복 포함 선택 월 행 수",
                        noisy_source,
                    ),
                    _metric(
                        "days",
                        "관측일",
                        len(clean_daily),
                        "일",
                        "일별 1건 이상 관측",
                        source,
                    ),
                    _metric(
                        "gaps",
                        "무로그일",
                        len(gaps),
                        "일",
                        "선택 달력 월 중 Clean 0건 날짜",
                        source,
                    ),
                ],
            ),
            _section(
                "daily",
                "일별 로그 수집량 추이",
                tables=[daily],
                charts=[
                    _chart("daily_chart", "Clean 일별 수집량", "daily", kind="line")
                ],
            ),
            _section(
                "quality",
                "월간 수집 이상 신호 및 비교",
                f"무로그일: {', '.join(gaps) or '없음'}. Noisy 고유 이벤트 {unique_count(noisy_month['event_id']):,}건, 중복 ID 행 {int((~noisy_month['event_id'].is_first_distinct()).sum()):,}개. 관측일 Clean 중앙값 {pl.Series(list(clean_daily.values()), dtype=pl.Int64).median():,.1f}건입니다.",
            ),
            _section(
                "actions",
                "운영 활용",
                "발생 시각 기반 집계이므로 실제 수집 지연·장애를 확정할 수 없습니다. 무로그 날짜의 수집 일정·적재 기록·원천 시스템 로그를 대조합니다.",
            ),
        ],
        notes
        + ["Clean과 Noisy는 같은 원천의 별도 품질 버전입니다. 서로 합산하지 않습니다."],
    )
    return smartwork_facts(
        report, template_id, df, month, selected_sessions, start, end, noisy_month
    )


def _exhibition(template_id, tables, scope):
    source = "exhibition_position_logs"
    logs = _time(
        _require(
            tables,
            source,
            ["log_id", "timestamp", "device_id", "zone_id", "event_type"],
        ),
        "timestamp",
        source,
    )
    meta_key = (
        "exhibition_zone_meta" if "exhibition_zone_meta" in tables else "zone_meta"
    )
    meta = _require(
        tables, meta_key, ["zone_id", "zone_name", "booth_name", "zone_type"]
    )
    if (~logs["log_id"].is_first_distinct()).any() or (
        ~meta["zone_id"].is_first_distinct()
    ).any():
        raise ValueError(
            "전시 로그 ID 또는 구역 ID가 중복됩니다. 중복 자료를 확인해 주세요."
        )
    unknown = set(logs["zone_id"].drop_nulls()) - set(meta["zone_id"])
    if unknown:
        raise ValueError(
            f"메타데이터에 없는 구역이 있습니다: {', '.join(sorted(unknown)[:5])}"
        )
    events = (
        logs.filter(logs["event_type"].is_in(["ENTER", "LEAVE"]))
        .sort(
            ["device_id", "zone_id", "_time", "log_id"],
            descending=False,
            nulls_last=True,
            maintain_order=True,
        )
        .clone()
    )
    events = events.with_columns(
        pl.col("event_type")
        .shift(1)
        .over(["device_id", "zone_id"])
        .alias("_previous_type"),
        pl.col("_time").shift(1).over(["device_id", "zone_id"]).alias("_entered"),
    )
    pairs = events.filter(
        (pl.col("event_type") == "LEAVE") & (pl.col("_previous_type") == "ENTER")
    )
    pairs = pairs.with_columns(
        (pl.col("_time") - pl.col("_entered")).dt.total_seconds().alias("seconds")
    ).filter(pl.col("seconds") >= 0)
    enters = events.filter(events["event_type"] == "ENTER")
    entrance = set(meta.filter(pl.col("zone_type") == "ENTRANCE")["zone_id"])
    population = unique_count(
        enters.filter(enters["zone_id"].is_in(sorted(entrance)))["device_id"]
    )
    if population == 0:
        raise ValueError("입장 구역 ENTER 로그가 없어 도달률 분모를 만들 수 없습니다.")
    display = meta.filter(meta["zone_type"].is_in(["BOOTH", "SPECIAL"])).clone()
    if display.is_empty():
        raise ValueError("BOOTH 또는 SPECIAL 전시 구역 메타데이터가 필요합니다.")
    records = []
    for r in display.sort(
        "zone_id", descending=False, nulls_last=True, maintain_order=True
    ).to_dicts():
        ent = enters.filter(enters["zone_id"] == r["zone_id"])
        visits = pairs.filter(pairs["zone_id"] == r["zone_id"])
        daily = (
            ent.with_columns(pl.col("_time").dt.date().alias("_date"))
            .group_by(["device_id", "_date"])
            .len()
        )
        repeat = unique_count(daily.filter(pl.col("len") >= 2)["device_id"])
        unique = unique_count(ent["device_id"])
        records.append(
            {
                "zone_id": r["zone_id"],
                "label": str(r["booth_name"]),
                "type": str(r["zone_type"]),
                "devices": int(unique),
                "count": len(ent),
                "reach": 100 * unique / population,
                "dwell": visits["seconds"].mean() / 60 if len(visits) else None,
                "five_plus": 100 * (visits["seconds"] >= 300).sum() / len(visits)
                if len(visits)
                else None,
                "repeat": 100 * repeat / unique if unique else None,
                "valid": len(visits),
            }
        )
    frame = pl.DataFrame(records, infer_schema_length=None)
    notes = [
        "방문은 ENTER 이벤트, 체류는 같은 기기·구역의 연속 ENTER→LEAVE 쌍 중 0초 이상인 구간입니다. STAY는 경계 짝짓기에서 제외합니다.",
        "도달률 = 부스 고유 기기 / ENTRANCE ENTER 고유 기기 ×100. 기기는 사람 수와 다릅니다.",
        "5분 이상 체류율 = 300초 이상 유효 체류 / 해당 부스 유효 체류. 당일 재방문율 = 같은 날짜 2회 이상 ENTER한 고유 기기 / 해당 부스 고유 기기.",
        "동일 유형 비교 중앙값은 해당 부스를 포함합니다. 혼잡률·매출·만족도·인과 효과를 산출하지 않습니다.",
    ]
    warnings = []
    missing = len(enters) - len(pairs)
    if missing:
        warnings.append(
            f"전체 ENTER {len(enters):,}회 중 유효한 LEAVE 쌍이 없는 방문 {missing:,}회를 체류 통계에서 제외했습니다."
        )
    selected_zone = str(scope.get("zone_id") or display.sort("zone_id")["zone_id"][0])
    if template_id == "D06-02":
        if selected_zone not in set(display["zone_id"]):
            raise ValueError("선택 구역은 BOOTH 또는 SPECIAL이어야 합니다.")
        row = frame.filter(pl.col("zone_id") == selected_zone).row(0, named=True)
        selected_ent = enters.filter(enters["zone_id"] == selected_zone)
        selected_pair = pairs.filter(pairs["zone_id"] == selected_zone)
        if selected_ent.is_empty():
            raise ValueError(
                "선택 부스의 ENTER 로그가 없습니다. 방문이 관측된 부스를 선택해 주세요."
            )
        title = f"참가기업용 부스 성과 리포트 · {row['label']}"
        same = frame.filter(frame["type"] == row["type"])
        benchmark = []
        for key, label in [
            ("reach", "방문 도달률 %"),
            ("dwell", "평균 체류시간 분"),
            ("five_plus", "5분 이상 체류율 %"),
            ("repeat", "당일 재방문율 %"),
        ]:
            value = float(row[key]) if not is_missing(row[key]) else None
            observed = same[key].drop_nulls()
            median = float(observed.median()) if len(observed) else None
            digits = 2 if key == "dwell" else 1
            benchmark.append(
                {
                    "label": label,
                    "value": round(value, digits) if value is not None else None,
                    "median": round(median, digits) if median is not None else None,
                    "difference": round(value - median, digits)
                    if value is not None and median is not None
                    else None,
                }
            )
        table = _table(
            "benchmark",
            "동일 유형 중앙값 대비 성과",
            [
                ("label", "지표"),
                ("value", "해당 부스"),
                ("median", "동일 유형 중앙값"),
                ("difference", "차이"),
            ],
            benchmark,
            source + " + " + meta_key,
        )
        metrics = [
            _metric(
                "devices",
                "고유 방문 기기",
                row["devices"],
                "개",
                "부스 ENTER 고유 device_id",
                source,
            ),
            _metric(
                "reach",
                "방문 도달률",
                round(row["reach"], 1),
                "%",
                "부스 고유 기기 / 입장 고유 기기 ×100",
                source,
            ),
            _metric("visits", "총 방문", row["count"], "회", "부스 ENTER 수", source),
            _metric(
                "dwell",
                "평균 체류",
                round(row["dwell"], 2) if not is_missing(row["dwell"]) else None,
                "분",
                "유효 LEAVE-ENTER 평균 /60",
                source,
            ),
        ]
        sections = [
            _section(
                "overview",
                "부스 성과",
                f"{selected_zone} · {row['type']}. 비교는 같은 구역 유형의 중앙값이며 실제 기업 성과를 뜻하지 않습니다.",
                metrics,
            ),
            _section("benchmark", "동일 유형 중앙값 대비 성과", tables=[table]),
        ]
        daily_rows = []
        for day, e in group_frames(
            selected_ent.with_columns(pl.col("_time").dt.truncate("1d").alias("_date")),
            "_date",
        ):
            all_day = enters.filter(
                (enters["_time"].dt.truncate("1d") == day)
                & enters["zone_id"].is_in(sorted(entrance))
            )
            daily_rows.append(
                {
                    "label": day.strftime("%m/%d"),
                    "count": _percent(
                        unique_count(e["device_id"]),
                        unique_count(all_day["device_id"]),
                        1,
                    ),
                    "devices": unique_count(e["device_id"]),
                }
            )
        daily_table = _table(
            "daily",
            "일자별 도달률 추이",
            [("label", "일자"), ("count", "도달률 %"), ("devices", "고유 기기")],
            daily_rows,
            source,
        )
        sections.append(
            _section(
                "daily",
                "일자별 도달률 추이",
                tables=[daily_table],
                charts=[
                    _chart(
                        "daily_chart",
                        "부스 일자별 도달률",
                        "daily",
                        kind="line",
                        unit="%",
                    )
                ],
            )
        )
    else:
        title = "전시 부스 방문·체류 행동 분석"
        selected_ent = enters.filter(
            enters["zone_id"].is_in(display["zone_id"].to_list())
        )
        selected_pair = pairs.filter(
            pairs["zone_id"].is_in(display["zone_id"].to_list())
        )
        display_records = [
            dict(
                r,
                reach=round(r["reach"], 1),
                dwell=round(r["dwell"], 2) if r["dwell"] is not None else None,
                five_plus=round(r["five_plus"], 1)
                if r["five_plus"] is not None
                else None,
                repeat=round(r["repeat"], 1) if r["repeat"] is not None else None,
            )
            for r in records
        ]
        table = _table(
            "zones",
            "전시 구역별 집계표",
            [
                ("zone_id", "구역 ID"),
                ("label", "부스"),
                ("devices", "기기"),
                ("count", "방문"),
                ("reach", "도달률 %"),
                ("dwell", "평균 체류 분"),
                ("five_plus", "5분 이상 %"),
                ("repeat", "당일 재방문 %"),
            ],
            display_records,
            source + " + " + meta_key,
        )
        metrics = [
            _metric(
                "logs", "원시 위치 로그", len(logs), "건", "원본 log_id 수", source
            ),
            _metric(
                "devices",
                "고유 입장 기기",
                population,
                "개",
                "ENTRANCE ENTER의 device_id 고유값",
                source,
            ),
            _metric(
                "zones",
                "전시 구역",
                len(display),
                "개",
                "BOOTH+SPECIAL 구역 수",
                meta_key,
            ),
            _metric(
                "visits",
                "전시 구역 방문",
                len(selected_ent),
                "회",
                "BOOTH+SPECIAL ENTER 수",
                source,
            ),
        ]
        sections = [
            _section(
                "overview",
                "핵심 분석 범위",
                "관측된 유입과 체류를 분리해서 평가합니다. 부스 방문의 합에는 같은 기기의 여러 구역 방문이 포함됩니다.",
                metrics,
            ),
            _section(
                "zones",
                "전시 구역별 도달률과 체류",
                tables=[table],
                charts=[
                    _chart(
                        "zone_chart",
                        "구역별 방문 도달률",
                        "zones",
                        value_key="reach",
                        unit="%",
                    )
                ],
            ),
        ]
    hourly = grouped_count(
        selected_ent.with_columns(pl.col("_time").dt.hour().alias("_hour")), "_hour"
    )
    htable = _table(
        "hourly",
        "시간대별 방문 횟수",
        [("label", "시간대"), ("count", "방문")],
        [{"label": f"{h:02d}시", "count": int(v)} for h, v in hourly.items()],
        source,
    )
    bins = [0, 120, 300, 600, float("inf")]
    labels = ["2분 미만", "2~5분 미만", "5~10분 미만", "10분 이상"]
    counts = {
        label: selected_pair.filter(
            (pl.col("seconds") >= lo) & (pl.col("seconds") < hi)
        ).height
        for label, lo, hi in zip(labels, bins, bins[1:])
    }
    dtable = _table(
        "dwell",
        "체류시간 분포",
        [("label", "체류 구간"), ("count", "유효 방문"), ("share", "비율 %")],
        [
            {
                "label": str(label),
                "count": int(counts.get(label, 0)),
                "share": _percent(counts.get(label, 0), len(selected_pair), 1),
            }
            for label in labels
        ],
        source,
    )
    sections.extend(
        [
            _section(
                "time",
                "시간대별 방문 횟수",
                tables=[htable],
                charts=[_chart("hour_chart", "진입 시간대", "hourly")],
            ),
            _section(
                "dwell",
                "체류시간 분포",
                tables=[dtable],
                charts=[
                    _chart("dwell_chart", "체류 구간별 방문", "dwell", kind="donut")
                ],
            ),
        ]
    )
    if template_id == "D06-02" and len(selected_pair):
        timeline = pl.concat(
            [
                selected_pair.select(
                    pl.col("_entered").alias("time"), pl.lit(1).alias("delta")
                ),
                selected_pair.select(
                    pl.col("_time").alias("time"), pl.lit(-1).alias("delta")
                ),
            ]
        ).sort(["time", "delta"])
        timeline = timeline.with_columns(pl.col("delta").cum_sum().alias("concurrent"))
        sections.append(
            _section(
                "capacity",
                "동시 체류 관측",
                f"정상 ENTER→LEAVE 구간의 최대 동시 체류는 {int(timeline['concurrent'].max())}개입니다. 동일 시각에는 LEAVE 후 ENTER를 반영합니다. 수용 정원이 없어 혼잡률을 산출하지 않습니다.",
            )
        )
    sections.append(
        _section(
            "actions",
            "개선 제안 및 검증 조건",
            "방문 도달률과 체류 분포를 바탕으로 시연 안내·동선·인력 운영 가설을 검토합니다. 실제 상담·대기시간·수용 정원·만족도 자료로 효과를 검증해야 합니다.",
        )
    )
    subtitle = f"{logs['_time'].min():%Y-%m-%d} ~ {logs['_time'].max():%Y-%m-%d} · 위치 로그 기반"
    report = _report(
        title,
        subtitle,
        f"전체 입장 기기 {population:,}개를 분모로 {len(selected_ent):,}회 방문과 {len(selected_pair):,}개 유효 체류를 집계했습니다.",
        sections,
        notes,
        warnings,
    )
    if template_id == "D06-01":
        report["layout_facts"] = {
            "all_visits": len(enters),
            "all_valid_sessions": len(pairs),
            "unpaired_visits": missing,
        }
    return exhibition_facts(
        report, template_id, logs, meta, pairs, enters, frame, selected_zone, tables
    )


def _sort_demand_changes(rows: list[dict], last_key: str) -> None:
    first_total = sum(row["m0"] for row in rows)
    last_total = sum(row[last_key] for row in rows)
    if not first_total or not last_total:
        return

    def share_change(row):
        return Fraction(row[last_key], last_total) - Fraction(row["m0"], first_total)

    rows.sort(key=share_change, reverse=True)
    for row in rows:
        row["change"] = float(share_change(row) * 100)


def _learning(template_id, tables, scope):
    source = "learning_logs_clean"
    logs = _time(
        _require(
            tables,
            source,
            [
                "log_id",
                "event_time",
                "user_id",
                "content_id",
                "event_name",
                "progress_status",
            ],
        ),
        "event_time",
        source,
    )
    if scope.get("_rule_version") == 2:
        requested_end = scope["_requested_end"]
        if requested_end.tzinfo is not None:
            requested_end = requested_end.astimezone(ZoneInfo("Asia/Seoul")).replace(
                tzinfo=None
            )
        logs = logs.filter(pl.col("_time") < requested_end)
        if logs.is_empty():
            raise ValueError("요청 종료 이전에 관측된 학습 로그가 없습니다.")
    users = _require(tables, "learning_users", ["user_id", "join_date"])
    contents = _require(
        tables,
        "learning_contents",
        ["content_id", "content_type", "difficulty", "track_name"],
    )
    if (
        (~logs["log_id"].is_first_distinct()).any()
        or (~users["user_id"].is_first_distinct()).any()
        or (~contents["content_id"].is_first_distinct()).any()
    ):
        raise ValueError(
            "학습 로그 또는 사용자·콘텐츠 ID가 중복됩니다. 동일 데이터의 CSV/JSONL은 한 번만 선택해 주세요."
        )
    if (
        not logs["user_id"].is_in(users["user_id"].to_list()).all()
        or not logs["content_id"].is_in(contents["content_id"].to_list()).all()
    ):
        raise ValueError(
            "학습 로그에 사용자·콘텐츠 기준 정보와 연결되지 않는 ID가 있습니다."
        )
    users = users.with_columns(parse_datetimes(users["join_date"]).alias("_joined"))
    if users["_joined"].is_null().any():
        raise ValueError("learning_users.join_date 날짜를 확인해 주세요.")
    logs = logs.with_columns(
        pl.col("progress_status").cast(pl.Float64, strict=False).fill_nan(None)
    )
    if (
        logs["progress_status"].is_null().any()
        or (~logs["progress_status"].is_between(0, 100)).any()
    ):
        raise ValueError(
            "Clean 학습 자료의 progress_status는 0~100 숫자여야 합니다. Noisy 자료를 Clean으로 대체하지 마세요."
        )
    logs = logs.join(
        users.select("user_id", "_joined"),
        on="user_id",
        validate="m:1",
        maintain_order="left",
    )
    end = logs["_time"].max()
    starts = logs.filter(logs["event_name"] == "course_start").clone()
    if starts.is_empty():
        raise ValueError(
            "course_start 이벤트가 없어 학습 조합의 시작점을 결정할 수 없습니다."
        )
    if starts.select(["user_id", "content_id"]).is_duplicated().any():
        raise ValueError(
            "동일 학습자×콘텐츠에 course_start가 여러 개입니다. 재수강 회차 식별 규칙이 필요합니다."
        )
    keys = ["user_id", "content_id"]
    groups = (
        logs.drop_nulls(keys)
        .group_by(keys)
        .agg(
            pl.col("_time").min().alias("first"),
            pl.col("_time").max().alias("last"),
            pl.col("_joined").first().alias("joined"),
        )
        .sort(keys)
    )
    groups = groups.join(
        starts.select(*keys, pl.col("_time").alias("start")),
        on=keys,
        how="left",
        validate="1:1",
        maintain_order="left",
    )
    valid = groups.filter(
        (pl.col("first") >= pl.col("start")) & (pl.col("start") >= pl.col("joined"))
    )
    vd = logs.join(
        valid.select(*keys, "start"),
        on=keys,
        how="inner",
        validate="m:1",
        maintain_order="left",
    )
    if valid.is_empty():
        raise ValueError("가입일·시작일·이벤트 순서를 만족하는 학습 조합이 없습니다.")
    excluded = len(groups) - len(valid)
    demand = (
        starts.filter(pl.col("_time") >= pl.col("_joined"))
        .join(contents, on="content_id", validate="m:1", maintain_order="left")
        .with_columns(pl.col("_time").dt.strftime("%Y-%m").alias("_month"))
    )
    months = sorted(demand["_month"].unique())
    window = vd.filter(pl.col("_time") <= pl.col("start") + pl.duration(days=30))
    cohort = valid.filter(pl.col("start") + pl.duration(days=30) <= end)
    follow = window.group_by(keys).agg(
        pl.col("_time").max().alias("last"),
        pl.col("progress_status").max().alias("maximum"),
        (pl.col("event_name") == "course_complete").any().alias("complete"),
    )
    follow = cohort.select(*keys, "start").join(
        follow, on=keys, how="left", validate="1:1", maintain_order="left"
    )
    follow = follow.with_columns(
        (
            ~pl.col("complete")
            & (pl.col("maximum") < 100)
            & (
                pl.col("start") + pl.duration(days=30) - pl.col("last")
                >= pl.duration(days=14)
            )
        ).alias("suspected")
    )
    notes = [
        "수요: 가입일 이후 course_start. 성과: 가입 전 시작 또는 시작 전 이벤트가 있는 학습 조합 전체를 제외합니다. 두 분모를 혼합하지 않습니다.",
        f"시간 순서 부적합 또는 시작 누락 {excluded:,}개 조합을 성과 분석에서 제외했습니다.",
        f"기준 시각은 관측 로그의 마지막 시각 {end:%Y-%m-%d %H:%M:%S}입니다. 관측되지 않은 이후 활동을 추정하지 않습니다.",
        "30일 중단 의심 = 30일 관측 가능 + 기간 내 미완료 + 최대 진도<100 + 30일 종료 직전14일 미활동. 실제 해지·학습 포기와 다릅니다.",
    ]
    if template_id == "D09-01":
        demand_rows = []
        for track, g in group_frames(demand, "track_name"):
            row = {"label": track}
            for i, m in enumerate(months):
                row[f"m{i}"] = int((g["_month"] == m).sum())
            if len(months) >= 2:
                first, last = (months[0], months[-1])
                a = int((g["_month"] == first).sum())
                b = int((g["_month"] == last).sum())
                row["change"] = round(
                    (_percent(b, len(demand.filter(demand["_month"] == last)), 6) or 0)
                    - (
                        _percent(a, len(demand.filter(demand["_month"] == first)), 6)
                        or 0
                    ),
                    2,
                )
            else:
                row["change"] = None
            row["count"] = row[f"m{len(months) - 1}"]
            demand_rows.append(row)
        if scope.get("_rule_version") == 2 and len(months) >= 2:
            _sort_demand_changes(demand_rows, f"m{len(months) - 1}")
        demand_table = _table(
            "demand",
            "분야별 수강 시작 변화",
            [("label", "분야")]
            + [(f"m{i}", m + " 시작") for i, m in enumerate(months)]
            + [("change", "처음→마지막 비중 변화 %p")],
            demand_rows,
            source + " + learning_users + learning_contents",
        )
        outcome = follow.join(
            contents, on="content_id", validate="m:1", maintain_order="left"
        )
        rows = []
        for (track, kind), g in group_frames(outcome, ["track_name", "content_type"]):
            rows.append(
                {
                    "label": f"{track} / {kind}",
                    "cohort": len(g),
                    "suspected": int(g["suspected"].sum()),
                    "count": _percent(g["suspected"].sum(), len(g), 1),
                }
            )
        outcome_table = _table(
            "outcomes",
            "분야·유형별 30일 관측 결과",
            [
                ("label", "분야 / 유형"),
                ("cohort", "관측 가능 조합"),
                ("suspected", "중단 의심"),
                ("count", "중단 의심률 %"),
            ],
            rows,
            source + " + learning_contents",
        )
        candidates = []
        for content_id, g in group_frames(outcome, "content_id"):
            if len(g) < 30:
                continue
            item = g.row(0, named=True)
            candidates.append(
                {
                    "content_id": content_id,
                    "track": item["track_name"],
                    "type": item["content_type"],
                    "cohort": len(g),
                    "suspected": int(g["suspected"].sum()),
                    "rate": _percent(g["suspected"].sum(), len(g), 1),
                }
            )
        candidates = sorted(
            candidates, key=lambda x: (-x["rate"], -x["cohort"], x["content_id"])
        )[:15]
        candidate_table = _table(
            "candidates",
            "개별 강의 개편 검토 후보",
            [
                ("content_id", "콘텐츠 ID"),
                ("track", "분야"),
                ("type", "유형"),
                ("cohort", "관측 조합"),
                ("suspected", "중단 의심"),
                ("rate", "의심률 %"),
            ],
            candidates,
            source + " + learning_contents",
            "30일 관측 30건 이상 중 의심률 내림차순·표본수 내림차순. 자동 폐강 결정이 아닙니다.",
        )
        report = _report(
            "강의 수요 및 콘텐츠 편성 전략",
            f"{logs['_time'].min():%Y-%m-%d} ~ {end:%Y-%m-%d} · 관측 수요 및 30일 코호트",
            f"가입일 이후 수강 시작 {len(demand):,}건, 검증 조합 {len(valid):,}개입니다. 30일 관측 가능 {len(follow):,}개 중 중단 의심 {int(follow['suspected'].sum()):,}개를 확인했습니다.",
            [
                _section(
                    "overview",
                    "강의 수요 및 콘텐츠 편성 전략",
                    metrics=[
                        _metric(
                            "starts",
                            "가입 후 수강 시작",
                            len(demand),
                            "건",
                            "course_start>=join_date",
                            source + " + learning_users",
                        ),
                        _metric(
                            "cohort",
                            "30일 관측 조합",
                            len(follow),
                            "건",
                            "검증 조합 중 start+30일≤최종 로그 시각",
                            source,
                        ),
                        _metric(
                            "suspected",
                            "30일 중단 의심률",
                            (
                                100 * int(follow["suspected"].sum()) / len(follow)
                                if len(follow) and scope.get("_rule_version") == 2
                                else _percent(follow["suspected"].sum(), len(follow), 1)
                            ),
                            "%",
                            "중단 의심/30일 관측가능 조합",
                            source,
                        ),
                    ],
                ),
                _section(
                    "demand",
                    "수강 수요 변화",
                    tables=[demand_table],
                    charts=[
                        _chart(
                            "demand_chart",
                            f"{months[-1]} 분야별 수강 시작",
                            "demand",
                            value_key=f"m{len(months) - 1}",
                        )
                    ],
                ),
                _section(
                    "outcomes",
                    "수요·중단 의심률에 따른 편성 판단",
                    tables=[outcome_table],
                ),
                _section("candidates", "개별 강의 개편 후보", tables=[candidate_table]),
                _section(
                    "plan",
                    "다음 강의 편성안",
                    "노출량·필수 교육 여부·제작비가 없으므로 확대·폐강은 확정하지 않습니다. AI 연결 시 관측 결과에 기반한 기획안을 작성하고, 실제 편성 결정은 표본·노출·원인 확인 후 진행합니다.",
                ),
            ],
            notes,
            [
                "원본 예시의 부트스트랩 구간·가상 강의명·수동 선정 우선순위는 자동 재현하지 않습니다. 이 PoC는 실제 관측 집계와 규칙 기반 후보를 제공합니다."
            ],
        )
        return learning_facts(
            report,
            template_id,
            logs,
            vd,
            demand,
            valid,
            follow,
            contents,
            end,
            excluded,
            users,
            scope.get("_rule_version") == 2,
        )
    state = (
        vd.sort(["_time", "log_id"])
        .group_by(keys)
        .agg(
            pl.col("_time").max().alias("last"),
            pl.col("progress_status").max().alias("maximum"),
            (pl.col("event_name") == "course_complete").any().alias("complete"),
            pl.col("progress_status").last().alias("progress"),
        )
        .sort(keys)
    )
    incomplete = state.filter(~pl.col("complete"))
    idle = (pl.lit(end) - pl.col("last")).dt.total_seconds() / 86400
    incomplete = incomplete.with_columns(
        pl.when((pl.col("progress") >= 70) & (idle >= 7))
        .then(1)
        .when(pl.col("progress").is_between(20, 70, closed="left") & (idle >= 14))
        .then(2)
        .when((pl.col("progress") < 20) & (idle >= 14))
        .then(3)
        .otherwise(0)
        .alias("priority")
    )
    eligible = incomplete.filter(pl.col("priority") > 0)
    recent = set(vd.filter(pl.col("_time") >= end - timedelta(days=7))["user_id"])
    selected = (
        eligible.filter(~pl.col("user_id").is_in(sorted(recent)))
        .sort(
            ["priority", "progress", "content_id"],
            descending=[False, True, False],
            maintain_order=True,
        )
        .unique(subset=["user_id"], keep="first", maintain_order=True)
    )
    labels = {1: "P1 완료 임박", 2: "P2 중간 정체", 3: "P3 초기 정체"}
    rows = [
        {
            "label": label,
            "count": int((selected["priority"] == p).sum()),
            "rule": {
                1: "진도≥70%, 7일 미활동",
                2: "20≤진도<70%, 14일 미활동",
                3: "진도<20%, 14일 미활동",
            }[p],
        }
        for p, label in labels.items()
    ]
    campaign = _table(
        "campaign",
        "재참여 대상 선정",
        [("label", "우선순위"), ("count", "학습자"), ("rule", "분류 규칙")],
        rows,
        source,
    )
    month_users = {
        m: set(g["user_id"])
        for m, g in group_frames(
            vd.with_columns(pl.col("_time").dt.strftime("%Y-%m").alias("_month")),
            "_month",
        )
    }
    activity = []
    for m in sorted(month_users):
        month_start = datetime.strptime(m, "%Y-%m")
        previous_month = (month_start - timedelta(days=1)).strftime("%Y-%m")
        prev = month_users.get(previous_month, set())
        activity.append(
            {
                "label": m,
                "count": len(month_users[m]),
                "retained": len(month_users[m] & prev) if prev else None,
                "rate": _percent(len(month_users[m] & prev), len(prev), 1)
                if prev
                else None,
            }
        )
    at = _table(
        "activity",
        "월간 활동 유지 현황",
        [
            ("label", "월"),
            ("count", "활성 학습자"),
            ("retained", "직전 월과 중복"),
            ("rate", "직전 월 대비 유지율 %"),
        ],
        activity,
        source,
        "시간 순서가 검증된 학습 조합의 모든 활동 기준. 실제 해지율이 아닙니다.",
    )
    selected_view = selected.head(30).with_columns(
        pl.col("priority").replace_strict(labels, return_dtype=pl.String).alias("label")
    )
    candidate_table = _table(
        "candidates",
        "후보 학습자·강의 예시",
        [
            ("user_id", "학습자 ID"),
            ("content_id", "선정 콘텐츠"),
            ("label", "우선순위"),
            ("progress", "최신 진도 %"),
            ("last", "최종 활동"),
        ],
        selected_view.select(
            ["user_id", "content_id", "label", "progress", "last"]
        ).to_dicts(),
        source,
        "우선순위순 상위 30명만 표시. 각 학습자에게 한 강의를 배정하며 실제 안내는 발송하지 않습니다.",
    )
    report = _report(
        "학습자 이탈 및 재참여 전략",
        f"{end:%Y-%m-%d %H:%M:%S} 기준 · 관측된 마지막 시각",
        f"미완료 학습 조합 {len(incomplete):,}개 중 최근 7일 활동자를 제외하고 {len(selected):,}명에게 1인 1강의를 선정했습니다. P1 완료 임박은 {int((selected['priority'] == 1).sum()):,}명입니다.",
        [
            _section(
                "overview",
                "학습자 유지 현황",
                metrics=[
                    _metric(
                        "incomplete",
                        "미완료 학습 조합",
                        len(incomplete),
                        "건",
                        "검증 조합 중 course_complete 미관측",
                        source,
                    ),
                    _metric(
                        "users",
                        "미완료 학습자",
                        unique_count(incomplete["user_id"]),
                        "명",
                        "미완료 조합의 고유 user_id",
                        source,
                    ),
                    _metric(
                        "p1",
                        "1차 캠페인 후보",
                        (selected["priority"] == 1).sum(),
                        "명",
                        "최근7일 활동 제외 + P1 우선 + 1인1강의",
                        source,
                    ),
                ],
                tables=[at],
                charts=[_chart("activity_chart", "월간 활성 학습자", "activity")],
            ),
            _section(
                "selection",
                "재참여 대상 선정",
                tables=[campaign, candidate_table],
                charts=[_chart("campaign_chart", "우선순위별 선정 학습자", "campaign")],
            ),
            _section(
                "operations",
                "운영 시 확인사항",
                "발송 전 최신 학습 상태·수료·수신 동의를 확인합니다. 이 PoC는 후보만 생성하며 안내를 발송하지 않습니다.",
            ),
            _section(
                "experiment",
                "효과 검증 및 확대 조건",
                "실제 개입 전후 재개율·완료율과 수신 거부를 수집합니다. 데이터에 개입 배정과 캠페인 실행 결과가 없어 캠페인 효과나 목표 달성을 산출하지 않습니다.",
            ),
        ],
        notes
        + [
            "최근 7일에 다른 검증 학습 활동이 있으면 캠페인에서 제외합니다. P1→P2→P3, 같은 우선순위는 진도가 높은 강의→content_id 순으로 1인1강의 선정."
        ],
        [
            "예시 보고서의 사후 7일 재개율 구간과 가정 기반 검정력 계산은 이 PoC에서 실행하지 않습니다."
        ],
    )
    return learning_facts(
        report,
        template_id,
        logs,
        vd,
        demand,
        valid,
        follow,
        contents,
        end,
        excluded,
        users,
        scope.get("_rule_version") == 2,
    )


def build(template_id: str, tables: dict[str, pl.DataFrame], scope: dict) -> dict:
    if template_id.startswith("D05-"):
        return seed_drafts(_smartwork(template_id, tables, scope), template_id)
    if template_id.startswith("D06-"):
        return seed_drafts(_exhibition(template_id, tables, scope), template_id)
    if template_id.startswith("D09-"):
        return seed_drafts(_learning(template_id, tables, scope), template_id)
    raise ValueError(f"지원하지 않는 학습·전시 양식입니다: {template_id}")
