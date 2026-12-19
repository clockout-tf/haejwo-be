"""Source-derived display facts for the seven registered audit and FinOps forms.

Examples are never imported. Observation, a policy assumption and a proposed action
are kept distinct. Monetary arithmetic remains integer/Decimal until presentation.
"""

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal

import polars as pl

from app.modules.report.numeric_display import format_numeric_value

from .fact_helpers import pct, table

D11_01_DISCLOSURE_GROUPS = {
    "overall_cost_summary": frozenset({"overview", "months"}),
    "project_costs": frozenset({"projects"}),
    "service_costs": frozenset({"services", "display-evidence"}),
    "other_details": frozenset({"teams", "environments", "skus", "tags"}),
}


def d11_01_visible_section_ids(disclosure_group_ids: set[str]) -> set[str]:
    """Map recipient disclosure groups to the unchanged D11-01 output sections."""
    return {
        section_id
        for group_id in disclosure_group_ids
        for section_id in D11_01_DISCLOSURE_GROUPS.get(group_id, ())
    }


def key(page, line):
    return f"p{page:02}_line{line:03}"


def d10_02_request_id_short_lookup(evidence_rows: list[dict]) -> list[dict]:
    """Project the source request key to the source form's 8-character display."""
    return [
        {
            "request": row["request"],
            "request_id_short": row["request"][:8],
        }
        for row in evidence_rows
    ]


def money(value):
    return (
        f"{format_numeric_value(value, thousands_separator=True)}"
        if value is not None
        else "비교 자료 없음"
    )


def signed(value):
    return (
        f"{format_numeric_value(value, thousands_separator=True, show_positive_sign=True)}"
        if value is not None
        else "비교 자료 없음"
    )


def percent(value):
    return f"{format_numeric_value(value)}%" if value is not None else "비교 자료 없음"


