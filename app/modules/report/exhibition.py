"""D06-02 booth visits from normalized position logs and zone metadata."""

import csv
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal
from io import BytesIO, TextIOWrapper
from itertools import groupby, pairwise
from statistics import median
from zoneinfo import ZoneInfo

from app.core.contracts import digest
from app.core.exceptions import AppError, require
from app.modules.report.calculations import (
    MAX_BYTES,
    CalculatedFacts,
    PreparedInput,
    normalize_input,
)
from app.modules.report.flow_body import validate_inline
from app.platform.storage.files import sha

MODULE = ("d06-02", 1)
TIMEZONE = ZoneInfo("Asia/Seoul")
MAX_EVENTS = 500_000
ROLES = (
    "exhibition_position_logs",
    "exhibition_zone_meta",
    "exhibition_collector_meta",
)
SECTIONS = (
    ("lt2", "2분 미만", 0, 120),
    ("2_5", "2~5분 미만", 120, 300),
    ("5_10", "5~10분 미만", 300, 600),
    ("gte10", "10분 이상", 600, None),
)


@dataclass(frozen=True, slots=True)
class Event:
    log_id: int
    time: datetime
    device: str
    entering: bool


@dataclass(frozen=True)
class Visits:
    entries: tuple[Event, ...]
    event_ids: tuple[int, ...]
    devices: set[str]
    daily: dict[date, set[str]]
    durations: tuple[Decimal, ...]
    repeat: int
    concurrent: int
    concurrent_at: datetime | None


def _load_events(
    source: PreparedInput, start: datetime, end: datetime, zones: dict, collectors: dict
) -> dict[str, list[Event]]:
    require(
        source.format == "csv" and len(source.content) <= MAX_BYTES,
        "INVALID_CONTENT",
        422,
    )
    required = {
        "log_id",
        "timestamp",
        "device_id",
        "zone_id",
        "event_type",
        "collector_id",
    }
    by_zone: dict[str, list[Event]] = defaultdict(list)
    ids = set()
    try:
        with TextIOWrapper(
            BytesIO(source.content), encoding="utf-8-sig", newline=""
        ) as stream:
            rows = csv.DictReader(stream, strict=True)
            headers = rows.fieldnames or ()
            require(
                required <= set(headers) and len(set(headers)) == len(headers),
                "INVALID_CONTENT",
                422,
            )
            for row in rows:
                require(None not in row, "INVALID_CONTENT", 422)
                key = int(row["log_id"])
                require(
                    0 <= key <= 9007199254740991 and key not in ids,
                    "INVALID_CONTENT",
                    422,
                )
                require(len(ids) < MAX_EVENTS, "FILE_COUNT_LIMIT", 413)
                ids.add(key)
                zone, collector = row["zone_id"], row["collector_id"]
                require(
                    zone in zones and collectors.get(collector) == zone,
                    "INVALID_CONTENT",
                    422,
                )
                parsed = datetime.fromisoformat(row["timestamp"])
                timestamp = (
                    parsed.astimezone(TIMEZONE)
                    if parsed.tzinfo
                    else parsed.replace(tzinfo=TIMEZONE)
                )
                kind = row["event_type"]
                require(
                    kind in {"ENTER", "LEAVE", "STAY"} and row["device_id"].strip(),
                    "INVALID_CONTENT",
                    422,
                )
                if kind != "STAY" and start <= timestamp < end:
                    by_zone[zone].append(
                        Event(key, timestamp, row["device_id"], kind == "ENTER")
                    )
    except (AttributeError, TypeError, ValueError, OverflowError, csv.Error) as error:
        raise AppError(
            "INVALID_CONTENT", 422, "위치 로그의 형식과 시간·장치 정보를 확인하세요."
        ) from error
    return by_zone


def _visits(events: list[Event]) -> Visits:
    entries = tuple(event for event in events if event.entering)
    daily: dict[date, set[str]] = defaultdict(set)
    counts = Counter((event.time.date(), event.device) for event in entries)
    for day, device in counts:
        daily[day].add(device)
    repeats = {device for (_, device), count in counts.items() if count >= 2}
    durations = []
    boundaries = []
    order = sorted(events, key=lambda event: (event.device, event.time, event.log_id))
    for _, group in groupby(order, key=lambda event: event.device):
        for start, end in pairwise(group):
            if start.entering and not end.entering:
                elapsed = end.time - start.time
                seconds = (
                    Decimal(elapsed.days * 86400 + elapsed.seconds)
                    + Decimal(elapsed.microseconds) / 1_000_000
                )
                durations.append(seconds)
                if seconds > 0:
                    boundaries.extend(((start.time, 1), (end.time, -1)))
    active = peak = 0
    peak_time = None
    for timestamp, change in sorted(boundaries):
        active += change
        if active > peak:
            peak = active
            peak_time = timestamp
    return Visits(
        entries,
        tuple(sorted(event.log_id for event in events)),
        {event.device for event in entries},
        dict(daily),
        tuple(durations),
        len(repeats),
        peak,
        peak_time,
    )


