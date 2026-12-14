"""D10-03 risk summaries over matched access log references."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from zoneinfo import ZoneInfo

from app.core.contracts import digest
from app.core.exceptions import require
from app.modules.report.calculations import (
    CalculatedFacts,
    PreparedInput,
    normalize_input,
)
from app.modules.report.flow_body import validate_inline
from app.platform.storage.files import sha

MODULE = ("d10-03", 1)
ROLES = ("audit_access_logs", "audit_log_labels", "audit_users", "audit_resources")
TIMEZONE = ZoneInfo("Asia/Seoul")
BURST = "burst_failed_login"
AFTER_HOURS = "after_hours_access"
ESCALATION = "privilege_escalation"
LABELS = {
    BURST: "반복 로그인 실패",
    AFTER_HOURS: "비업무시간 접근",
    ESCALATION: "권한 상승",
}


@dataclass
class Risk:
    daily: dict[date, Counter] = field(default_factory=lambda: defaultdict(Counter))
    kinds: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    systems: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    users: set[str] = field(default_factory=set)
    abnormal_users: set[str] = field(default_factory=set)
    request_ids: list[str] = field(default_factory=list)

    def summarize(self) -> dict:
        observed = len(self.daily)
        total = sum(self.daily.values(), Counter())
        return {
            "observed_days": observed,
            "avg_daily_risk": Decimal(
                sum(min(day["raw"], 100) for day in self.daily.values())
            )
            / observed
            if observed
            else None,
            "access_count": total["access"],
            "anomaly_count": total["abnormal"],
            "anomaly_rate": _rate(total["abnormal"], total["access"]),
            "important_success": total["important"],
            "important_privilege_success": total["important_priv_success"],
            "anomaly_user_count": len(self.abnormal_users),
            "unique_users": len(self.users),
        }


def _points(kind: str, success: bool, new_group: bool) -> int:
    if kind == BURST:
        return 2 if new_group else 0
    if kind == AFTER_HOURS:
        return 5 if success else 3
    if kind == ESCALATION:
        return 10 if success else 5
    return 0


def _measure(
    logs: list[dict], labels: dict, resources: dict, start: date, end: date
) -> Risk:
    result = Risk()
    last_burst = {}
    selected = (log for log in logs if start <= log["timestamp"].date() < end)
    for log in sorted(
        selected, key=lambda item: (item["timestamp"], item["request_id"])
    ):
        identity, timestamp = log["request_id"], log["timestamp"]
        day, user = timestamp.date(), log["user_id"]
        kind = labels[identity]
        resource = resources[log["resource_id"]]
        success = log["result"] == "Success"
        abnormal = kind != "normal"
        important = abnormal and success and resource["criticality"] == "high"
        escalated = kind == ESCALATION and success
        key = (day, user, log["ip_address"])
        new_group = False
        if kind == BURST:
            prior = last_burst.get(key)
            new_group = prior is None or timestamp - prior > timedelta(minutes=5)
            last_burst[key] = timestamp
        score = _points(kind, success, new_group)
        result.daily[day].update(
            access=1,
            abnormal=int(abnormal),
            raw=score + 5 * int(important),
            important=int(important),
            groups=int(new_group),
            priv_success=int(escalated),
            important_priv_success=int(important and escalated),
        )
        result.systems[resource["resource_type"]].update(
            access=1,
            abnormal=int(abnormal),
            important=int(important),
            priv_success=int(escalated),
        )
        if abnormal:
            result.abnormal_users.add(user)
            result.kinds[kind].update(
                logs=1,
                success=int(success),
                important=int(important),
                groups=int(new_group),
                raw=score + 5 * int(important),
            )
        result.request_ids.append(identity)
        result.users.add(user)
    return result


def _rate(numerator: int, denominator: int) -> Decimal | None:
    return Decimal(numerator) * 100 / denominator if denominator else None


def _risk_level(score: int) -> str:
    if score < 25:
        return "낮음"
    if score < 50:
        return "주의"
    if score < 75:
        return "높음"
    return "심각"


def _value(value):
    if isinstance(value, Decimal):
        return format(
            value.quantize(
                Decimal("0.000000000001"), rounding=ROUND_HALF_EVEN
            ).normalize(),
            "f",
        )
    return value


def _row_set(rows: dict) -> dict:
    return {"order": list(rows), "rows": rows}


def _proof(
    sources: list[PreparedInput],
    start: date,
    end: date,
    original: Risk,
    previous: Risk,
) -> dict:
    return {
        "kind": "calculation",
        "rule_key": MODULE[0],
        "rule_version": MODULE[1],
        "input_version_ids": [source.version_id for source in sources],
        "input_digest": digest(
            [(source.version_id, sha(source.content)) for source in sources]
        ),
        "scope": {
            "start": datetime.combine(start, time(), TIMEZONE).isoformat(),
            "end": datetime.combine(end, time(), TIMEZONE).isoformat(),
            "timezone": TIMEZONE.key,
        },
        "selection_digest": digest(
            {"current": original.request_ids, "previous": previous.request_ids}
        ),
        "counts": {
            "access": len(original.request_ids),
            "previous_access": len(previous.request_ids),
        },
        "numerator": None,
        "denominator": None,
        "normalizer_version": "poc-audit-risk-v1",
        "selection_manifest_ref_id": None,
    }


def _day_rows(risk: Risk, start: date, end: date, fact) -> dict:
    rows = {}
    for offset in range((end - start).days):
        day = start + timedelta(days=offset)
        data = risk.daily.get(day)
        rows[day.isoformat()] = {
            "date": fact(day.isoformat(), "date"),
            "score": fact(str(min(data["raw"], 100)) if data else None, "score"),
            "access": fact(data["access"] if data else 0, "count"),
            "anomalies": fact(data["abnormal"] if data else 0, "count"),
            "raw_score": fact(data["raw"] if data else None, "score"),
        }
    return rows


def _tables(
    current: Risk,
    previous: Risk,
    start: date,
    end: date,
    fact,
    *,
    include_source: bool = False,
    distinguish_not_applicable: bool = False,
    include_peak_level: bool = False,
) -> dict:
    summary, prior = current.summarize(), previous.summarize()
    comparisons = {}
    for key, field_name, label, unit in (
        ("logs", "access_count", "전체 접근 로그", "count"),
        ("anomalies", "anomaly_count", "이상 라벨 로그", "count"),
        ("risk", "avg_daily_risk", "평균 일일 위험도", "score"),
    ):
        previous_value = prior[field_name] if prior["observed_days"] else None
        current_value = summary[field_name] if summary["observed_days"] else None
        delta = (
            current_value - previous_value
            if None not in (current_value, previous_value)
            else None
        )
        comparisons[key] = {
            "label": fact(label, "none"),
            "previous": fact(
                str(_value(previous_value)) if previous_value is not None else None,
                "none",
            ),
            "current": fact(
                str(_value(current_value)) if current_value is not None else None,
                "none",
            ),
            "delta": fact(str(_value(delta)) if delta is not None else None, "none"),
            "unit": fact(unit, "none"),
        }
    risks = {}
    for label, title in LABELS.items():
        row = current.kinds.get(label, Counter())
        risks[label] = {
            "type": fact(title, "none"),
            **{
                name: fact(row[name], "count")
                for name in ("logs", "success", "important")
            },
            "groups": (
                fact(row["groups"], "count")
                if label == BURST or not distinguish_not_applicable
                else {**fact(None, "count"), "status": "not_applicable"}
            ),
            "raw_points": fact(row["raw"], "score"),
        }
    systems = {}
    for name, row in sorted(
        current.systems.items(), key=lambda item: (-item[1]["important"], item[0])
    ):
        systems["system_" + digest(name)[:16]] = {
            "system": fact(name, "none"),
            "access": fact(row["access"], "count"),
            "anomaly": fact(row["abnormal"], "count"),
            "rate": fact(
                _rate(row["abnormal"], row["access"]),
                "percent",
                row["abnormal"],
                row["access"],
            ),
            "important": fact(row["important"], "count"),
            "priv_success": fact(row["priv_success"], "count"),
        }
    peaks = {}
    top = sorted(
        current.daily, key=lambda day: (-min(current.daily[day]["raw"], 100), day)
    )[:5]
    for day in top:
        row = current.daily[day]
        peaks[day.isoformat()] = {
            "date": fact(day.isoformat(), "date"),
            "score": fact(str(min(row["raw"], 100)), "score"),
            "anomaly": fact(row["abnormal"], "count"),
            **{
                name: fact(row[name], "count")
                for name in ("groups", "priv_success", "important")
            },
        }
        if include_peak_level:
            peaks[day.isoformat()]["level"] = fact(
                _risk_level(min(row["raw"], 100)), "none"
            )
    result = {
        "daily_risk": _row_set(_day_rows(current, start, end, fact)),
        "period_comparison": _row_set(comparisons),
        "risk_types": _row_set(risks),
        "systems": _row_set(systems),
        "peak_days": _row_set(peaks),
    }
    if include_source:

        def measures(risk: Risk) -> dict:
            total = sum(risk.daily.values(), Counter())
            return {
                "groups": total["groups"],
                "priv_success": total["priv_success"],
                "important": total["important"],
                "important_priv_success": total["important_priv_success"],
                "high_days": sum(
                    min(day["raw"], 100) >= 50 for day in risk.daily.values()
                ),
                "severe_days": sum(
                    min(day["raw"], 100) >= 75 for day in risk.daily.values()
                ),
            }

        now, before = measures(current), measures(previous)
        source_rows = {
            "logs": comparisons["logs"],
            "anomalies": comparisons["anomalies"],
        }
        for key, label, unit in (
            ("groups", "반복 실패 사건", "count"),
            ("priv_success", "이상 권한 상승 성공", "count"),
            ("important", "중요 자원 이상 성공", "count"),
            ("important_priv_success", "중요 자원 권한 상승 성공", "count"),
            ("high_days", "높음 이상 일수(50점+)", "day"),
            ("severe_days", "심각 일수(75점+)", "day"),
        ):
            current_value = now[key] if summary["observed_days"] else None
            previous_value = before[key] if prior["observed_days"] else None
            difference = (
                current_value - previous_value
                if None not in (current_value, previous_value)
                else None
            )
            source_rows[key] = {
                "label": fact(label, "none"),
                "previous": fact(
                    str(previous_value) if previous_value is not None else None, "none"
                ),
                "current": fact(
                    str(current_value) if current_value is not None else None, "none"
                ),
                "delta": fact(
                    str(difference) if difference is not None else None, "none"
                ),
                "unit": fact(unit, "none"),
            }
        source_rows["risk"] = comparisons["risk"]
        result["source_period_comparison"] = _row_set(source_rows)
    return result


def compute(
    definition: dict, sources: list[PreparedInput], start: datetime, end: datetime
) -> CalculatedFacts:
    roles = {role["id"]: role for role in definition["calculation_plan"]["input_roles"]}
    require(
        len(sources) == len(ROLES)
        and {row.role_id for row in sources} == roles.keys() == set(ROLES),
        "INVALID_CONTENT",
        422,
    )
    records = {row.role_id: normalize_input(row, roles[row.role_id]) for row in sources}
    logs = records[ROLES[0]]
    labels = {row["request_id"]: row["scenario_type"] for row in records[ROLES[1]]}
    users = {row["user_id"] for row in records[ROLES[2]]}
    resources = {row["resource_id"]: row for row in records[ROLES[3]]}
    require(
        set(labels) == {row["request_id"] for row in logs}
        and set(labels.values()) <= {"normal", BURST, AFTER_HOURS, ESCALATION}
        and all(
            row["user_id"] in users
            and row["resource_id"] in resources
            and row["result"] in {"Success", "Fail"}
            for row in logs
        ),
        "INVALID_CONTENT",
        422,
        "감사 로그·라벨과 사용자·자원 식별자를 함께 확인하세요.",
    )
    start_day, end_day = (
        start.astimezone(TIMEZONE).date(),
        end.astimezone(TIMEZONE).date(),
    )
    last_month = (start_day - timedelta(days=1)).replace(day=1)
    current = _measure(logs, labels, resources, start_day, end_day)
    previous = _measure(logs, labels, resources, last_month, start_day)
    proof = _proof(sources, start_day, end_day, current, previous)
    provenance = {}

    def fact(value, unit, numerator=None, denominator=None):
        item = {
            **proof,
            "numerator": str(numerator) if numerator is not None else None,
            "denominator": str(denominator) if denominator is not None else None,
        }
        key = "e_" + digest(item)
        provenance[key] = item
        return {
            "value": _value(value),
            "unit": unit,
            "status": "available" if value is not None else "not_observed",
            "verification": "raw_computed",
            "evidence_ids": [key],
        }

    summary = current.summarize()
    previous_summary = previous.summarize()
    full_month = (
        start_day.day == 1
        and end_day.day == 1
        and (end_day - timedelta(days=1)).replace(day=1) == start_day
    )
    month_label = (
        start_day.strftime("%Y.%m")
        if full_month
        else f"{start_day.isoformat()} ~ {(end_day - timedelta(days=1)).isoformat()}"
    )
    comparison_label = "직전 월 비교" if full_month else "직전 기간 비교"
    facts = {
        "period_start": fact(start_day.isoformat(), "date"),
        "period_end": fact(end_day.isoformat(), "date"),
        "observed_days": fact(summary["observed_days"], "day"),
        "avg_daily_risk": fact(summary["avg_daily_risk"], "score"),
        "access_count": fact(summary["access_count"], "count"),
        "anomaly_count": fact(summary["anomaly_count"], "count"),
        "anomaly_rate": fact(
            summary["anomaly_rate"],
            "percent",
            summary["anomaly_count"],
            summary["access_count"],
        ),
        "important_success": fact(summary["important_success"], "count"),
        "unique_users": fact(summary["unique_users"], "person"),
        **_tables(
            current,
            previous,
            start_day,
            end_day,
            fact,
            include_source="source_period_comparison"
            in definition["calculation_plan"]["outputs"],
            distinguish_not_applicable="important_privilege_success"
            in definition["calculation_plan"]["outputs"],
            include_peak_level="level"
            in definition["facts_schema"]["properties"]["peak_days"]["properties"][
                "rows"
            ]["additionalProperties"]["properties"],
        ),
    }
    supplemental = {
        "report_month_label": (month_label, "none"),
        "previous_month_label": (
            f"{comparison_label}: {last_month.isoformat()} ~ {(start_day - timedelta(days=1)).isoformat()}",
            "none",
        ),
        "observed_comparison": (
            f"관측일 {summary['observed_days']}/{(end_day - start_day).days}일 · "
            f"직전 {previous_summary['observed_days']}/{(start_day - last_month).days}일",
            "none",
        ),
        "detail_period": (
            f"{start_day.isoformat()} ~ {(end_day - timedelta(days=1)).isoformat()} KST · "
            "이상 라벨 기준, 사고 확정 아님",
            "none",
        ),
        "risk_delta_previous": (
            summary["avg_daily_risk"] - previous_summary["avg_daily_risk"]
            if summary["avg_daily_risk"] is not None
            and previous_summary["avg_daily_risk"] is not None
            else None,
            "score",
        ),
        "anomaly_user_count": (summary["anomaly_user_count"], "person"),
        "important_privilege_success": (
            summary["important_privilege_success"],
            "count",
        ),
    }
    for name, (value, unit) in supplemental.items():
        if name in definition["calculation_plan"]["outputs"]:
            facts[name] = fact(value, unit)
    validate_inline(definition["facts_schema"], facts)
    return CalculatedFacts(facts, provenance, frozenset())