def audit_facts(tid, full, current, stats, days, calendar, users, resources, profile):
    fields = {}
    extra = []
    drafts = {}

    def put(p, n, v):
        fields[key(p, n)] = str(v)

    def draft(p, n, v):
        drafts[key(p, n)] = v

    def add(name, rows):
        cols = (
            [(k, k) for k in rows[0]]
            if rows
            else [("label", "label"), ("count", "count")]
        )
        extra.append(
            table(
                name, name, cols, rows, "audit_access_logs + labels + users + resources"
            )
        )

    count = len(current)
    abnormal = int(current["_abnormal"].sum())
    normal = current.filter(~pl.col("_abnormal"))
    bad = current.filter(pl.col("_abnormal"))
    success = int(current["_success"].sum())
    fail = count - success
    normalfail = int((~normal["_success"]).sum())
    badsuccess = int(bad["_success"].sum())
    scenario_names = {
        "burst_failed_login": "반복 로그인 실패",
        "after_hours_access": "비업무시간 접근",
        "privilege_escalation": "권한 상승",
    }
    scenarios = []
    for name, label in scenario_names.items():
        g = bad.filter(pl.col("scenario_type") == name)
        scenarios.append(
            {
                "label": label,
                "count": len(g),
                "share": pct(len(g), abnormal),
                "success": int(g["_success"].sum()),
                "fail": int((~g["_success"]).sum()),
            }
        )
    add("audit-distribution", scenarios)
    add(
        "audit-normal",
        [{"label": "정상", "count": len(normal)}, {"label": "이상", "count": len(bad)}],
    )
    missing = [d for d in calendar if d not in {r["date"] for r in days}]
    span = f"{current['_day'].min()} ~ {current['_day'].max()}"
    for p in range(1, 6):
        put(p, 4, f"{span} · KST · 관측 {len(days)}일")
    if tid == "D10-01":
        put(
            1,
            7,
            f"{len([c for c in current.columns if c in ['request_id', 'timestamp', 'user_id', 'resource_id', 'action', 'result', 'fail_reason', 'auth_method', 'role_before', 'role_after', 'ip_address', 'user_agent']])}개 원본 컬럼",
        )
        share = Decimal(abnormal) * 100 / count if count else None
        put(
            1,
            10,
            f"전체의 {format_numeric_value(share, fixed_decimals=2)}%"
            if share is not None
            else "미관측",
        )
        put(
            1,
            13,
            f"{users['department'].n_unique()}개 부서 / {users['base_role'].n_unique()}개 역할",
        )
        put(1, 16, f"{resources['resource_type'].n_unique()}개 시스템 유형")
        for n, row in zip(
            [22, 25, 28, 31], [profile[2], profile[0], profile[3], profile[1]]
        ):
            relation = ""
            if n == 31:
                same_count = profile[0]["rows"] == profile[1]["rows"]
                unique_keys = (
                    not profile[0]["duplicate_keys"]
                    and not profile[1]["duplicate_keys"]
                )
                relation = " / 1:1" if same_count and unique_keys else " / 1:1 미확인"
            put(1, n, f"{row['rows']:,}행 × {row['columns']}열{relation}")
        for n, row in zip([41, 46, 51, 56], profile):
            put(1, n, row["duplicate_keys"])
        put(
            1,
            58,
            f"로그 {count:,}건의 라벨·사용자·자원 연결 검증 통과. 원본 키 중복과 미연결은 생성 전에 검사합니다.",
        )
        put(
            1,
            59,
            f"현재 범위 사용자 {current['user_id'].n_unique():,}명 / 자원 {current['resource_id'].n_unique():,}개",
        )
        rawcols = [
            "request_id",
            "timestamp",
            "user_id",
            "resource_id",
            "action",
            "result",
            "auth_method",
            "ip_address",
            "user_agent",
        ]
        nulls = sum(current[c].null_count() for c in rawcols)
        put(
            1,
            73,
            f"기타 원본 필수 열 결측 {nulls:,}개. 조건부 결측은 보존하며 수집 방식은 제공 자료로 확정할 수 없습니다.",
        )
        put(
            2,
            4,
            f"로그 단위 이상 라벨 {format_numeric_value(pct(abnormal, count))}% · 실제 사고 여부를 뜻하지 않음",
        )
        put(2, 9, "로그 수 기준")
        for ri, row in enumerate(scenarios):
            share = row["share"]
            share_text = (
                f"{format_numeric_value(share, fixed_decimals=2)}%"
                if share is not None
                else "비교 자료 없음"
            )
            put(2, 23 + ri * 5, share_text)
            put(2, 25 + ri * 5, f"{row['fail']:,}")
        actions = Counter(current["action"].to_list())
        reasons = Counter(x for x in current["fail_reason"].to_list() if x)
        add(
            "audit-actions",
            [{"label": k, "count": v} for k, v in actions.most_common()],
        )
        add(
            "audit-fail-reasons",
            [{"label": k, "count": v} for k, v in reasons.most_common()],
        )
        put(
            2,
            53,
            f"전체 실패 {fail:,}건 중 정상 라벨 실패 {normalfail:,}건({percent(pct(normalfail, fail))}). 실패 여부만으로 사고를 판단하지 않습니다.",
        )
        put(
            2,
            54,
            f"성공한 이상 라벨 {badsuccess:,}건은 접근 목적과 승인 증적을 확인합니다.",
        )
        burst = scenarios[0]["count"]
        put(2, 57, f"{burst:,}")
        put(2, 60, f"{stats['burst_events']:,}")
        put(
            2,
            63,
            f"{format_numeric_value(100 - pct(stats['burst_events'], burst))}%"
            if burst
            else "해당 없음",
        )
        put(2, 64, "실제 절감 시간 아님")
        put(
            2,
            65,
            "동일 KST 날짜·사용자·IP를 시간순으로 정렬하고 인접 실패 간격이 5분을 넘으면 새 사건으로 분리합니다.",
        )
        put(
            2,
            66,
            "날짜 경계에서 사건을 나눕니다. 실제 운영에서는 정답 라벨 대신 탐지 결과를 입력합니다.",
        )
        monthly = []
        for m in sorted(current["_month"].unique().to_list()):
            g = current.filter(pl.col("_month") == m)
            monthly.append(
                {
                    "month": m,
                    **{k: int((g["scenario_type"] == k).sum()) for k in scenario_names},
                }
            )
        add("audit-monthly-stacked", monthly)
        hourly = []
        for h in range(24):
            g = current.filter(pl.col("_time").dt.hour() == h)
            hourly.append(
                {
                    "hour": f"{h:02}",
                    "normal": int((~g["_abnormal"]).sum()),
                    **{k: int((g["scenario_type"] == k).sum()) for k in scenario_names},
                }
            )
        add("audit-hourly-all", hourly)
        put(
            3,
            4,
            f"{len(calendar)}개 달력일 · 관측 {len(days)}일 · 미관측 {len(missing)}일",
        )
        put(3, 6, "막대: 이상 유형별 건수")
        put(3, 57, "상단: 정상 / 하단: 이상 라벨")
        weekend = current.filter(pl.col("_time").dt.weekday() >= 6)
        weekday = current.filter(pl.col("_time").dt.weekday() < 6)
        put(
            3,
            84,
            f"주말 관측 {weekend['_day'].n_unique()}일, 로그 {len(weekend):,}건, 이상 비율 {percent(pct(int(weekend['_abnormal'].sum()), len(weekend)))}.",
        )
        put(
            3,
            85,
            f"평일 이상 비율 {percent(pct(int(weekday['_abnormal'].sum()), len(weekday)))}. 작은 분모와 정상 로그 부재를 위험 급증으로 해석하지 않습니다.",
        )
        put(3, 86, "미관측 날짜: " + (", ".join(missing) if missing else "없음"))
        put(4, 6, "중요 자원 이상 성공 내림차순")
        put(4, 56, "정상 / 이상 라벨 비교 (%)")
        mismatch = []
        for label, metric_key, col, master in [
            ("기본 IP 불일치", "ip_address", "ip_address", "home_ip"),
            ("기본 User-Agent 불일치", "user_agent", "user_agent", "user_agent_master"),
            (
                "기본 인증 방식 불일치",
                "auth_method",
                "auth_method",
                "default_auth_method",
            ),
        ]:
            vals = []
            for g in [normal, bad]:
                valid = g.filter(
                    pl.col(col).is_not_null() & pl.col(master).is_not_null()
                )
                vals.append(pct(int((valid[col] != valid[master]).sum()), len(valid)))
            mismatch.append(
                {
                    "label": label,
                    "metric_key": metric_key,
                    "normal": vals[0],
                    "abnormal": vals[1],
                }
            )
        add("audit-environment", mismatch)
        add(
            "audit-environment-bars",
            [
                {
                    "label": r["label"] + " · " + label,
                    "metric_key": r["metric_key"],
                    "state": state,
                    "state_label": label,
                    "value": r[k],
                }
                for r in mismatch
                for k, label, state in [
                    ("normal", "정상", "normal"),
                    ("abnormal", "이상", "abnormal"),
                ]
            ],
        )
        for row, nums in zip(mismatch, [(59, 61), (64, 66), (69, 71)]):
            put(4, nums[0], percent(row["normal"]))
            put(4, nums[1], percent(row["abnormal"]))
        priv = bad.filter(
            (pl.col("scenario_type") == "privilege_escalation") & pl.col("_success")
        )
        put(4, 74, len(priv))
        put(
            4,
            75,
            f"{scenarios[2]['count']:,}건 중 {percent(pct(len(priv), scenarios[2]['count']))}",
        )
        put(4, 77, int((priv["role_after"] == "Admin").sum()))
        put(4, 78, "이상 성공 권한 변경")
        put(4, 80, stats["important_priv"])
        put(4, 81, "승인 증적 확인 필요")
        normalip = int((normal["ip_address"] != normal["home_ip"]).sum())
        normalua = int((normal["user_agent"] != normal["user_agent_master"]).sum())
        put(
            4,
            82,
            f"이상 관련 사용자 {bad['user_id'].n_unique():,}명. 정상 IP 변화도 {normalip:,}건으로 단독 위험 판단에 사용하지 않습니다.",
        )
        put(
            4,
            83,
            f"정상 User-Agent 불일치 {normalua:,}건. 자료 생성 방식과 운영 분포의 차이를 검토해야 합니다.",
        )
        draft(
            4,
            85,
            "검토 제안: 중요 자원 성공과 권한 상승의 승인 증적을 소유팀 및 IAM 담당자와 확인합니다.",
        )
        put(5, 4, "일·월·분기 보고서에 동일한 KST 위험도 정의 적용")
        put(5, 6, "기획 가중치 · 사고 확률 아님")
        put(5, 26, f"관측 {len(days)}일 기준")
        levels = Counter(d["level"] for d in days)
        for n, label in [(28, "낮음"), (30, "주의"), (32, "높음"), (34, "심각")]:
            put(5, n, str(levels[label]) + "일")
        put(5, 36, str(len(missing)) + "일")
        add(
            "audit-risk-levels",
            [
                {"label": label, "count": levels[label]}
                for label in ["낮음", "주의", "높음", "심각"]
            ]
            + [{"label": "미평가", "count": len(missing)}],
        )
        maxday = max(days, key=lambda r: (r["score"], -int(r["date"].replace("-", ""))))
        put(
            5,
            37,
            f"평균 {format_numeric_value(stats['risk'])}점, 최고 {maxday['score']}점({maxday['date']}). 높음 이상 {stats['high_days']}일, 심각 {stats['critical_days']}일.",
        )
        put(
            5,
            38,
            f"최대 원점수 {max(d['raw_score'] for d in days)}점에 일일 100점 상한을 적용합니다. 업무량으로 정규화한 사고 확률은 아닙니다.",
        )
        for n, v in [
            (43, "실시간 규칙·모델 탐지 결과 연동"),
            (45, "IAM 승인·직무별 허용 권한 확인"),
            (47, "수집 누락·주말 활동·세션 연결 확인"),
            (49, "사고 이력·오탐 비용·처리량으로 조정"),
            (51, "가명 ID·최소 권한·보존 정책 확인"),
        ]:
            draft(5, n, "검토 제안: " + v)
        put(
            5,
            52,
            "일간은 전일·직전 30개 달력일 관측 평균, 월·분기는 직전 동일 기간과 비교합니다.",
        )
        put(
            5,
            53,
            "위험도와 대응 우선순위는 기획 규칙입니다. 승인·실행 완료 상태는 원본에 없습니다.",
        )
    else:
        period = (
            current["_day"].min()
            if tid == "D10-02"
            else current["_month"].min()
            if tid == "D10-03"
            else f"{current['_time'].min().year}-Q{(current['_time'].min().month - 1) // 3 + 1}"
        )
        put(
            1,
            2,
            ("DAILY RISK BRIEF" if tid == "D10-02" else "RISK MANAGEMENT")
            + " | "
            + period,
        )
        risk = stats["risk"]
        grade = (
            "낮음"
            if risk < 25
            else "주의"
            if risk < 50
            else "높음"
            if risk < 75
            else "심각"
        )
        put(1, 7, grade if tid == "D10-02" else f"관측 {len(days)}/{len(calendar)}일")
        put(1, 10, f"사용자 {current['user_id'].n_unique():,}명")
        if tid == "D10-02":
            share = Decimal(abnormal) * 100 / count if count else None
            put(
                1,
                13,
                f"전체의 {format_numeric_value(share, fixed_decimals=2)}%"
                if share is not None
                else "미관측",
            )
        else:
            put(1, 13, f"전체의 {format_numeric_value(pct(abnormal, count))}%")
        put(1, 16, f"권한 상승 성공 {stats['important_priv']}건 포함")
        put(1, 21, "KST · 로그 수 기준" if tid == "D10-02" else "미관측일은 미평가")
        if tid == "D10-02":
            put(1, 43, "일일 상한 적용 전 원점수")
            put(
                1,
                68,
                "중요 자원 이상 성공은 유형별 점수에 가중하며 일일 합계에 상한을 적용합니다.",
            )
            put(1, 70, "위험점 내림차순 · 시각 오름차순")
            draft(
                1,
                108,
                "자원 검토: 중요 자원 접근 목적과 승인 이력을 소유팀에 확인합니다.",
            )
            draft(1, 109, "사용자 검토: 반복 실패 사건의 계정·접속 환경을 확인합니다.")
            put(
                1,
                110,
                "라벨은 사후 분석 기준입니다. 탐지·차단·담당자 조치 완료를 의미하지 않습니다.",
            )
            put(1, 111, "출처: 원본 CSV 4종 · KST · 승인 증적 별도 확인")
        else:
            comp = 35 if tid == "D10-03" else 33
            judgment = 77 if tid == "D10-03" else 75
            put(1, comp, "달력 기준 직전 동일 기간")
            put(
                1,
                judgment,
                f"중요 자원 이상 성공 {stats['important']}건, 이상 권한 상승 성공 {stats['priv_success']}건의 승인 이력을 우선 확인합니다.",
            )
            put(
                1,
                judgment + 1,
                "관측일 평균과 절대 사건량을 함께 비교하며 원인을 자료 없이 확정하지 않습니다.",
            )
            put(2, 6, "일일 상한 적용 전 원점수")
            put(2, 32, "중요 자원 이상 성공 내림차순")
            put(2, 82, "일일 위험도 상위 · 동률 날짜 오름차순")
            for n, v in [
                (
                    120,
                    "검토 제안: 소유팀과 중요 자원 접근·권한 변경의 승인 증적을 확인합니다.",
                ),
                (
                    121,
                    "검토 제안: 반복 로그인 실패를 사건 단위로 묶어 계정별 처리 상태를 확인합니다.",
                ),
                (
                    122,
                    "검토 제안: 누락된 관측일의 수집 상태와 위험 가중치 적용 기준을 확인합니다.",
                ),
            ]:
                draft(2, n, v)
            if tid == "D10-04":
                put(2, 123, "조치 완료 여부는 원본 자료에 없습니다.")
            n = 123 if tid == "D10-03" else 124
            put(
                2,
                n,
                "일일 점수 상한 100 · 관측일 평균 · 정답 라벨 기반 사후 분석 · 실제 사고 확정 아님",
            )
            put(2, n + 1, "출처: 원본 CSV 4종 · KST")
    return {"audit_fields": fields}, extra, drafts


