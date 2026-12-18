"""등록 계약으로 제한된 서버 계산. 입력 자료의 문자열은 실행하지 않는다."""

import csv
import hashlib
import json
import operator
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import (
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
    localcontext,
)
from io import StringIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.contracts import SCHEMAS, digest, validate
from app.core.exceptions import AppError, require

MAX_ROWS = 100_000
MAX_BYTES = 50_000_000
DECIMAL_PATTERN = re.compile(r"^-?(0|[1-9][0-9]{0,29})(\.[0-9]{1,18})?$")
COMPARATORS = {
    "eq": operator.eq,
    "ne": operator.ne,
    "lt": operator.lt,
    "lte": operator.le,
    "gt": operator.gt,
    "gte": operator.ge,
}


Value = str | int | bool | Decimal | date | datetime | None
Row = dict[str, Value]


@dataclass(frozen=True)
class PreparedInput:
    role_id: str
    version_id: str
    format: str
    content: bytes
    filename: str | None = None
    provenance: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class CalculatedFacts:
    facts: dict
    provenance: dict
    writer_locators: frozenset[str] | None = None


@dataclass(frozen=True)
class Selection:
    source: PreparedInput
    rows: tuple[Row, ...]
    columns: dict
    timezone: str
    period: str


@dataclass(frozen=True)
class Scalar:
    value: Value
    unit: str
    status: str
    selections: tuple[Selection, ...]
    numerator: Value = None
    denominator: Value = None


@dataclass(frozen=True)
class Grouped:
    order: tuple[str, ...]
    rows: dict[str, dict[str, Scalar]]


def _column_value(value: object, column: dict, timezone: ZoneInfo) -> Value:
    if value is None or value == "":
        require(column["nullable"], "INVALID_CONTENT", 422)
        return None
    kind = column["type"]
    if kind == "string":
        require(isinstance(value, str), "INVALID_CONTENT", 422)
        return value
    if kind == "integer":
        require(
            type(value) is int
            or (isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]{1,30}", value)),
            "INVALID_CONTENT",
            422,
        )
        return int(value)
    if kind == "decimal":
        require(type(value) in {int, str, Decimal}, "INVALID_CONTENT", 422)
        result = Decimal(value)
        require(
            result.is_finite() and DECIMAL_PATTERN.fullmatch(format(result, "f")),
            "INVALID_CONTENT",
            422,
        )
        return result
    if kind == "boolean":
        require(
            type(value) is bool or value in ("true", "false"), "INVALID_CONTENT", 422
        )
        return value is True or value == "true"
    require(isinstance(value, str), "INVALID_CONTENT", 422)
    if kind == "date":
        return date.fromisoformat(value)
    if kind == "datetime":
        instant = datetime.fromisoformat(value)
        return (
            instant.astimezone(timezone)
            if instant.tzinfo
            else instant.replace(tzinfo=timezone)
        )
    raise AppError("INVALID_CONTENT", 422)


def _read_records(content: str, format_name: str, csv_limit: int) -> Iterable[dict]:
    if format_name == "csv":
        reader = csv.DictReader(StringIO(content, newline=""), strict=True)
        require(
            reader.fieldnames and len(set(reader.fieldnames)) == len(reader.fieldnames),
            "INVALID_CONTENT",
            422,
        )
        for position, row in enumerate(reader):
            require(position < csv_limit, "FILE_COUNT_LIMIT", 413)
            require(None not in row, "INVALID_CONTENT", 422)
            yield row
        return
    if format_name == "json":
        records = json.loads(content, parse_float=Decimal)
        require(
            isinstance(records, list) and len(records) <= MAX_ROWS,
            "INVALID_CONTENT",
            422,
        )
        yield from records
        return
    require(format_name == "jsonl", "INVALID_CONTENT", 422)
    records = []
    for line in StringIO(content):
        if line.strip():
            require(len(records) < MAX_ROWS, "FILE_COUNT_LIMIT", 413)
            records.append(json.loads(line, parse_float=Decimal))
    yield from records


