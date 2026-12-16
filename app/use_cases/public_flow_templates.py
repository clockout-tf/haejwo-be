"""Validate and register a locally approved public flow template."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from app.core.contracts import SCHEMAS, digest, validate
from app.core.exceptions import require
from app.core.template_payload import (
    FLOW_PRINT_LAYOUT,
    FLOW_VERIFICATION_METADATA,
    USER_AUTHORED_SECTIONS,
    approved_template_definition_payload,
)
from app.modules.document import input_format
from app.modules.report.bound_document import bind
from app.modules.report.calculations import PreparedInput
from app.modules.report.domain_calculations import (
    PUBLIC_DOMAINS,
    allowed_public_domain,
    compute,
)
from app.modules.report.flow_generation import generated_body
from app.modules.report.flow_pdf import render
from app.modules.report.flow_print_layout import (
    validate_chart_series_labels,
    validate_row_cell_bindings,
)
from app.modules.settings.service import _template_response, public_template_schema
from app.modules.settings.templates import _ensure_template_asset, _template_asset_key
from app.platform.database.scope_metadata import template_fields
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.files import MAX_FILE, LocalStorage, lock_object, sha
from app.use_cases.catalog_contract import (
    CURRENT_PUBLIC_CATALOG_VERSION,
    PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION,
    catalog_manifest_supports_template,
)
from app.use_cases.public_flow_source_oracles import observed_source_variant

if TYPE_CHECKING:
    from app.bootstrap import Runtime

MEDIA_TYPES = {
    "csv": "text/csv",
    "json": "application/json",
    "jsonl": "application/x-ndjson",
}


def _case_sources(definition: dict, case: dict, directory: Path) -> list[PreparedInput]:
    first_role = definition["calculation_plan"]["input_roles"][0]["id"]
    files = case["sources"] if "sources" in case else {first_role: case["source"]}
    sources = []
    for index, (role, filename) in enumerate(sorted(files.items()), 1):
        path = directory / filename
        require(0 < path.stat().st_size <= MAX_FILE, "FILE_SIZE_LIMIT", 413)
        suffix = path.suffix.casefold().removeprefix(".")
        require(suffix in MEDIA_TYPES, "UNSUPPORTED_FORMAT", 422)
        sources.append(
            PreparedInput(
                role,
                str(UUID(int=index)),
                input_format(path.name, MEDIA_TYPES[suffix]),
                path.read_bytes(),
                filename=path.name,
            )
        )
    return sources


def _validate_user_authored_fields(definition: dict) -> list[str]:
    field_ids = definition.get(USER_AUTHORED_SECTIONS, [])
    require(
        isinstance(field_ids, list) and len(field_ids) <= 500,
        "INVALID_CONTENT",
        422,
    )
    for field_id in field_ids:
        validate(SCHEMAS["Key"], field_id)
    require(len(set(field_ids)) == len(field_ids), "INVALID_CONTENT", 422)
    authored_fields = {
        field["field_id"]
        for field in definition["fields"]
        if field["origin"] == "authored"
    }
    authored_properties = set(definition["authored_schema"]["properties"])
    require(
        set(field_ids) <= authored_fields & authored_properties,
        "INVALID_CONTENT",
        422,
    )
    return field_ids


def _observed(key: str, facts: dict) -> tuple[dict, bool]:
    source_metrics = observed_source_variant(key, facts)
    if source_metrics is not None:
        return source_metrics
    if key == "D09-01":
        bubbles = facts["demand_bubbles"]
        groups = sorted(
            [
                bubbles["rows"][row_id]["track"]["value"],
                bubbles["rows"][row_id]["kind"]["value"],
            ]
            for row_id in bubbles["order"]
        )
        return {"bubble_count": len(groups), "groups": groups}, bool(groups)
    if key == "D11-03":
        storage = facts["top_resources_storage"]
        ranking = [
            [
                storage["rows"][row_id][field]["value"]
                for field in ("resource", "project", "sku", "cost")
            ]
            for row_id in storage["order"]
        ]
        return {
            "storage_ranking": ranking,
            "saving": facts["assumed_saving"]["value"],
            "after": facts["estimated_after"]["value"],
        }, bool(ranking)
    if key == "D07-02":
        keys = ("all_request_count", "high_count", "high_abnormal")
        return {key: facts[key]["value"] for key in keys}, bool(
            facts["high_count"]["value"]
        )
    if key == "D08-01":
        keys = ("runs", "hosts", "memory_matches", "memory_runs", "memory_share")
        return {key: facts[key]["value"] for key in keys}, bool(
            facts["memory_runs"]["value"]
        )
    if key == "D01-02":
        order = facts["source_questions"]["order"]
        return {"question_count": len(order), "question_ids": order}, bool(order)
    if key == "D04-03":
        ids = facts["documents"]["order"]
        return {
            "document_count": len(ids),
            "judgment_change_count": facts["judgment_change_count"]["value"],
            "document_ids": ids,
        }, bool(ids)
    if key == "D04-02":
        observed = {
            "document_count": facts["document_count"]["value"],
            "previous_document_count": facts["previous_document_count"]["value"],
            "document_ids": facts["documents"]["order"],
        }
        return observed, bool(observed["document_ids"])
    if key == "D05-01":
        observed = {
            field: facts[field]["value"]
            for field in (
                "event_count",
                "sessions",
                "completed_sessions",
                "active_users",
                "completion_rate",
                "median_dwell_min",
            )
        }
        observed["week_rows"] = len(facts["weeks"]["order"])
        return observed, bool(observed["sessions"])
    if key == "D10-03":
        observed = {
            field: facts[field]["value"]
            for field in (
                "access_count",
                "anomaly_count",
                "anomaly_rate",
                "avg_daily_risk",
                "observed_days",
                "important_success",
                "unique_users",
            )
        }
        return observed, bool(observed["observed_days"])
    observed = {
        field: facts[field]["value"]
        for field in (
            "unique_devices",
            "entrance_devices",
            "reach_pct",
            "total_visits",
            "valid_dwell_visits",
            "mean_dwell_min",
            "dwell_ge_5min_pct",
            "same_day_revisit_pct",
        )
    }
    return observed, observed["reach_pct"] is not None


def verify_cases(app: "Runtime", definition: dict, cases_file: Path) -> list[dict]:
    cases = json.loads(cases_file.read_text())
    require(isinstance(cases, list) and 2 <= len(cases) <= 20, "INVALID_CONTENT", 422)
    reports = []
    seen_ids = set()
    variants = set()
    for case in cases:
        require(case["id"] not in seen_ids, "INVALID_CONTENT", 422)
        seen_ids.add(case["id"])
        sources = _case_sources(definition, case, cases_file.parent)
        calculated = compute(
            definition,
            sources,
            case["scope_values"],
            datetime.fromisoformat(case["period_start"]),
            datetime.fromisoformat(case["period_end"]),
            analysis_at=datetime.now(UTC),
        )
        facts = calculated.facts
        observed, available = _observed(definition["template_key"], facts)
        variants.add(available)
        require(
            observed == case["expected"],
            "INVALID_CONTENT",
            422,
            f"공용 양식 시험 {case['id']}의 기대 결과가 다릅니다.",
        )
        body = generated_body(
            definition,
            [],
            {"values": []},
            facts=facts,
            provenance=calculated.provenance,
            structure_only=True,
        )
        bound = bind(
            definition, body, revision_id=uid(), template_id=uid(), editable=False
        )
        rendered = render(app.renderer, definition["title"], bound)
        reports.append(
            {
                **observed,
                "id": case["id"],
                "source_sha256": {
                    source.role_id: sha(source.content) for source in sources
                },
                "preview_bytes": len(rendered),
                "preview_sha256": sha(rendered),
            }
        )
    require(variants == {False, True}, "INVALID_CONTENT", 422)
    return reports


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _verify_existing_public_flow(app: "Runtime", u: UnitOfWork, row: dict) -> None:
    schema = row["schema"]
    require(isinstance(schema, dict), "IDEMPOTENCY_CONFLICT", 409)
    public_definition = public_template_schema(schema)
    validate(SCHEMAS["TemplateDefinition"], public_definition)
    validate_chart_series_labels(schema)
    validate_row_cell_bindings(schema)
    metadata = schema.get(FLOW_VERIFICATION_METADATA)
    layout = schema.get(FLOW_PRINT_LAYOUT)
    definition_sha256 = digest(approved_template_definition_payload(schema))
    public_definition_sha256 = digest(public_definition)
    layout_sha256 = digest(layout) if isinstance(layout, dict) else None
    source_sha256 = (
        metadata.get("source_sha256") if isinstance(metadata, dict) else None
    )
    registration_source = (
        metadata.get("registration_source") if isinstance(metadata, dict) else None
    )
    persisted_fields = template_fields(schema)

    require(
        isinstance(metadata, dict)
        and public_definition.get("definition_format") == "flow_v2"
        and public_definition.get("owner") == {"kind": "public"}
        and row["definition_format"] == persisted_fields["definition_format"]
        and row["catalog_visibility"] == persisted_fields["catalog_visibility"]
        and row["definition_digest"] == persisted_fields["definition_digest"]
        and _is_sha256(source_sha256)
        and metadata.get("definition_sha256")
        in (definition_sha256, public_definition_sha256)
        and metadata.get("public_definition_sha256", public_definition_sha256)
        == public_definition_sha256
        and (
            (layout_sha256 is None and "print_layout_sha256" not in metadata)
            or metadata.get("print_layout_sha256", layout_sha256) == layout_sha256
        ),
        "IDEMPOTENCY_CONFLICT",
        409,
    )

    if registration_source == "default_catalog":
        require(
            catalog_manifest_supports_template(
                metadata.get("catalog_manifest_sha256"),
                row["template_key"],
                row["version"],
            )
            and registration_source == "default_catalog"
            and metadata.get("definition_sha256") == definition_sha256
            and metadata.get("public_definition_sha256") == public_definition_sha256
            and _is_sha256(metadata.get("print_layout_sha256"))
            and metadata.get("print_layout_sha256") == layout_sha256
            and _is_sha256(metadata.get("catalog_manifest_sha256"))
            and metadata
            == {
                "definition_sha256": definition_sha256,
                "public_definition_sha256": public_definition_sha256,
                "source_sha256": source_sha256,
                "print_layout_sha256": layout_sha256,
                "catalog_manifest_sha256": metadata.get("catalog_manifest_sha256"),
                "registration_source": "default_catalog",
            },
            "IDEMPOTENCY_CONFLICT",
            409,
        )
    elif registration_source == "cli":
        cases = metadata.get("cases")
        require(
            metadata.get("definition_sha256") == definition_sha256
            and metadata.get("public_definition_sha256") == public_definition_sha256
            and (
                (layout_sha256 is None and "print_layout_sha256" not in metadata)
                or (
                    _is_sha256(metadata.get("print_layout_sha256"))
                    and metadata.get("print_layout_sha256") == layout_sha256
                )
            )
            and "catalog_manifest_sha256" not in metadata,
            "IDEMPOTENCY_CONFLICT",
            409,
        )
        require(
            isinstance(cases, list)
            and 2 <= len(cases) <= 20
            and all(
                isinstance(case, dict)
                and isinstance(case.get("id"), str)
                and _is_sha256(case.get("preview_sha256"))
                and type(case.get("preview_bytes")) is int
                and case["preview_bytes"] > 0
                and isinstance(case.get("source_sha256"), dict)
                and bool(case["source_sha256"])
                and all(_is_sha256(value) for value in case["source_sha256"].values())
                for case in cases
            ),
            "IDEMPOTENCY_CONFLICT",
            409,
        )
    else:
        require(
            registration_source is None
            and row["version"] < CURRENT_PUBLIC_CATALOG_VERSION,
            "IDEMPOTENCY_CONFLICT",
            409,
        )
        if manifest_sha256 := metadata.get("catalog_manifest_sha256"):
            require(
                catalog_manifest_supports_template(
                    manifest_sha256, row["template_key"], row["version"]
                ),
                "IDEMPOTENCY_CONFLICT",
                409,
            )

    assets = u.rows("report_template_assets", template_id=row["id"], live=False)
    require(
        len(assets) == 1
        and assets[0]["asset_role"] == "source"
        and assets[0]["filename"] == "source.pdf"
        and assets[0]["media_type"] == "application/pdf"
        and assets[0]["object_key"]
        == _template_asset_key(row["template_key"], row["version"], "source.pdf")
        and assets[0]["sha256"] == source_sha256,
        "IDEMPOTENCY_CONFLICT",
        409,
    )
    source = app.storage.read_if_exists(assets[0]["object_key"])
    require(
        source is not None
        and len(source) == assets[0]["size_bytes"]
        and sha(source) == source_sha256,
        "IDEMPOTENCY_CONFLICT",
        409,
    )


def register_verified(
    app: "Runtime",
    definition: dict,
    original: bytes,
    catalog: dict,
    cases: Path | None,
    *,
    version: int,
    reference_layout: bool = False,
    expected_definition_sha256: str | None = None,
    catalog_manifest_sha256: str | None = None,
) -> dict:
    is_default_catalog = catalog_manifest_sha256 is not None
    test_catalog_enabled = bool(
        app.config.app_env == "test"
        and getattr(app.config, "install_default_catalog_in_test", False)
        and app.config.use_test_adapters
        and isinstance(app.storage, LocalStorage)
    )
    require(
        (
            not is_default_catalog
            and app.config.app_env in {"test", "development"}
            and isinstance(app.storage, LocalStorage)
            and cases is not None
        )
        or (
            is_default_catalog
            and (
                app.config.app_env in {"development", "staging", "production"}
                or test_catalog_enabled
            )
            and _is_sha256(catalog_manifest_sha256)
            and type(version) is int
            and 0 < version <= 2147483647
            and version <= CURRENT_PUBLIC_CATALOG_VERSION
            and catalog_manifest_supports_template(
                catalog_manifest_sha256, definition.get("template_key"), version
            )
            and catalog_manifest_sha256
            == PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION.get(
                CURRENT_PUBLIC_CATALOG_VERSION
            )
            and cases is None
        ),
        "INVALID_STATE",
        409,
    )
    key = definition["template_key"]
    allowed = next(
        (row for row in catalog["templates"] if row["template_key"] == key), None
    )
    require(
        allowed and allowed["catalog_visibility"] == definition["catalog_visibility"],
        "INVALID_CONTENT",
        422,
    )
    public_definition = public_template_schema(definition)
    validate(SCHEMAS["TemplateDefinition"], public_definition)
    user_authored_fields = _validate_user_authored_fields(definition)
    validate_chart_series_labels(definition)
    plan = definition["calculation_plan"]
    definition_sha256 = digest(approved_template_definition_payload(definition))
    public_definition_sha256 = digest(public_definition)
    source_sha256 = sha(original)
    require(
        type(version) is int
        and 0 < version <= 2147483647
        and definition["owner"] == {"kind": "public"}
        and key in PUBLIC_DOMAINS
        and plan["mode"] == "domain"
        and allowed_public_domain(key, (plan["module_key"], plan["rule_version"]))
        and definition["catalog_visibility"]
        == allowed["catalog_visibility"]
        == ("template_only" if key == "D04-03" else "official")
        and original.startswith(b"%PDF-")
        and (
            expected_definition_sha256 is None
            or definition_sha256 == expected_definition_sha256
        )
        and source_sha256 == allowed["pdf_sha256"],
        "INVALID_CONTENT",
        422,
    )
    registered = {
        **definition,
        FLOW_VERIFICATION_METADATA: {
            "definition_sha256": definition_sha256,
            "public_definition_sha256": public_definition_sha256,
            "source_sha256": source_sha256,
        },
    }
    if reference_layout:
        from app.modules.report.public_print_layout import load_profile

        profile = load_profile(registered, version=version)
        require(profile is not None, "INVALID_CONTENT", 422)
        registered = {**registered, FLOW_PRINT_LAYOUT: profile}
    validate_row_cell_bindings(registered)
    verification = {
        "definition_sha256": definition_sha256,
        "public_definition_sha256": public_definition_sha256,
        "source_sha256": source_sha256,
    }
    if cases is not None:
        verification["cases"] = verify_cases(app, registered, cases)
    if FLOW_PRINT_LAYOUT in registered:
        verification["print_layout_sha256"] = digest(registered[FLOW_PRINT_LAYOUT])
    if is_default_catalog:
        verification.update(
            catalog_manifest_sha256=catalog_manifest_sha256,
            registration_source="default_catalog",
        )
    else:
        verification["registration_source"] = "cli"

    storage_key = _template_asset_key(key, version, "source.pdf")
    with app.engine.begin() as connection:
        u = UnitOfWork(connection)
        lock_object(u, "template:" + key)
        versions = u.rows(
            "report_templates",
            template_key=key,
            owner_id=None,
            owner_company_id=None,
            lock=True,
        )
        for prior in versions:
            if prior["schema"].get("definition_format") == "flow_v2":
                _verify_existing_public_flow(app, u, prior)

        existing = next((row for row in versions if row["version"] == version), None)
        if existing:
            _verify_existing_public_flow(app, u, existing)
            existing_verification = existing["schema"][FLOW_VERIFICATION_METADATA]
            require(
                existing_verification.get("source_sha256") == source_sha256
                and public_template_schema(existing["schema"]) == public_definition
                and existing["schema"].get(USER_AUTHORED_SECTIONS, [])
                == user_authored_fields
                and existing["schema"].get(FLOW_PRINT_LAYOUT)
                == registered.get(FLOW_PRINT_LAYOUT),
                "IDEMPOTENCY_CONFLICT",
            )
        latest = max(versions, key=lambda row: row["version"]) if versions else None
        if latest and latest["version"] > version:
            _verify_existing_public_flow(app, u, latest)
            if is_default_catalog:
                return _template_response(latest)
            require(
                existing is not None,
                "INVALID_STATE",
                409,
                "요청한 버전보다 상위 버전이 이미 등록되어 있습니다.",
            )
        if existing:
            assets = u.rows("report_template_assets", template_id=existing["id"])
            require(
                len(assets) == 1
                and assets[0]["asset_role"] == "source"
                and assets[0]["filename"] == "source.pdf"
                and assets[0]["media_type"] == "application/pdf"
                and assets[0]["object_key"] == storage_key
                and assets[0]["sha256"] == source_sha256
                and assets[0]["size_bytes"] == len(original),
                "IDEMPOTENCY_CONFLICT",
            )
            require(
                app.storage.read_if_exists(storage_key) == original,
                "INVALID_STATE",
            )
            return _template_response(existing)
        if not is_default_catalog:
            from app.modules.report.public_print_layout import (
                PUBLIC_LAYOUT_SOURCE_HASHES,
            )

            require(
                not versions
                or key not in PUBLIC_LAYOUT_SOURCE_HASHES
                or reference_layout,
                "VALIDATION_ERROR",
                422,
                "등록된 원본 profile이 있는 양식의 신규 버전에는 --reference-layout이 필요합니다.",
            )
        require(
            not versions or version > max(row["version"] for row in versions),
            "INVALID_STATE",
        )
        _ensure_template_asset(app.storage, storage_key, original)
        template = u.add(
            "report_templates",
            owner_id=None,
            template_key=key,
            version=version,
            schema={**registered, FLOW_VERIFICATION_METADATA: verification},
            enabled=True,
        )
        u.add(
            "report_template_assets",
            template_id=template["id"],
            asset_role="source",
            filename="source.pdf",
            media_type="application/pdf",
            object_key=storage_key,
            sha256=source_sha256,
            size_bytes=len(original),
        )
        return _template_response(template)


def register_catalog_default(
    app: "Runtime",
    definition: dict,
    original: bytes,
    *,
    version: int,
    catalog_visibility: str,
    expected_definition_sha256: str,
    expected_source_sha256: str,
    catalog_manifest_sha256: str,
) -> dict:
    """Install one release-reviewed public template into the default catalog."""
    return register_verified(
        app,
        definition,
        original,
        {
            "templates": [
                {
                    "template_key": definition["template_key"],
                    "catalog_visibility": catalog_visibility,
                    "pdf_sha256": expected_source_sha256,
                }
            ]
        },
        None,
        version=version,
        reference_layout=True,
        expected_definition_sha256=expected_definition_sha256,
        catalog_manifest_sha256=catalog_manifest_sha256,
    )