def finops_facts(
    tid,
    raw,
    current,
    month,
    total,
    current_daily,
    days_in_month,
    sections,
    verification,
):
    from .finops_precision import cost, is_exact, table

    fields = {}
    extra = []
    drafts = {}

    def put(p, n, v):
        fields[key(p, n)] = str(v)

    def draft(p, n, v):
        drafts[key(p, n)] = v

    def gettab(name):
        return next(t for s in sections for t in s["tables"] if t["id"] == name)["rows"]

    def add(name, rows):
        extra.append(
            table(
                name,
                name,
                [(k, k) for k in rows[0]]
                if rows
                else [("label", "label"), ("value", "value")],
                rows,
                "finops_billing_raw",
            )
        )

    for p in [1, 2]:
        put(p, 1, f"{month} | {p}/2")
        put(
            p,
            4,
            "출처: finops_billing_raw · finops_cost_mart_daily | 원본 cost 단위 (통화 미상)",
        )
        put(p, 5, f"{p} / 2")
        if p == 2:
            put(
                p,
                2,
                f"{month} "
                + {
                    "D11-01": "비용 개요 보고서",
                    "D11-02": "이상 비용 분석 보고서",
                    "D11-03": "비용 최적화 보고서",
                }[tid],
            )
    if tid == "D11-01":
        add(
            "finops-service-daily",
            [
                {
                    "label": r["label"],
                    "cost": r["cost"] / days_in_month
                    if is_exact()
                    else round(r["cost"] / days_in_month, 2),
                }
                for r in gettab("finops-services")
            ],
        )
        put(2, 37, f"달력 {days_in_month}일 기준 · 원본 cost 단위")
        draft(
            1, 56, "검토 제안: 서비스별 비용 변화와 사용량·가격 정책을 함께 확인합니다."
        )
        put(1, 57, "청구서·통화·세금은 별도 확인 대상입니다.")
        draft(
            2,
            79,
            "검토 제안: 누락 태그의 소유팀을 확인한 뒤 비용 배분 기준을 정리합니다.",
        )
        draft(2, 80, "검토 제안: 월간 비교는 관측 범위와 달력일 수를 함께 확인합니다.")
        put(
            2,
            81,
            f"원장 {verification['raw_rows']:,}행 · 마트 {verification['mart_rows']:,}행 · 원장/마트 합계 차이 {format_numeric_value(verification['total_cost_4dp'] - verification['mart_total_cost_4dp'])}",
        )
        put(2, 82, "통화·외부 청구서 대사 미제공")
    elif tid == "D11-02":
        detection = gettab("finops-anomaly-days")
        evaluated = [r for r in detection if r["baseline"] is not None]
        ordered = sorted(evaluated, key=lambda r: (-r["excess"], r["date"]))
        target = ordered[0] if ordered else None
        maxday = max(detection, key=lambda r: (r["actual"], r["date"]))
        put(1, 8, f"평가 가능 {len(evaluated)}/{len(detection)}일")
        put(1, 14, maxday["date"][5:])
        put(1, 16, "임계선 = max(기준 × 1.20, 기준 + 500) · 직전 동일요일 4주")
        put(1, 35, "실제 − 기준 · 과거 4주 부족일은 미평가")
        candidates = verification["candidate_days"]
        put(
            1,
            73,
            f"평가 {len(evaluated)}일 · 탐지 후보 {candidates}일. "
            + (
                "후보일은 변경·사용량·청구 근거를 조사합니다."
                if candidates
                else "미충족은 비용 적정성의 확정이 아닙니다."
            ),
        )
        if target:
            day = target["date"]
            prior = [
                (datetime.fromisoformat(day) - timedelta(days=7 * i)).strftime(
                    "%Y-%m-%d"
                )
                for i in [1, 2, 3, 4]
            ]
            actual = raw.filter(pl.col("_day") == day)
            before = raw.filter(pl.col("_day").is_in(prior))

            def contribution(columns):
                a = {
                    tuple(row[c] for c in columns): int(row["sum"])
                    for row in actual.group_by(columns)
                    .agg(pl.col("_cost_units").sum().alias("sum"))
                    .iter_rows(named=True)
                }
                b = {
                    tuple(row[c] for c in columns): Decimal(row["sum"]) / 4
                    for row in before.group_by(columns)
                    .agg(pl.col("_cost_units").sum().alias("sum"))
                    .iter_rows(named=True)
                }
                rows = [
                    {
                        **dict(zip(columns, k)),
                        "baseline": cost(b.get(k, 0)),
                        "actual": cost(a.get(k, 0)),
                        "delta": cost(Decimal(a.get(k, 0)) - b.get(k, 0)),
                    }
                    for k in set(a) | set(b)
                ]
                return sorted(
                    rows, key=lambda r: (-r["delta"], str([r[c] for c in columns]))
                )

            services = contribution(["service"])
            skus = contribution(["sku"])
            projects = contribution(["project_id"])
            res = contribution(["resource_id", "project_id", "sku"])
            add("finops-day-service-contributions", services)
            add("finops-day-sku-contributions", skus)
            add("finops-day-resource-contributions", res[:3])
            put(2, 6, day + " | " + target["status"])
            put(
                2,
                7,
                f"{signed(target['excess'])} ({format_numeric_value(target['increase'], show_positive_sign=True)}%)",
            )
            put(
                2,
                8,
                f"기준 {money(target['baseline'])} → 실제 {money(target['actual'])} | 최대 증가 프로젝트 {projects[0]['project_id']} ({signed(projects[0]['delta'])})",
            )
            for i in range(3):
                put(
                    2,
                    11 + i * 2,
                    signed(services[i]["delta"]) if i < len(services) else "해당 없음",
                )
            for i in range(4):
                put(2, 17 + i * 2, skus[i]["sku"] if i < len(skus) else "해당 없음")
                put(
                    2,
                    18 + i * 2,
                    signed(skus[i]["delta"]) if i < len(skus) else "해당 없음",
                )
            for i in range(3):
                row = res[i] if i < len(res) else {}
                for j, col in enumerate(
                    ["resource_id", "project_id", "sku", "baseline", "actual", "delta"]
                ):
                    v = row.get(col)
                    put(
                        2,
                        32 + i * 6 + j,
                        (
                            "해당 없음"
                            if v is None
                            else money(v)
                            if col in ["baseline", "actual"]
                            else signed(v)
                            if col == "delta"
                            else v
                        ),
                    )
            top = res[0]
            history = raw.filter(
                (pl.col("resource_id") == top["resource_id"]) & (pl.col("_day") <= day)
            )

            def candidate(c):
                vs = sorted(
                    {
                        str(v).strip()
                        for v in history[c].drop_nulls().to_list()
                        if str(v).strip()
                    }
                )
                return vs[0] if len(vs) == 1 else "태그 확인 필요"

            put(
                2,
                50,
                "최대 증가 리소스 담당 후보: "
                + " / ".join(candidate(c) for c in ["tag_team", "tag_env", "region"])
                + " · 소유권 확인 필요",
            )
            aa = actual.filter(
                (pl.col("resource_id") == top["resource_id"])
                & (pl.col("sku") == top["sku"])
            )
            bb = before.filter(
                (pl.col("resource_id") == top["resource_id"])
                & (pl.col("sku") == top["sku"])
            )

            def usage(rows):
                return sum(
                    (
                        Decimal(str(value))
                        for value in rows["usage_amount"].drop_nulls().to_list()
                    ),
                    Decimal(0),
                )

            put(
                2,
                51,
                f"동일 리소스·SKU 사용량: {format_numeric_value(usage(bb) / 4, thousands_separator=True)} → {format_numeric_value(usage(aa), thousands_separator=True)} · 단위 미상",
            )
        else:
            put(2, 6, "과거 동일요일 4주 자료 부족")
            put(2, 7, "미평가")
            put(
                2,
                8,
                "평가 가능한 관찰일이 없어 서비스·SKU·리소스 기여도를 계산할 수 없습니다.",
            )
            for n in [11, 13, 15, *range(17, 25), *range(32, 50), 50, 51]:
                put(2, n, "평가 자료 없음")
            for name in [
                "finops-day-service-contributions",
                "finops-day-sku-contributions",
                "finops-day-resource-contributions",
            ]:
                add(name, [])
        for i in range(3):
            r = ordered[i] if i < len(ordered) else None
            put(
                2,
                55 + i * 2,
                f"{r['date'][5:]} ({format_numeric_value(r['increase'], show_positive_sign=True)}%) {r['status']}"
                if r
                else "평가 자료 없음",
            )
            put(2, 56 + i * 2, signed(r["excess"]) if r else "해당 없음")
        maximum_actual = format_numeric_value(
            maxday["actual"], fixed_decimals=2, thousands_separator=True
        )
        if maxday["baseline"] is None:
            maximum_note = (
                f"{maxday['date'][5:]} 실제 {maximum_actual} / 기준 비교 불가 / 순초과 미평가. "
                "과거 데이터 부족으로 평가하지 못했습니다."
            )
        else:
            maximum_baseline = format_numeric_value(
                maxday["baseline"], fixed_decimals=2, thousands_separator=True
            )
            maximum_excess = format_numeric_value(
                maxday["excess"],
                fixed_decimals=2,
                thousands_separator=True,
                show_positive_sign=True,
            )
            maximum_note = (
                f"{maxday['date'][5:]} 실제 {maximum_actual} / 기준 {maximum_baseline} "
                f"/ 순초과 {maximum_excess}. "
                "일별 총비용 기준이며 서비스 단위 이상은 별도 규칙이 필요합니다."
            )
        put(2, 62, maximum_note)
        draft(
            2,
            64,
            "검토 제안: 변경 이력·사용량·태그·요금 근거를 확인해 증가 원인을 설명합니다.",
        )
        put(2, 65, "임계치 미충족만으로 조사를 종료하지 않습니다.")
        put(
            2,
            66,
            "기여도는 관찰일과 직전 동일요일 4주 평균의 차이입니다. 실제 원인·낭비·담당자 확정은 별도 검토입니다.",
        )
    else:
        s = gettab("finops-scenarios")[1]
        storage_units = int(
            current.filter(
                (pl.col("service") == "CloudStorage") & (pl.col("sku") == "standard")
            )["_cost_units"].sum()
        )
        compute_units = int(
            current.filter(
                pl.col("service").is_in(["AmazonEC2", "ManagedDB"])
                & pl.col("tag_env").is_in(["Dev", "Stage"])
            )["_cost_units"].sum()
        )
        storage_save = Decimal(storage_units) * Decimal(".10")
        compute_save = Decimal(compute_units) * Decimal(".15")
        after_storage = cost(Decimal(total) - storage_save)
        add(
            "finops-scenario-parts",
            [
                {
                    "label": r["label"],
                    "storage": cost(
                        Decimal(storage_units) * Decimal(str(r["storage_rate"])) / 100
                    ),
                    "compute": cost(
                        Decimal(compute_units) * Decimal(str(r["compute_rate"])) / 100
                    ),
                    "saving_label": format_numeric_value(
                        r["saving"], fixed_decimals=2, thousands_separator=True
                    ),
                    "share_label": (
                        f"{format_numeric_value(r['share'], fixed_decimals=2)}%"
                        if r["share"] is not None
                        else "비교 자료 없음"
                    ),
                    "rate_label": (
                        f"{format_numeric_value(r['storage_rate'])}% / "
                        f"{format_numeric_value(r['compute_rate'])}%"
                    ),
                }
                for r in gettab("finops-scenarios")
            ],
        )
        add(
            "finops-cost-before-after",
            [
                {
                    "label": "당월 비용",
                    "cost": cost(total),
                    "start": 0,
                    "end": cost(total),
                },
                {
                    "label": "스토리지 가정 절감",
                    "cost": -cost(storage_save),
                    "start": cost(total),
                    "end": after_storage,
                },
                {
                    "label": "컴퓨팅·DB 가정 절감",
                    "cost": -cost(compute_save),
                    "start": after_storage,
                    "end": s["after"],
                },
                {
                    "label": "가정 적용 후",
                    "cost": s["after"],
                    "start": 0,
                    "end": s["after"],
                },
            ],
        )
        # Full baseline is the entire monthly cost, not only the two candidate pools.
        put(1, 42, money(cost(total)))
        put(
            1,
            37,
            f"{s['label']} 시나리오 · standard "
            f"{format_numeric_value(s['storage_rate'])}% / Dev·Stage EC2·DB "
            f"{format_numeric_value(s['compute_rate'])}%",
        )
        draft(
            1,
            51,
            "검토 제안: 접근·보존기간·가용성·전환 비용을 확인한 뒤 적용 범위를 결정합니다.",
        )
        put(1, 52, "실제 절감·성능 유지·실행 완료를 의미하지 않습니다.")
        put(
            2,
            50,
            f"복원 후보: {verification['tag_recovery_candidates']:,}/"
            f"{verification['tag_incomplete_records']:,}건 "
            f"({format_numeric_value(verification['tag_recovery_cost'], fixed_decimals=2, thousands_separator=True)}). "
            "월말까지 관측된 리소스별 일관 태그 기반입니다.",
        )
        put(2, 51, "실제 태그 변경 전 소유팀 확인이 필요합니다.")
        for n, v in [
            (56, "P0 · 스토리지"),
            (59, "P1 · DevOps/DBA"),
            (62, "P0 · FinOps"),
        ]:
            put(2, n, v + " (제안)")
        for n, v in [
            (57, "검토 제안: 보존기간과 접근 패턴 확인"),
            (58, "소유팀 승인·전환비 검토"),
            (60, "검토 제안: 비운영 자원 사용률 확인"),
            (61, "가용성·성능 영향 확인"),
            (63, "검토 제안: 누락 태그 소유팀 확인"),
            (64, "태그 변경 증적·배분 기준 확인"),
        ]:
            draft(2, n, v)
        put(
            2,
            65,
            "가정 절감은 청구서 절감 보장이 아니며 미제공 사용률을 추정하지 않습니다.",
        )
    return fields, extra, drafts