def _load(
    source: PreparedInput, role: dict, timezone: ZoneInfo, csv_limit: int = MAX_ROWS
) -> tuple[Row, ...]:
    require(len(source.content) <= MAX_BYTES, "FILE_SIZE_LIMIT", 413)
    require(source.format in role["formats"], "INVALID_CONTENT", 422)
    columns = {column["name"]: column for column in role["columns"]}
    require(
        len(columns) == len(role["columns"])
        and set(role["key_columns"]) <= columns.keys(),
        "INVALID_CONTENT",
        422,
    )
    content = source.content.decode("utf-8-sig")
    if source.format == "csv":
        fieldnames = next(csv.reader(StringIO(content, newline=""), strict=True), [])
        require(columns.keys() <= set(fieldnames), "INVALID_CONTENT", 422)
    records = _read_records(content, source.format, csv_limit)
    accepted: list[Row] = []
    by_key: dict[tuple, Row] = {}
    for record in records:
        require(
            isinstance(record, dict) and columns.keys() <= record.keys(),
            "INVALID_CONTENT",
            422,
        )
        row = {
            name: _column_value(record[name], column, timezone)
            for name, column in columns.items()
        }
        if role["key_columns"]:
            key = tuple(row[name] for name in role["key_columns"])
            require(all(item is not None for item in key), "INVALID_CONTENT", 422)
            if key in by_key:
                require(
                    role["duplicate_policy"] == "dedupe_identical"
                    and by_key[key] == row,
                    "INVALID_CONTENT",
                    422,
                )
                continue
            by_key[key] = row
        accepted.append(row)
    return tuple(accepted)


def _role_dataset(
    plan: dict,
    role: dict,
    sources: list[PreparedInput],
) -> tuple[PreparedInput, tuple[Row, ...]]:
    require(sources, "INVALID_CONTENT", 422)
    if len(sources) > 1:
        require(
            plan["mode"] == "declarative" and role["columns"],
            "INVALID_CONTENT",
            422,
        )

    timezone = ZoneInfo(role["timezone"])
    rows: list[Row] = []
    rows_by_key: dict[tuple, Row] = {}
    content_by_digest: dict[str, bytes] = {}
    provenance: set[tuple[str, str]] = set()
    unique_sources = 0
    for source in sources:
        source_digest = hashlib.sha256(source.content).hexdigest()
        source_refs = source.provenance or ((source.version_id, source_digest),)
        require(
            all(ref_digest == source_digest for _, ref_digest in source_refs),
            "INVALID_CONTENT",
            422,
        )
        provenance.update(source_refs)
        previous_content = content_by_digest.get(source_digest)
        if previous_content is not None:
            require(previous_content == source.content, "INVALID_CONTENT", 422)
            continue

        require(
            not unique_sources or role["key_columns"],
            "INVALID_CONTENT",
            422,
        )
        content_by_digest[source_digest] = source.content
        unique_sources += 1
        source_rows = _load(source, role, timezone)
        if not role["key_columns"]:
            rows.extend(source_rows)
            require(len(rows) <= MAX_ROWS, "FILE_COUNT_LIMIT", 413)
            continue

        for row in source_rows:
            key = tuple(row[name] for name in role["key_columns"])
            previous_row = rows_by_key.get(key)
            if previous_row is not None:
                require(
                    role["duplicate_policy"] == "dedupe_identical"
                    and previous_row == row,
                    "INVALID_CONTENT",
                    422,
                )
                continue
            rows_by_key[key] = row
            rows.append(row)

    if unique_sources > 1:
        require(role["key_columns"], "INVALID_CONTENT", 422)
    first = sources[0]
    combined = PreparedInput(
        role_id=first.role_id,
        version_id=first.version_id,
        format=first.format,
        content=first.content,
        filename=first.filename,
        provenance=tuple(sorted(provenance)),
    )
    return combined, tuple(rows)


def validate_role_dataset(
    plan_mode: str, role: dict, sources: list[PreparedInput]
) -> None:
    """Validate files as one role dataset without publishing calculated facts."""
    try:
        _role_dataset({"mode": plan_mode}, role, sources)
    except (
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        InvalidOperation,
        csv.Error,
        ZoneInfoNotFoundError,
    ) as error:
        raise AppError(
            "INVALID_CONTENT", 422, "계산 규칙이나 정형 입력을 확인하세요."
        ) from error


