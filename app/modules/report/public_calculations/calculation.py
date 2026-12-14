"""Calculate benchmark reports from the immutable source versions of a product run."""

import csv
import hashlib
import io
import json
from datetime import datetime
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl

from app.core.contracts import digest
from app.core.exceptions import AppError, require
from app.modules.report.calculations import (
    MAX_ROWS,
    CalculatedFacts,
    PreparedInput,
    normalize_input,
)

from . import audit_finops, content, finance, learning_exhibition, operations_metadata
from .bindings import locked_fields
from .performance import gpu_benchmark_report, server_benchmark_report

MODULES = {
    key: (key.lower(), 1)
    for key in (
        "D03-01",
        "D03-02",
        "D04-01",
        "D04-04",
        "D04-05",
        "D05-02",
        "D05-03",
        "D05-04",
        "D05-05",
        "D06-01",
        "D07-01",
        "D07-02",
        "D08-01",
        "D08-02",
        "D08-03",
        "D09-01",
        "D09-02",
        "D10-01",
        "D10-02",
        "D10-04",
        "D11-01",
        "D11-02",
        "D11-03",
        "D13-01",
    )
}
# Only the two reviewed event streams can exceed the ordinary CSV row budget.
# Keep the byte limit and all column, key and duplicate checks for every record.
EVENT_ROW_LIMITS = {
    ("D06-01", "exhibition_position_logs"): 500_000,
    ("D05-05", "smartwork_edu_events_noisy"): 200_000,
}
SERVER_LOG = "korean_server_benchmark_logs"
HOSTS = "korean_server_host_metadata"


def _source_field_count(source: PreparedInput) -> int:
    content = source.content.decode("utf-8-sig")
    if source.format == "csv":
        return len(next(csv.reader(io.StringIO(content, newline=""), strict=True), []))
    records = (
        json.loads(content)
        if source.format == "json"
        else (json.loads(line) for line in content.splitlines() if line.strip())
    )
    return len({key for record in records for key in record})


ROLES = [
    "audit_access_logs",
    "audit_log_labels",
    "audit_resources",
    "audit_users",
    "exhibition_collector_meta",
    "exhibition_position_logs",
    "exhibition_zone_meta",
    "financial_transactions",
    "finops_billing_raw",
    "finops_cost_mart_daily",
    "korean_server_benchmark_logs",
    "korean_server_host_metadata",
    "learning_contents",
    "learning_logs_clean",
    "learning_users",
    "llm_vuln_benchmark_logs",
    "smartwork_edu_events_clean",
    "smartwork_edu_events_noisy",
    "vllm_serving_benchmark",
    "vllm_serving_labels",
]
MEMORY_FORMULA = "abs(metric_value - memory_gb × 0.45) < 1e-8"


@cache
def definition_binding(template_key: str) -> dict:
    require(template_key in MODULES, "INVALID_CONTENT", 422)
    return json.loads(
        Path(__file__).with_name(f"{template_key}.bindings.json").read_bytes()
    )


def _server_result(
    template_key: str,
    frames: dict,
    values: dict,
    source_filenames: dict[str, str | None],
) -> dict:
    result = server_benchmark_report(
        template_key, frames, values, source_filenames=source_filenames
    )
    memory = (
        frames[SERVER_LOG]
        .filter(pl.col("test_name") == "mem_stream_copy")
        .join(
            frames[HOSTS].select("host_id", "memory_gb"), on="host_id", validate="m:1"
        )
    )
    matches = memory.filter(
        (pl.col("metric_value") - pl.col("memory_gb") * 0.45).abs() < 1e-8
    ).height
    result.update(
        memory_formula=MEMORY_FORMULA,
        memory_matches=matches,
        memory_runs=memory.height,
        memory_share=round(100 * matches / memory.height, 1) if memory.height else None,
    )
    return result


def calculation_scope(key, values):
    scope = dict(values)
    if key.startswith("D04"):
        scope["period"] = values["report_date"]
        for name in ("peer_companies", "watchlist"):
            if name in values and values[name].strip():
                try:
                    items = json.loads(values[name])
                except ValueError as exc:
                    raise AppError(
                        "INVALID_CONTENT",
                        422,
                        "선택한 기업·테마 목록의 형식을 확인하세요.",
                    ) from exc
                require(
                    isinstance(items, list)
                    and all(
                        isinstance(v, str)
                        if name == "peer_companies"
                        else isinstance(v, list)
                        and len(v) == 2
                        and all(isinstance(a, str) and a.strip() for a in v)
                        for v in items
                    ),
                    "INVALID_CONTENT",
                    422,
                )
                scope[name] = items
    if key.startswith("D10"):
        scope["period"] = values.get("day") or values.get("quarter") or "all"
    return scope


