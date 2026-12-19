import json
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.contracts import digest
from app.core.template_payload import (
    FLOW_PRINT_LAYOUT,
    USER_AUTHORED_SECTIONS,
    approved_template_definition_payload,
    public_template_schema,
)
from app.modules.report.public_print_layout import PUBLIC_LAYOUT_SOURCE_HASHES
from app.modules.settings.service import (
    enabled_templates,
)
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage
from app.use_cases import default_catalog, public_flow_templates
from app.use_cases.catalog_contract import (
    CURRENT_PUBLIC_CATALOG_VERSION,
    PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION,
    catalog_manifest_supports_template,
)
from app.use_cases.default_catalog import _read_public_catalog, ensure_default_catalog


def test_default_public_catalog_contains_only_the_30_approved_forms():
    manifest_sha256, templates = _read_public_catalog()
    version_3_keys = {
        "D03-01",
        "D04-01",
        "D04-02",
        "D04-03",
        "D04-04",
        "D04-05",
        "D06-01",
        "D08-03",
    }
    version_4_keys = {"D11-01"}

    assert len(manifest_sha256) == 64
    assert len(templates) == 30
    assert CURRENT_PUBLIC_CATALOG_VERSION == 4
    assert catalog_manifest_supports_template(
        PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION[3], "D11-01", 3
    )
    assert not catalog_manifest_supports_template(
        PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION[3], "D11-01", 4
    )
    assert {
        definition["template_key"]: version
        for definition, _, version, _, _ in templates
    } == {
        definition["template_key"]: 4
        if definition["template_key"] in version_4_keys
        else 3
        if definition["template_key"] in version_3_keys
        else 2
        for definition, *_ in templates
    }
    assert {definition["template_key"] for definition, _, _, _, _ in templates} == set(
        PUBLIC_LAYOUT_SOURCE_HASHES
    )
    assert Counter(
        definition["catalog_visibility"] for definition, _, _, _, _ in templates
    ) == {"official": 29, "template_only": 1}
    assert all(
        sha256(source_path.read_bytes()).hexdigest() == source_sha256
        for _, source_path, _, _, source_sha256 in templates
    )
    manifest = json.loads(
        (default_catalog._PUBLIC_DIRECTORY / "catalog.json").read_text()
    )
    policy_definition = next(
        definition
        for definition, *_ in templates
        if definition["template_key"] == "D04-04"
    )
    policy = policy_definition[USER_AUTHORED_SECTIONS]
    expected_hash = next(
        row["definition_sha256"]
        for row in manifest["templates"]
        if row["template_key"] == "D04-04"
    )
    assert policy
    assert expected_hash == digest(
        approved_template_definition_payload(policy_definition)
    )
    assert expected_hash != digest(public_template_schema(policy_definition))
    changed_policy = deepcopy(policy_definition)
    changed_policy[USER_AUTHORED_SECTIONS] = []
    assert digest(approved_template_definition_payload(changed_policy)) != expected_hash


def _read_legacy_v2_catalog() -> tuple[str, list[tuple[dict, Path, int, str, str]]]:
    manifest_bytes = (
        Path(__file__).resolve().parent
        / "fixtures"
        / "default_catalog"
        / "catalog-v2.json"
    ).read_bytes()
    manifest_sha256 = sha256(manifest_bytes).hexdigest()
    assert manifest_sha256 == PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION[2]
    manifest = json.loads(manifest_bytes)
    templates = []

    for row in manifest["templates"]:
        key = row["template_key"]
        definition_path = default_catalog._PUBLIC_DIRECTORY / row["definition_file"]
        source_path = default_catalog._PUBLIC_DIRECTORY / row["source_file"]
        definition = json.loads(definition_path.read_text(encoding="utf-8"))
        if key == "D11-01":
            definition["document_spec"]["groups"] = [
                {"id": "month_summary", "title": "비용 개요 보고서"},
                {"id": "details", "title": "비용 순위, 비교 및 배분 품질"},
            ]
            for block in definition["document_spec"]["blocks"]:
                block["visibility_group"] = (
                    "month_summary"
                    if block["visibility_group"] == "overall_cost_summary"
                    or block["id"] == "service_composition"
                    else "details"
                )
        legacy_count_block = {
            "D04-01": "document_count",
            "D04-02": "b_document_count",
        }.get(key)
        if legacy_count_block:
            # These count labels were added to the approved definitions in v3.
            next(
                block
                for block in definition["document_spec"]["blocks"]
                if block["id"] == legacy_count_block
            ).pop("display_unit_label", None)

        definition_sha256 = digest(approved_template_definition_payload(definition))
        source_sha256 = sha256(source_path.read_bytes()).hexdigest()
        assert row["version"] == 2
        assert definition_sha256 == row["definition_sha256"]
        assert source_sha256 == row["source_sha256"]
        templates.append((definition, source_path, 2, definition_sha256, source_sha256))

    assert len(templates) == 30
    return manifest_sha256, templates