def normalize_input(
    source: PreparedInput, role: dict, *, csv_limit: int = MAX_ROWS
) -> tuple[Row, ...]:
    try:
        return _load(source, role, ZoneInfo(role["timezone"]), csv_limit)
    except (
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        InvalidOperation,
        csv.Error,
        ZoneInfoNotFoundError,
    ) as error:
        raise AppError(
            "INVALID_CONTENT", 422, "역할에 등록된 정형 자료 형식을 확인하세요."
        ) from error


def _matches(row: Row, check: dict, columns: dict, tz: ZoneInfo) -> bool:
    name, operation, operand = check["column"], check["operator"], check["value"]
    value = row[name]
    if operation == "is_null":
        return value is None
    if operation == "not_null":
        return value is not None
    if value is None or operand is None:
        return False
    column = columns[name]
    if operation == "in":
        require(isinstance(operand, list), "INVALID_CONTENT", 422)
        return value in {
            _column_value(item, column, tz) for item in operand if item is not None
        }
    require(not isinstance(operand, list), "INVALID_CONTENT", 422)
    return COMPARATORS[operation](value, _column_value(operand, column, tz))


def _select(
    step: dict,
    source: PreparedInput,
    role: dict,
    rows: tuple[Row, ...],
    start: datetime,
    end: datetime,
) -> Selection:
    columns = {column["name"]: column for column in role["columns"]}
    require(
        all(item["column"] in columns for item in step["filters"]),
        "INVALID_CONTENT",
        422,
    )
    timezone = ZoneInfo(role["timezone"])
    time_column = role["time_column"]
    if step["period"] == "report_period":
        require(
            time_column in columns
            and columns[time_column]["type"] in {"date", "datetime"},
            "INVALID_CONTENT",
            422,
        )

    def within_scope(row: Row) -> bool:
        if step["period"] == "all":
            return True
        instant = row[time_column]
        if instant is None:
            return False
        if not isinstance(instant, datetime):
            instant = datetime.combine(instant, datetime.min.time(), tzinfo=timezone)
        return start <= instant < end

    selected = tuple(
        row
        for row in rows
        if within_scope(row)
        and all(_matches(row, check, columns, timezone) for check in step["filters"])
    )
    return Selection(
        source,
        selected,
        columns,
        role["timezone"],
        step["period"],
    )


def _reduce(step: dict, source: Selection, rows: tuple[Row, ...]) -> Scalar:
    name, function, unit = step["column"], step["function"], step["unit"]
    if function == "count":
        require(name is None and unit == "count", "INVALID_CONTENT", 422)
        return Scalar(len(rows), unit, "available", (source,))
    require(name in source.columns, "INVALID_CONTENT", 422)
    values = [row[name] for row in rows]
    require(
        step["null_policy"] != "reject" or None not in values, "INVALID_CONTENT", 422
    )
    observed = [value for value in values if value is not None]
    if function == "count_distinct":
        require(unit == "count", "INVALID_CONTENT", 422)
        return Scalar(len(set(observed)), unit, "available", (source,))
    require(unit == source.columns[name]["unit"], "INVALID_CONTENT", 422)
    if not observed:
        return Scalar(None, unit, "not_observed", (source,))
    if function in {"sum", "mean"}:
        require(
            all(type(value) in {int, Decimal} for value in observed),
            "INVALID_CONTENT",
            422,
        )
        value = sum(observed)
        if function == "mean":
            value = Decimal(value) / len(observed)
    else:
        value = min(observed) if function == "min" else max(observed)
    return Scalar(value, unit, "available", (source,))


