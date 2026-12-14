"""D05-01 training events and monthly session cohorts."""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import PurePosixPath
from statistics import median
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

MODULE = ("d05-01", 1)
ROLE = "smartwork_edu_events_clean"
TIMEZONE = ZoneInfo("Asia/Seoul")


@dataclass
class Session:
    first: datetime
    last: datetime
    completed: bool = False
    events: list[str] = field(default_factory=list)

    def record(self, timestamp: datetime, event_id: str, completed: bool) -> None:
        self.first = min(self.first, timestamp)
        self.last = max(self.last, timestamp)
        self.completed |= completed
        self.events.append(event_id)


@dataclass
class Period:
    start: date
    end: date
    event_ids: list[str] = field(default_factory=list)
    users: set[str] = field(default_factory=set)
    organizations: set[str] = field(default_factory=set)
    courses: set[str] = field(default_factory=set)
    sessions: list[tuple[str, Session]] = field(default_factory=list)

    def event(
        self,
        event_id: str,
        user_id: str,
        organization_id: str | None,
        course_id: str | None,
    ) -> None:
        self.event_ids.append(event_id)
        self.users.add(user_id)
        if organization_id is not None:
            self.organizations.add(organization_id)
        if course_id is not None:
            self.courses.add(course_id)


def validate_scope(values: dict, start: datetime, end: datetime) -> None:
    month = date.fromisoformat(values["month"] + "-01")
    next_month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    require(
        (start, end)
        == (
            datetime.combine(month, time(), TIMEZONE),
            datetime.combine(next_month, time(), TIMEZONE),
        ),
        "INVALID_CONTENT",
        422,
        "보고 기간은 선택한 달의 첫날부터 다음 달 첫날까지 지정하세요.",
    )


def _weeks(start: date, end: date) -> list[Period]:
    weeks = []
    cursor = start
    while cursor < end:
        end_week = min(cursor + timedelta(days=7 - cursor.weekday()), end)
        weeks.append(Period(cursor, end_week))
        cursor = end_week
    return weeks


