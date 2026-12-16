"""Verify and register a separate flow version of an existing native template."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.contracts import digest
from app.core.exceptions import require
from app.core.template_payload import FLOW_VERIFICATION_METADATA, public_template_schema
from app.modules.report import native_expense
from app.modules.report.bound_document import bind
from app.modules.report.calculations import PreparedInput
from app.modules.report.flow_generation import generated_body
from app.modules.report.flow_pdf import render
from app.modules.report.flow_print_layout import validate_row_cell_bindings
from app.modules.report.native_flow import document_facts
from app.modules.settings.templates import (
    _ensure_template_asset,
    _template_asset_key,
    _template_response,
    _verify_attached_template_assets,
    validate_template_registration,
)
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.files import LocalStorage, lock_object, sha
from app.use_cases.native_definition import APPROVED_VERSIONS, convert

if TYPE_CHECKING:
    from app.bootstrap import Runtime

DOCX_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)


def _verify_preview(app: "Runtime", definition: dict) -> str:
    start = datetime(2025, 2, 3, tzinfo=UTC)
    end = datetime(2025, 2, 10, tzinfo=UTC)
    metadata = document_facts(
        definition,
        actor_name="가상 검증 작성자",
        created_at=end,
        report_start=start,
        report_end=end,
        zone=ZoneInfo("Asia/Seoul"),
    )
    facts, evidence = metadata.facts, metadata.provenance
    if definition["calculation_plan"]["mode"] == "domain":
        receipts = PreparedInput(
            native_expense.ROLE,
            str(UUID(int=1)),
            "csv",
            b"receipt_id,expense_date,vendor,item,account,description,supply_krw,vat_krw\n"
            b"case_1,2025-02-04,example,software,,,10000,600\n"
            b"case_2,2025-02-05,example,books,,,4000,0\n",
        )
        result = native_expense.compute(definition, [receipts], start, end)
        totals = result.facts["expense_items"]["rows"]["total"]
        require(
            [totals[column]["value"] for column in native_expense.AMOUNTS]
            == [14000, 600, 14600],
            "INVALID_CONTENT",
            422,
        )
        facts = {**facts, **result.facts}
        evidence = {**evidence, **result.provenance}
    body = generated_body(
        definition,
        [],
        {"values": []},
        facts=facts,
        provenance=evidence,
        structure_only=True,
    )
    bound = bind(definition, body, revision_id=uid(), template_id=uid(), editable=False)
    return sha(render(app.renderer, definition["title"], bound))


def register_native_flow(
    app: "Runtime",
    legacy_definition: dict,
    markdown: bytes,
    docx: bytes,
    *,
    source_layout: bool = False,
    source_version: int | None = None,
) -> dict:
    require(
        app.config.app_env == "test"
        and app.config.use_test_adapters
        and not app.config.uses_real_ai
        and isinstance(app.storage, LocalStorage),
        "INVALID_STATE",
        409,
    )
    key, version, schema = (
        legacy_definition["template_key"],
        legacy_definition["version"],
        legacy_definition["schema"],
    )
    require(APPROVED_VERSIONS.get(key) == version, "INVALID_CONTENT", 422)
    validate_template_registration(
        key,
        version,
        schema,
        markdown_data=markdown,
        docx_data=docx,
        storage=app.storage,
    )
    if source_layout:
        from app.use_cases.native_source_layout import convert_source_layout

        definition = convert_source_layout(legacy_definition, markdown, docx)
    else:
        definition = convert(legacy_definition, markdown, docx)
    validate_row_cell_bindings(definition)
    require(
        source_version is None
        or source_layout
        and type(source_version) is int
        and version + 2 <= source_version <= 2147483647,
        "INVALID_CONTENT",
        422,
    )
    target_version = (
        source_version
        if source_version is not None
        else version + (2 if source_layout else 1)
    )
    stored_docx = sha(docx)
    storage_key = _template_asset_key(key, target_version, "template.docx")
    with app.engine.begin() as connection:
        store = UnitOfWork(connection)
        lock_object(store, "template:" + key)
        legacy = store.one(
            "report_templates",
            template_key=key,
            version=version,
            owner_id=None,
            owner_company_id=None,
            lock=True,
        )
        require(
            legacy and legacy["enabled"] and legacy["schema"] == schema,
            "INVALID_STATE",
            409,
        )
        legacy_assets = {
            asset["asset_role"]: asset
            for asset in store.rows("report_template_assets", template_id=legacy["id"])
        }
        require(legacy_assets.keys() == {"markdown", "docx"}, "INVALID_STATE", 409)
        _verify_attached_template_assets(
            legacy_assets, key, version, markdown, docx, app.storage
        )
        existing = store.one(
            "report_templates",
            template_key=key,
            version=target_version,
            owner_id=None,
            owner_company_id=None,
            lock=True,
        )
        if existing:
            original = store.one(
                "report_template_assets",
                template_id=existing["id"],
                asset_role="source",
            )
            require(
                {
                    k: v
                    for k, v in existing["schema"].items()
                    if k != FLOW_VERIFICATION_METADATA
                }
                == definition
                and original
                and original["sha256"] == stored_docx
                and original["object_key"] == storage_key
                and app.storage.read_if_exists(storage_key) == docx,
                "IDEMPOTENCY_CONFLICT",
                409,
            )
            return _template_response(existing)
        if source_layout:
            predecessor = store.one(
                "report_templates",
                template_key=key,
                version=version + 1,
                owner_id=None,
                owner_company_id=None,
            )
            require(
                predecessor is None
                or {
                    k: v
                    for k, v in predecessor["schema"].items()
                    if k != FLOW_VERIFICATION_METADATA
                }
                == convert(legacy_definition, markdown, docx),
                "INVALID_STATE",
                409,
            )
        for previous in store.rows(
            "report_templates",
            template_key=key,
            owner_id=None,
            owner_company_id=None,
        ):
            if (
                previous["version"] <= version
                or source_layout
                and previous["version"] == version + 1
            ):
                continue
            previous_schema = previous["schema"]
            proof = previous_schema.get(FLOW_VERIFICATION_METADATA, {})
            asset = store.one(
                "report_template_assets",
                template_id=previous["id"],
                asset_role="source",
            )
            require(
                source_layout
                and previous["version"] < target_version
                and previous_schema.get("render_spec", {}).get("layout_version") == 2
                and proof.get("legacy_version") == version
                and proof.get("definition_sha256")
                == digest(public_template_schema(previous_schema))
                and proof.get("source_sha256") == stored_docx
                and proof.get("markdown_sha256") == sha(markdown)
                and asset
                and asset["sha256"] == stored_docx
                and asset["object_key"]
                == _template_asset_key(key, previous["version"], "template.docx")
                and app.storage.read_if_exists(asset["object_key"]) == docx,
                "INVALID_STATE",
                409,
            )
        verification = {
            "definition_sha256": digest(public_template_schema(definition)),
            "source_sha256": stored_docx,
            "markdown_sha256": sha(markdown),
            "legacy_version": version,
            "preview_sha256": _verify_preview(app, definition),
        }
        _ensure_template_asset(app.storage, storage_key, docx)
        template = store.add(
            "report_templates",
            template_key=key,
            owner_id=None,
            version=target_version,
            schema={**definition, FLOW_VERIFICATION_METADATA: verification},
            enabled=True,
        )
        store.add(
            "report_template_assets",
            template_id=template["id"],
            asset_role="source",
            filename="template.docx",
            media_type=DOCX_MEDIA_TYPE,
            object_key=storage_key,
            sha256=stored_docx,
            size_bytes=len(docx),
        )
        return _template_response(template)