def _aggregate(step: dict, source: Selection) -> Scalar | Grouped:
    names = step["group_by"]
    if not names:
        return _reduce(step, source, source.rows)
    require(
        set(names) <= source.columns.keys() and "value" not in names,
        "INVALID_CONTENT",
        422,
    )
    groups: dict[tuple, list[Row]] = defaultdict(list)
    for row in source.rows:
        groups[tuple(row[name] for name in names)].append(row)
    require(len(groups) <= 1000, "INVALID_CONTENT", 422)
    rows = {}
    for group, values in groups.items():
        row_id = "r_" + digest([_encode(item) for item in group])
        rows[row_id] = {
            name: Scalar(
                value,
                source.columns[name]["unit"],
                "available" if value is not None else "missing",
                (source,),
            )
            for name, value in zip(names, group, strict=True)
        }
        rows[row_id]["value"] = _reduce(step, source, tuple(values))
    return Grouped(tuple(sorted(rows)), rows)


def _arithmetic(step: dict, left: Scalar, right: Scalar) -> Scalar:
    ratio = step["op"] == "ratio_percent"
    unit = step["unit"]
    left_scope = {
        (value.source.role_id, value.period, value.timezone)
        for value in left.selections
    }
    right_scope = {
        (value.source.role_id, value.period, value.timezone)
        for value in right.selections
    }
    require(
        left.unit == right.unit
        and left_scope == right_scope
        and (
            ratio or unit == ("percent_point" if left.unit == "percent" else left.unit)
        ),
        "INVALID_CONTENT",
        422,
    )
    sources = left.selections + right.selections
    if left.status != "available" or right.status != "available":
        status = "conflict" if "conflict" in (left.status, right.status) else "missing"
        return Scalar(None, unit, status, sources)
    require(
        type(left.value) in {int, Decimal} and type(right.value) in {int, Decimal},
        "INVALID_CONTENT",
        422,
    )
    if ratio and not right.value:
        return Scalar(None, unit, "not_observed", sources, left.value, right.value)
    value = (
        Decimal(left.value) / Decimal(right.value) * 100
        if ratio
        else left.value - right.value
    )
    return Scalar(
        value,
        unit,
        "available",
        sources,
        left.value if ratio else None,
        right.value if ratio else None,
    )


def _direct(step: dict, source: Selection) -> Scalar:
    require(step["column"] in source.columns, "INVALID_CONTENT", 422)
    unit = source.columns[step["column"]]["unit"]
    require(step["unit"] == unit, "INVALID_CONTENT", 422)
    if len(source.rows) != 1:
        return Scalar(
            None, unit, "missing" if not source.rows else "conflict", (source,)
        )
    value = source.rows[0][step["column"]]
    return Scalar(
        value, unit, "available" if value is not None else "missing", (source,)
    )


def _encode(value: Value) -> str | int | bool | None:
    if isinstance(value, Decimal):
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if isinstance(value, date):
        return value.isoformat()
    return value


def _publish(scalar: Scalar, precision: dict) -> object:
    value = scalar.value
    if isinstance(value, Decimal):
        quantum = Decimal(1).scaleb(-precision["scale"])
        rounding = (
            ROUND_HALF_EVEN if precision["rounding"] == "half_even" else ROUND_HALF_UP
        )
        value = value.quantize(quantum, rounding=rounding)
        value = value if value else Decimal(0)
        require(DECIMAL_PATTERN.fullmatch(format(value, "f")), "INVALID_CONTENT", 422)
    return _encode(value)


def _evidence(
    value: Scalar, step: str, rule_version: int, start: datetime, end: datetime
) -> dict:
    inputs = sorted(
        {
            reference
            for source in value.selections
            for reference in source.source.provenance
        }
    )
    input_hashes = sorted({source_digest for _, source_digest in inputs})
    input_digest = digest(inputs) if len(inputs) == 1 else digest(input_hashes)
    rows = [
        [{key: _encode(cell) for key, cell in row.items()} for row in source.rows]
        for source in value.selections
    ]
    return {
        "kind": "calculation",
        "rule_key": step,
        "rule_version": rule_version,
        "input_version_ids": sorted({version_id for version_id, _ in inputs}),
        "input_digest": input_digest,
        "scope": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "timezone": value.selections[0].timezone,
        },
        "selection_digest": digest(rows),
        "counts": {
            f"s{number}": len(selected) for number, selected in enumerate(rows, 1)
        },
        "numerator": str(_encode(value.numerator))
        if value.numerator is not None
        else None,
        "denominator": str(_encode(value.denominator))
        if value.denominator is not None
        else None,
        "normalizer_version": "structured-v1",
        "selection_manifest_ref_id": None,
    }