def _fraction(numerator: int | Decimal, denominator: int) -> Decimal | None:
    return Decimal(numerator) * 100 / denominator if denominator else None


def _decimal(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(
        value.quantize(Decimal("0.000000000001"), rounding=ROUND_HALF_EVEN).normalize(),
        "f",
    )


def _metrics(visit: Visits, entry_devices: int) -> dict:
    durations = visit.durations
    return {
        "reach": _fraction(len(visit.devices), entry_devices),
        "dwell": sum(durations) / (len(durations) * 60) if durations else None,
        "five": _fraction(sum(seconds >= 300 for seconds in durations), len(durations)),
        "repeat": _fraction(visit.repeat, len(visit.devices)),
    }


def _row_set(rows: dict) -> dict:
    return {"order": list(rows), "rows": rows}


def _med(values) -> Decimal | None:
    observed = [value for value in values if value is not None]
    return median(observed) if observed else None


def _dwell_quantile(ordered: list[Decimal], fraction: Decimal) -> Decimal | None:
    if not ordered:
        return None
    position = Decimal(len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return (
        ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
    ) / 60


def compute(
    definition: dict,
    sources: list[PreparedInput],
    values: dict,
    start: datetime,
    end: datetime,
) -> CalculatedFacts:
    start, end = start.astimezone(TIMEZONE), end.astimezone(TIMEZONE)
    require(
        0 < (end - start).total_seconds() <= timedelta(days=366).total_seconds(),
        "INVALID_CONTENT",
        422,
    )
    roles = {role["id"]: role for role in definition["calculation_plan"]["input_roles"]}
    provided = {source.role_id: source for source in sources}
    require(
        len(sources) == 3 and provided.keys() == roles.keys() == set(ROLES),
        "INVALID_CONTENT",
        422,
    )
    zone_id = values["zone_id"]
    zones = {
        row["zone_id"]: row
        for row in normalize_input(provided[ROLES[1]], roles[ROLES[1]])
    }
    collectors = {
        row["collector_id"]: row["zone_id"]
        for row in normalize_input(provided[ROLES[2]], roles[ROLES[2]])
    }
    require(
        zone_id in zones
        and zones[zone_id]["zone_type"] in {"BOOTH", "SPECIAL"}
        and all(
            collectors.get(zone["collector_id"]) == zone["zone_id"]
            for zone in zones.values()
        ),
        "INVALID_CONTENT",
        422,
    )
    events = _load_events(provided[ROLES[0]], start, end, zones, collectors)
    zone = zones[zone_id]
    peers = {
        identity: _visits(events.get(identity, []))
        for identity, peer in zones.items()
        if peer["zone_type"] == zone["zone_type"]
    }
    entrance = _visits(
        [
            event
            for identity, zone_events in events.items()
            if zones[identity]["zone_type"] == "ENTRANCE"
            for event in zone_events
            if event.entering
        ]
    )
    visit = peers[zone_id]
    return _output(definition, sources, zone, visit, peers, entrance, start, end)


def _rank_label(value, population) -> str | None:
    observed = [item for item in population if item is not None]
    if value is None or len(observed) < 2:
        return None
    rank = 1 + sum(item > value for item in observed)
    return f"동일 유형 {rank}/{len(observed)}위"


def _benchmark_label(values, metric, *, difference=True) -> str | None:
    field = values[metric]["difference" if difference else "median"]
    if field["status"] != "available":
        return None
    value = Decimal(str(field["value"])).quantize(
        Decimal("0.1"), rounding=ROUND_HALF_UP
    )
    if value == 0:
        value = abs(value)
    number = ("+" if difference and value > 0 else "") + format(value, ".1f")
    return f"중앙값 대비 {number}%p" if difference else f"중앙값 {number}%"


def _zone_display_name(name: str, zone_id: str) -> str:
    identity_number = re.search(r"([0-9]+)$", zone_id)
    if not identity_number:
        return name
    number = int(identity_number.group(1))
    existing_number = re.search(r"(?<![0-9])([0-9]+)$", name.rstrip())
    if existing_number and int(existing_number.group(1)) == number:
        return name
    return f"{name} {number:02d}"


def _output(
    definition, sources, zone, visit, peers, entrance, start, end
) -> CalculatedFacts:
    proof = {
        "kind": "calculation",
        "rule_key": MODULE[0],
        "rule_version": MODULE[1],
        "input_version_ids": [source.version_id for source in sources],
        "input_digest": digest(
            [(source.version_id, sha(source.content)) for source in sources]
        ),
        "scope": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "timezone": TIMEZONE.key,
        },
        "selection_digest": digest(
            (
                zone["zone_id"],
                {identity: peer.event_ids for identity, peer in peers.items()},
                entrance.event_ids,
            )
        ),
        "counts": {
            "entries": len(visit.entries),
            "visitors": len(visit.devices),
            "entrance": len(entrance.devices),
            "valid_dwell": len(visit.durations),
        },
        "numerator": None,
        "denominator": None,
        "normalizer_version": "exhibition-v1",
        "selection_manifest_ref_id": None,
    }
    provenance = {}

    def fact(value, unit, numerator=None, denominator=None):
        reference = {
            **proof,
            "numerator": str(numerator) if numerator is not None else None,
            "denominator": str(denominator) if denominator is not None else None,
        }
        key = "e_" + digest(reference)
        provenance[key] = reference
        return {
            "value": _decimal(value) if isinstance(value, Decimal) else value,
            "unit": unit,
            "status": "available" if value is not None else "not_observed",
            "verification": "raw_computed",
            "evidence_ids": [key],
        }

    metrics = _metrics(visit, len(entrance.devices))
    hours = Counter(event.time.hour for event in visit.entries)
    peak_hour = min(hours, key=lambda hour: (-hours[hour], hour), default=None)
    day = start.date()
    daily = {}
    while datetime.combine(day, datetime.min.time(), TIMEZONE) < end:
        denominator = len(entrance.daily.get(day, ()))
        numerator = len(visit.daily.get(day, ()))
        daily[day.isoformat()] = {
            "date": fact(day.isoformat(), "date"),
            "reach": fact(
                _fraction(numerator, denominator), "percent", numerator, denominator
            ),
            "peer_median": fact(
                _med(
                    _fraction(len(peer.daily.get(day, ())), denominator)
                    for peer in peers.values()
                ),
                "percent",
            ),
        }
        day += timedelta(days=1)
    comparisons = {}
    comparison_schema = definition["facts_schema"]["properties"]["benchmarks"]
    row_schema = comparison_schema["properties"]["rows"]["additionalProperties"]
    typed_units = "enum" in row_schema["properties"]["difference"]["properties"]["unit"]
    peer_metrics = [_metrics(peer, len(entrance.devices)) for peer in peers.values()]
    for metric, label, unit in (
        ("reach", "방문 도달률", "percent_point"),
        ("dwell", "평균 체류시간", "minute"),
        ("five", "5분 이상 체류율", "percent_point"),
        ("repeat", "당일 재방문율", "percent_point"),
    ):
        value = metrics[metric]
        middle = _med(row[metric] for row in peer_metrics)
        measure = "minute" if unit == "minute" else "percent"
        comparisons[metric] = {
            "label": fact(label, "none"),
            "value": fact(value, measure if typed_units else "none"),
            "median": fact(middle, measure if typed_units else "none"),
            "difference": fact(
                value - middle if value is not None and middle is not None else None,
                unit if typed_units else "none",
            ),
            "unit": fact(unit, "none"),
        }
    buckets = {}
    for key, label, lower, upper in SECTIONS:
        count = sum(
            seconds >= lower and (upper is None or seconds < upper)
            for seconds in visit.durations
        )
        buckets[key] = {
            "label": fact(label, "none"),
            "count": fact(count, "visit"),
            "share": fact(
                _fraction(count, len(visit.durations)),
                "percent",
                count,
                len(visit.durations),
            ),
        }
    facts = {
        **{
            name: fact(zone[name], "none")
            for name in ("zone_id", "zone_name", "zone_type")
        },
        "period_start": fact(start.isoformat(), "datetime"),
        "period_end": fact(end.isoformat(), "datetime"),
        "entrance_devices": fact(len(entrance.devices), "device"),
        "unique_devices": fact(len(visit.devices), "device"),
        "reach_pct": fact(
            metrics["reach"], "percent", len(visit.devices), len(entrance.devices)
        ),
        "total_visits": fact(len(visit.entries), "visit"),
        "valid_dwell_visits": fact(len(visit.durations), "visit"),
        "mean_dwell_min": fact(metrics["dwell"], "minute"),
        "dwell_ge_5min_pct": fact(
            metrics["five"],
            "percent",
            sum(seconds >= 300 for seconds in visit.durations),
            len(visit.durations),
        ),
        "same_day_revisit_pct": fact(
            metrics["repeat"], "percent", visit.repeat, len(visit.devices)
        ),
        "peak_hour": fact(peak_hour, "hour"),
        "peak_entries": fact(hours.get(peak_hour), "visit"),
        "max_concurrent": fact(visit.concurrent if visit.durations else None, "device"),
        "benchmarks": _row_set(comparisons),
        "daily": _row_set(daily),
        "hourly": _row_set(
            {
                str(hour): {
                    "hour": fact(hour, "hour"),
                    "entries": fact(hours[hour], "visit"),
                }
                for hour in sorted(hours)
            }
        ),
        "dwell_buckets": _row_set(buckets),
    }
    requested_facts = definition["facts_schema"]["properties"]
    if "hourly_basis" in requested_facts:
        last_day = (end - timedelta(microseconds=1)).date()
        calendar_days = (last_day - start.date()).days + 1
        facts["hourly_basis"] = fact(
            f"{calendar_days:,}일 누적 ENTER / 피크 시간대 강조", "none"
        )
    if "zone_display_name" in requested_facts:
        facts["zone_display_name"] = fact(
            _zone_display_name(zone["zone_name"], zone["zone_id"]), "none"
        )
    if "zone_type_label" in requested_facts or "zone_median_header" in requested_facts:
        zone_type_label = {"SPECIAL": "특별관", "BOOTH": "일반 부스"}[zone["zone_type"]]
        if "zone_type_label" in requested_facts:
            facts["zone_type_label"] = fact(zone_type_label, "none")
        if "zone_median_header" in requested_facts:
            facts["zone_median_header"] = fact(f"{zone_type_label} 중앙값", "none")
    if "visitor_rank" in requested_facts:
        # Competition ranking uses the unrounded value. A tie shares its rank.
        auxiliary = {
            "visitor_rank": _rank_label(
                len(visit.devices), (len(peer.devices) for peer in peers.values())
            ),
            "dwell_rank": _rank_label(
                metrics["dwell"], (peer["dwell"] for peer in peer_metrics)
            ),
            "reach_gap": _benchmark_label(comparisons, "reach")
            if len(peers) > 1
            else None,
            "five_gap": _benchmark_label(comparisons, "five")
            if len(peers) > 1
            else None,
            "repeat_median": _benchmark_label(comparisons, "repeat", difference=False)
            if len(peers) > 1
            else None,
        }
        for name, value in auxiliary.items():
            facts[name] = fact(value, "none")
    ordered_durations = (
        sorted(visit.durations)
        if {"dwell_median_min", "dwell_q25_min", "dwell_q75_min"}
        & requested_facts.keys()
        else []
    )
    daily_reach = []
    if {"daily_reach_min_pct", "daily_reach_max_pct"} & requested_facts.keys():
        for key in daily:
            day = date.fromisoformat(key)
            denominator = len(entrance.daily.get(day, ()))
            if denominator:
                daily_reach.append(
                    _fraction(len(visit.daily.get(day, ())), denominator)
                )
    added_facts = {
        "peak_concurrent_at": (
            visit.concurrent_at.isoformat() if visit.concurrent_at else None,
            "datetime",
            None,
            None,
        ),
        "dwell_median_min": (
            _dwell_quantile(ordered_durations, Decimal("0.5")),
            "minute",
            None,
            None,
        ),
        "dwell_q25_min": (
            _dwell_quantile(ordered_durations, Decimal("0.25")),
            "minute",
            None,
            None,
        ),
        "dwell_q75_min": (
            _dwell_quantile(ordered_durations, Decimal("0.75")),
            "minute",
            None,
            None,
        ),
        "daily_reach_min_pct": (
            min(daily_reach) if daily_reach else None,
            "percent",
            None,
            None,
        ),
        "daily_reach_max_pct": (
            max(daily_reach) if daily_reach else None,
            "percent",
            None,
            None,
        ),
        "peak_hour_share_pct": (
            _fraction(hours[peak_hour], len(visit.entries))
            if peak_hour is not None
            else None,
            "percent",
            hours[peak_hour] if peak_hour is not None else None,
            len(visit.entries),
        ),
    }
    for name, arguments in added_facts.items():
        if name in requested_facts:
            facts[name] = fact(*arguments)
    validate_inline(definition["facts_schema"], facts)
    return CalculatedFacts(facts, provenance, frozenset())