def _install_legacy_v2_catalog(
    app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_sha256, templates = _read_legacy_v2_catalog()
    with monkeypatch.context() as legacy_release:
        legacy_release.setattr(
            default_catalog,
            "_read_public_catalog",
            lambda: (manifest_sha256, templates),
        )
        legacy_release.setattr(
            public_flow_templates, "CURRENT_PUBLIC_CATALOG_VERSION", 2
        )
        ensure_default_catalog(app)


def test_default_catalog_installs_34_templates_idempotently_and_preserves_disabled(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    app = SimpleNamespace(
        config=SimpleNamespace(app_env="development"),
        engine=engine,
        storage=LocalStorage(tmp_path / "storage"),
    )
    try:
        ensure_default_catalog(app)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            rows = u.rows("report_templates", owner_id=None, owner_company_id=None)
            assert len(rows) == 34
            assert Counter(row["catalog_visibility"] for row in rows) == {
                "official": 33,
                "template_only": 1,
            }
            assert all(row["enabled"] for row in rows)
            assert u.one("report_templates", template_key="D11-01", version=4)
            assert u.one("report_templates", template_key="D11-01", version=3) is None
            assert len(u.rows("report_template_assets")) == 38
            original_versions = {
                (row["template_key"], row["version"]): row["id"] for row in rows
            }
            disabled = next(row for row in rows if row["template_key"] == "D04-01")
            u.change("report_templates", {"id": disabled["id"]}, enabled=False)
            native = next(row for row in rows if row["template_key"] == "weekly_report")
            u.change("report_templates", {"id": native["id"]}, enabled=False)

        ensure_default_catalog(app)

        with engine.begin() as connection:
            rows = UnitOfWork(connection).rows(
                "report_templates", owner_id=None, owner_company_id=None
            )
            assert len(rows) == 34
            assert {
                (row["template_key"], row["version"]): row["id"] for row in rows
            } == original_versions
            assert not next(row for row in rows if row["template_key"] == "D04-01")[
                "enabled"
            ]
            assert not next(
                row for row in rows if row["template_key"] == "weekly_report"
            )["enabled"]
    finally:
        engine.dispose()


def test_v2_카탈로그_업그레이드는_템플릿과_승인본을_보존하고_최신양식을_선택한다(
    postgres_database_url, tmp_path, monkeypatch
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "storage")
    app = SimpleNamespace(
        config=SimpleNamespace(app_env="development"), engine=engine, storage=storage
    )
    try:
        _install_legacy_v2_catalog(app, monkeypatch)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            current = u.one("report_templates", template_key="D04-04", version=2)
            assert current is not None
            assert (
                len(u.rows("report_templates", owner_id=None, owner_company_id=None))
                == 34
            )
            original_template_ids = {
                row["id"]
                for row in u.rows(
                    "report_templates", owner_id=None, owner_company_id=None
                )
            }
            original_asset_ids = {row["id"] for row in u.rows("report_template_assets")}
            assert len(original_asset_ids) == 38
            legacy_schema = deepcopy(current["schema"])
            layout_snapshot = deepcopy(legacy_schema[FLOW_PRINT_LAYOUT])
            asset = u.one("report_template_assets", template_id=current["id"])
            assert asset is not None
            source = storage.read(asset["object_key"])
            assert sha256(source).hexdigest() == asset["sha256"]

            user_id = str(uuid4())
            u.add(
                "users",
                id=user_id,
                google_sub=f"catalog-version-{user_id}",
                email=f"{user_id}@example.test",
                display_name="버전 참조 보존 사용자",
                status="active",
                state_version=1,
            )
            workflow = u.add(
                "workflows",
                owner_id=user_id,
                owner_company_id=None,
                start_key=f"catalog-version-{user_id}",
                assignee_user_id=user_id,
                created_by=user_id,
            )
            report = u.add(
                "reports",
                owner_id=user_id,
                owner_company_id=None,
                workflow_id=workflow["id"],
                known_max_version=1,
                state_version=1,
            )
            revision = u.add(
                "report_revisions",
                owner_id=user_id,
                owner_company_id=None,
                workflow_id=workflow["id"],
                report_id=report["id"],
                run_id=None,
                version_no=1,
                title="기존 양식 버전으로 만든 보고서",
                body={"body_format": "template_v2", "data": {}},
                template_id=current["id"],
                source_refs=[],
                delivery_config={"recipients": [], "output_format": "pdf"},
                created_by=user_id,
            )
            u.change("reports", {"id": report["id"]}, latest_revision_id=revision["id"])
            approval_snapshot = {
                "report_id": report["id"],
                "revision_id": revision["id"],
                "template_id": current["id"],
            }
            review_request = u.add(
                "review_requests",
                revision_id=revision["id"],
                workflow_id=workflow["id"],
                sender_user_id=user_id,
                reviewer_id=user_id,
                status="approved",
                assigned_at=u.timestamp,
                requested_at=u.timestamp,
                decided_at=u.timestamp,
                config_digest=digest({"reviewer_id": user_id}),
            )
            approval = u.add(
                "approvals",
                review_request_id=review_request["id"],
                revision_id=revision["id"],
                reviewer_id=user_id,
                approved_at=u.timestamp,
                snapshot=approval_snapshot,
                snapshot_sha256=digest(approval_snapshot),
            )

        ensure_default_catalog(app)

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            rows = u.rows("report_templates", owner_id=None, owner_company_id=None)
            assets = u.rows("report_template_assets")
            assert len(rows) == 43
            assert len(assets) == 47
            assert original_template_ids <= {row["id"] for row in rows}
            assert original_asset_ids <= {row["id"] for row in assets}
            preserved_public = u.get("report_templates", current["id"])
            assert preserved_public["version"] == 2
            assert preserved_public["schema"] == legacy_schema
            assert preserved_public["schema"][FLOW_PRINT_LAYOUT] == layout_snapshot
            assert u.get("report_template_assets", asset["id"]) == asset
            assert storage.read(asset["object_key"]) == source
            assert (
                u.get("reports", report["id"])["latest_revision_id"] == revision["id"]
            )
            preserved_revision = u.get("report_revisions", revision["id"])
            assert preserved_revision["template_id"] == current["id"]
            assert u.get("approvals", approval["id"])["snapshot"] == approval_snapshot
            assert u.get("approvals", approval["id"])["revision_id"] == revision["id"]
            assert (
                u.get("approvals", approval["id"])["review_request_id"]
                == (review_request["id"])
            )

            options = enabled_templates(u, owner_id=user_id)
            assert (
                next(item for item in options if item["template_key"] == "D04-04")[
                    "version"
                ]
                == 3
            )
            assert (
                next(
                    item for item in options if item["template_key"] == "weekly_report"
                )["version"]
                == 3
            )
            assert (
                next(item for item in options if item["template_key"] == "D11-01")[
                    "version"
                ]
                == 4
            )
            assert u.one("report_templates", template_key="D11-01", version=4)
            assert (
                u.one("report_templates", template_key="D04-04", version=3) is not None
            )
            template_ids_after_upgrade = {row["id"] for row in rows}
            asset_ids_after_upgrade = {row["id"] for row in assets}

        ensure_default_catalog(app)

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            rows = u.rows("report_templates", owner_id=None, owner_company_id=None)
            assets = u.rows("report_template_assets")
            assert len(rows) == 43
            assert len(assets) == 47
            assert {row["id"] for row in rows} == template_ids_after_upgrade
            assert {row["id"] for row in assets} == asset_ids_after_upgrade
            assert (
                u.get("report_revisions", revision["id"])["template_id"]
                == current["id"]
            )
    finally:
        engine.dispose()