def _decimal(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(
        value.quantize(Decimal("0.000000000001"), rounding=ROUND_HALF_EVEN).normalize(),
        "f",
    )


def _dwell(session: Session) -> Decimal:
    elapsed = session.last - session.first
    return (
        Decimal(elapsed.days * 86400 + elapsed.seconds)
        + Decimal(elapsed.microseconds) / 1_000_000
    ) / 60


def _summary(
    period: Period,
    title: str,
    source: PreparedInput,
    source_sha: str,
    provenance: dict,
) -> tuple[dict, str]:
    completions = sum(session.completed for _, session in period.sessions)
    total = len(period.sessions)
    proof = {
        "kind": "calculation",
        "rule_key": MODULE[0],
        "rule_version": MODULE[1],
        "input_version_ids": [source.version_id],
        "input_digest": source_sha,
        "scope": {
            "start": datetime.combine(period.start, time(), TIMEZONE).isoformat(),
            "end": datetime.combine(period.end, time(), TIMEZONE).isoformat(),
            "timezone": TIMEZONE.key,
        },
        "selection_digest": digest(
            {
                "events": sorted(period.event_ids),
                "sessions": sorted(
                    (identity, sorted(session.events))
                    for identity, session in period.sessions
                ),
            }
        ),
        "counts": {
            "events": len(period.event_ids),
            "sessions": total,
            "users": len(period.users),
            "completed": completions,
            "organizations": len(period.organizations),
            "courses": len(period.courses),
        },
        "numerator": str(completions),
        "denominator": str(total),
        "normalizer_version": "poc-learning-v1",
        "selection_manifest_ref_id": None,
    }
    key = "e_" + digest(proof)
    provenance[key] = proof
    return {
        "period": _fact(title, "none", key),
        "events": _fact(len(period.event_ids), "count", key),
        "sessions": _fact(total, "session", key),
        "users": _fact(len(period.users), "person", key),
        "completed": _fact(completions, "session", key),
        "rate": _fact(
            _decimal(Decimal(completions) * 100 / total) if total else None,
            "percent",
            key,
        ),
    }, key


def _fact(value: object, unit: str, reference: str) -> dict:
    return {
        "value": value,
        "unit": unit,
        "status": "available" if value is not None else "not_observed",
        "verification": "raw_computed",
        "evidence_ids": [reference],
    }


def _source_name(source: PreparedInput) -> str | None:
    if not source.filename:
        return None
    filename = PurePosixPath(source.filename.replace("\\", "/")).name
    if filename in {"", ".", ".."}:
        return None
    return f"출처: {filename}"


def compute(
    definition: dict, sources: list[PreparedInput], start: datetime, end: datetime
) -> CalculatedFacts:
    require(len(sources) == 1 and sources[0].role_id == ROLE, "INVALID_CONTENT", 422)
    source = sources[0]
    settings = definition["calculation_plan"]["input_roles"]
    require(len(settings) == 1 and settings[0]["id"] == ROLE, "INVALID_CONTENT", 422)
    records = normalize_input(source, settings[0])
    month = Period(start.astimezone(TIMEZONE).date(), end.astimezone(TIMEZONE).date())
    weeks = _weeks(month.start, month.end)
    dates = {
        week.start + timedelta(days=offset): week
        for week in weeks
        for offset in range((week.end - week.start).days)
    }
    sessions = {}
    for row in records:
        timestamp = row["event_time"]
        event_id = row["event_id"]
        if session_id := row["session_id"]:
            session = sessions.setdefault(session_id, Session(timestamp, timestamp))
            session.record(timestamp, event_id, row["event_name"] == "course_complete")
        if week := dates.get(timestamp.date()):
            week.event(
                event_id,
                row["user_id"],
                row["org_id"],
                row["course_id"],
            )
            month.event(
                event_id,
                row["user_id"],
                row["org_id"],
                row["course_id"],
            )
    for key, session in sessions.items():
        if week := dates.get(session.first.date()):
            week.sessions.append((key, session))
            month.sessions.append((key, session))
    source_sha = sha(source.content)
    provenance = {}
    weekly = {}
    for week in weeks:
        label = f"{week.start:%m.%d}~{week.end - timedelta(days=1):%m.%d}"
        weekly[week.start.isoformat()], _ = _summary(
            week, label, source, source_sha, provenance
        )
    total, key = _summary(month, "월간 합계/고유", source, source_sha, provenance)
    dwell = (
        median(_dwell(session) for _, session in month.sessions)
        if month.sessions
        else None
    )
    session_duration = f"{dwell:.1f}분" if dwell is not None else "미관측"
    session_note = (
        f"세션 경과시간 중앙값 {session_duration} · "
        "수료 발생률은 공식 교육 이수율이 아니다. "
        "월간 고유 인원은 주간 인원 합이 아니다."
    )
    source_name = _source_name(source)
    facts = {
        "period_start": _fact(month.start.isoformat(), "date", key),
        "period_end": _fact(month.end.isoformat(), "date", key),
        "period_label": _fact(
            month.start.strftime("%Y년 %m월") + " | 월간 운영 보고", "none", key
        ),
        "coverage": _fact(
            f"{month.start:%Y-%m-%d} ~ "
            f"{month.end - timedelta(days=1):%Y-%m-%d} | "
            "경영기획팀 · 교육운영팀",
            "none",
            key,
        ),
        "org_course_note": _fact(
            f"조직 {len(month.organizations):,} · 과정 {len(month.courses):,}",
            "none",
            key,
        ),
        "session_note": _fact(session_note, "none", key),
        "source_names": _fact(source_name, "none", key),
        "active_users": total["users"],
        "sessions": total["sessions"],
        "completed_sessions": total["completed"],
        "completion_rate": total["rate"],
        "event_count": total["events"],
        "median_dwell_min": _fact(_decimal(dwell), "minute", key),
        "weeks": {"order": list(weekly), "rows": weekly},
        "month_total": {"order": ["month"], "rows": {"month": total}},
    }
    validate_inline(definition["facts_schema"], facts)
    return CalculatedFacts(facts, provenance, frozenset())