def calculate(
    plan: dict, inputs: list[PreparedInput], start: datetime, end: datetime
) -> CalculatedFacts:
    """Do not publish facts until the plan and all selected inputs have been checked."""
    validate(SCHEMAS["CalculationPlan"], plan)
    require(
        plan["mode"] == "declarative" and start.tzinfo and end.tzinfo and start < end,
        "INVALID_CONTENT",
        422,
    )
    roles = {role["id"]: role for role in plan["input_roles"]}
    source_groups: dict[str, list[PreparedInput]] = defaultdict(list)
    for item in inputs:
        source_groups[item.role_id].append(item)
    require(
        len(roles) == len(plan["input_roles"])
        and source_groups.keys() <= roles.keys()
        and {key for key, role in roles.items() if role["required"]}
        <= source_groups.keys(),
        "INVALID_CONTENT",
        422,
    )
    try:
        sources: dict[str, PreparedInput] = {}
        records: dict[str, tuple[Row, ...]] = {}
        for role_id, role_sources in source_groups.items():
            role = roles[role_id]
            sources[role_id], records[role_id] = _role_dataset(plan, role, role_sources)
        with localcontext() as context:
            context.prec = 96
            return _calculate(plan, sources, roles, records, start, end)
    except (
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        InvalidOperation,
        csv.Error,
        ZoneInfoNotFoundError,
    ) as error:
        raise AppError(
            "INVALID_CONTENT", 422, "계산 규칙이나 정형 입력을 확인하세요."
        ) from error


def _calculate(
    plan: dict,
    sources: dict,
    roles: dict,
    records: dict,
    start: datetime,
    end: datetime,
) -> CalculatedFacts:
    results: dict[str, Selection | Scalar | Grouped] = {}
    for step in plan["steps"]:
        identity, op = step["id"], step["op"]
        require(identity not in results, "INVALID_CONTENT", 422)
        if op == "select":
            role = step["role_id"]
            results[identity] = _select(
                step, sources[role], roles[role], records[role], start, end
            )
        elif op in {"aggregate", "direct_value"}:
            source = results[step["input_id"]]
            require(isinstance(source, Selection), "INVALID_CONTENT", 422)
            results[identity] = (
                _aggregate(step, source) if op == "aggregate" else _direct(step, source)
            )
        else:
            left_name, right_name = (
                ("numerator_id", "denominator_id")
                if op == "ratio_percent"
                else ("left_id", "right_id")
            )
            left, right = results[step[left_name]], results[step[right_name]]
            require(
                isinstance(left, Scalar) and isinstance(right, Scalar),
                "INVALID_CONTENT",
                422,
            )
            results[identity] = _arithmetic(step, left, right)
    facts: dict = {}
    provenance: dict = {}

    def fact(step_id: str, value: Scalar) -> dict:
        evidence = _evidence(value, step_id, plan["rule_version"], start, end)
        evidence_id = "e_" + digest(evidence)
        provenance[evidence_id] = evidence
        return {
            "value": _publish(value, plan["precision"]),
            "unit": value.unit,
            "status": value.status,
            "verification": "raw_computed",
            "evidence_ids": [evidence_id],
        }

    for field, step_id in plan["outputs"].items():
        result = results[step_id]
        if isinstance(result, Grouped):
            facts[field] = {
                "order": list(result.order),
                "rows": {
                    row_id: {key: fact(step_id, val) for key, val in row.items()}
                    for row_id, row in result.rows.items()
                },
            }
        else:
            require(isinstance(result, Scalar), "INVALID_CONTENT", 422)
            facts[field] = fact(step_id, result)
    validate(SCHEMAS["Facts"], facts)
    return CalculatedFacts(facts, provenance)