def compute(
    definition: dict,
    sources: list[PreparedInput],
    values: dict,
    start: datetime,
    end: datetime,
    analysis_at: datetime,
) -> CalculatedFacts:
    roles = {r["id"]: r for r in definition["calculation_plan"]["input_roles"]}
    require(
        len(sources) == len(roles) and {s.role_id for s in sources} == roles.keys(),
        "INVALID_CONTENT",
        422,
    )
    frames = {}
    fingerprints = {}
    for source in sources:
        limit = EVENT_ROW_LIMITS.get(
            (definition["template_key"], source.role_id), MAX_ROWS
        )
        rows = normalize_input(source, roles[source.role_id], csv_limit=limit)
        require(rows, "INVALID_CONTENT", 422, "계산에 필요한 원자료 행이 없습니다.")
        exact_costs = (
            ({"cost"} if source.role_id == "finops_billing_raw" else {"total_cost"})
            if definition["template_key"].startswith("D11-")
            and definition["calculation_plan"]["rule_version"] == 2
            and source.role_id in {"finops_billing_raw", "finops_cost_mart_daily"}
            else set()
        )
        if exact_costs:
            rows = tuple(
                {
                    name: str(value)
                    if name in exact_costs and value is not None
                    else value
                    for name, value in row.items()
                }
                for row in rows
            )
        schema = {
            column["name"]: pl.String if column["name"] in exact_costs else pl.Float64
            for column in roles[source.role_id]["columns"]
            if column["type"] == "decimal"
        }
        frames[source.role_id] = pl.DataFrame(
            rows, schema_overrides=schema, infer_schema_length=None
        )
        if source.role_id == "investment_documents_dataset":
            frames[source.role_id] = frames[source.role_id].with_columns(
                pl.col("publish_time")
                .dt.convert_time_zone("Asia/Seoul")
                .dt.strftime("%Y-%m-%d %H:%M:%S")
            )
        fingerprints[source.role_id] = hashlib.sha256(source.content).hexdigest()
    key = definition["template_key"]
    try:
        builders = {
            "D03": finance.build,
            "D04": content.build,
            "D05": learning_exhibition.build,
            "D06": learning_exhibition.build,
            "D07": gpu_benchmark_report,
            "D08": server_benchmark_report,
            "D09": learning_exhibition.build,
            "D10": audit_finops.build,
            "D11": audit_finops.build,
            "D13": operations_metadata.build,
        }
        scope = calculation_scope(key, values)
        if key.startswith("D11-"):
            result = audit_finops.build(
                key,
                frames,
                scope,
                finops_version=definition["calculation_plan"]["rule_version"],
            )
        elif key in {"D09-01", "D09-02"}:
            result = builders["D09"](
                key,
                frames,
                {
                    **scope,
                    "_rule_version": definition["calculation_plan"]["rule_version"],
                    "_requested_end": end,
                },
            )
        elif key == "D08-01":
            reference_precision = (
                "cpu_spearman" in definition["facts_schema"]["properties"]
            )
            result = _server_result(
                key,
                frames,
                {
                    **scope,
                    "_reference_precision": reference_precision,
                    **(
                        {
                            "_source_field_counts": {
                                source.role_id: _source_field_count(source)
                                for source in sources
                            }
                        }
                        if reference_precision
                        else {}
                    ),
                },
                {source.role_id: source.filename for source in sources},
            )
        else:
            calculation_scope_values = scope
            if key == "D08-02":
                calculation_scope_values = {
                    **scope,
                    "_reference_precision": definition["calculation_plan"]
                    .get("parameters", {})
                    .get("preserve_comparison_precision", False),
                }
            if key in {"D08-03", "D10-02"}:
                calculation_scope_values = {
                    **scope,
                    "_registered_parameters": definition["calculation_plan"].get(
                        "parameters", {}
                    ),
                }
            result = builders[key[:3]](key, frames, calculation_scope_values)
        result["scope"] = scope
    except (ValueError, ArithmeticError, pl.exceptions.PolarsError) as error:
        raise AppError(
            "INVALID_CONTENT",
            422,
            "벤치마크의 원본 열, 고유 키, 단위 및 자료 간 연결을 확인하세요.",
        ) from error
    result["analysis_date"] = (
        analysis_at.astimezone(ZoneInfo("Asia/Seoul")).date().isoformat()
    )
    result["source_names"] = ", ".join(
        source.filename or source.role_id
        for source in sorted(sources, key=lambda x: x.role_id)
    )
    proof = {
        "kind": "calculation",
        "rule_key": MODULES[key][0],
        "rule_version": definition["calculation_plan"]["rule_version"],
        "input_version_ids": sorted(s.version_id for s in sources),
        "input_digest": digest(fingerprints),
        "scope": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "timezone": "Asia/Seoul",
        },
        "selection_digest": digest({"source_sha256": fingerprints, "scope": values}),
        "counts": {role: frame.height for role, frame in frames.items()},
        "numerator": None,
        "denominator": None,
        "normalizer_version": "poc-benchmark-v1",
        "selection_manifest_ref_id": None,
    }
    key_default = "e_" + digest(proof)
    provenance = {key_default: proof}
    ids = {"default": key_default}
    if key == "D08-01":
        memory_proof = {
            **proof,
            "numerator": str(result["memory_matches"]),
            "denominator": str(result["memory_runs"]),
        }
        key_memory = "e_" + digest(memory_proof)
        provenance[key_memory] = memory_proof
        ids.update(
            dict.fromkeys(
                ("memory_runs", "memory_matches", "memory_share", "memory_formula"),
                key_memory,
            )
        )
    facts = locked_fields(definition, definition_binding(key)["fields"], result, ids)
    return CalculatedFacts(facts, provenance, frozenset())
