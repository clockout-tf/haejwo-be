import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient

from app.core.config import Config
from app.core.contracts import digest
from app.core.exceptions import AppError
from app.core.template_payload import (
    FLOW_PRINT_LAYOUT,
    FLOW_VERIFICATION_METADATA,
    USER_AUTHORED_SECTIONS,
    approved_template_definition_payload,
    public_template_schema,
)
from app.main import create_app
from app.modules.auth.service import issue_session
from app.modules.report.public_print_layout import PUBLIC_LAYOUT_SOURCE_HASHES
from app.modules.settings.service import (
    enabled_templates,
    initialize,
    template_if_enabled,
)
from app.modules.settings.templates import register_template
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage
from app.use_cases import default_catalog, public_flow_templates
from app.use_cases.catalog_contract import PUBLIC_CATALOG_MANIFEST_SHA256_BY_VERSION
from app.use_cases.default_catalog import _read_public_catalog, ensure_default_catalog
from app.use_cases.public_flow_templates import _template_asset_key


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
        "D11-01",
    }

    assert len(manifest_sha256) == 64
    assert len(templates) == 30
    assert {
        definition["template_key"]: version
        for definition, _, version, _, _ in templates
    } == {
        definition["template_key"]: 3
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


def test_hashed_catalog_and_native_markdown_sources_use_lf():
    sources = [default_catalog._PUBLIC_DIRECTORY / "catalog.json"]
    sources.extend(
        default_catalog._NATIVE_DIRECTORY / f"{stem}.md"
        for stem in default_catalog._NATIVE_FILES.values()
    )

    assert all(b"\r" not in source.read_bytes() for source in sources)


def test_default_catalog_does_not_touch_test_runtime():
    ensure_default_catalog(SimpleNamespace(config=SimpleNamespace(app_env="test")))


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


@pytest.mark.parametrize(
    ("template_key", "corruption"),
    [
        ("D04-04", "definition"),
        ("D04-04", "author_policy"),
        ("D04-04", "verification_definition"),
        ("D04-04", "verification_public_definition"),
        ("D04-04", "verification_source"),
        ("D04-04", "verification_print_layout"),
        ("D04-04", "verification_definition_missing"),
        ("D04-04", "verification_public_definition_missing"),
        ("D04-04", "verification_source_missing"),
        ("D04-04", "verification_print_layout_missing"),
        ("D04-04", "verification_manifest_missing"),
        ("D04-04", "verification_registration_source_missing"),
        ("D04-04", "db_definition_digest"),
        ("D04-04", "db_definition_format"),
        ("D04-04", "db_catalog_visibility"),
        ("D04-04", "source"),
        ("weekly_report", "definition"),
        ("weekly_report", "source"),
    ],
)
def test_default_catalog_rejects_corrupted_same_version_definition_or_source(
    postgres_database_url, tmp_path, template_key, corruption
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "storage")
    app = SimpleNamespace(
        config=SimpleNamespace(app_env="development"),
        engine=engine,
        storage=storage,
    )
    try:
        ensure_default_catalog(app)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            template = u.one(
                "report_templates",
                template_key=template_key,
                **({"version": 3} if template_key == "D04-04" else {}),
            )
            assert template is not None
            if corruption == "definition":
                altered_schema = deepcopy(template["schema"])
                altered_schema["title"] = "변경된 기존 정의"
                u.change(
                    "report_templates", {"id": template["id"]}, schema=altered_schema
                )
            elif corruption == "author_policy":
                altered_schema = deepcopy(template["schema"])
                altered_schema[USER_AUTHORED_SECTIONS] = []
                u.change(
                    "report_templates", {"id": template["id"]}, schema=altered_schema
                )
            elif corruption.startswith("verification_"):
                verification_key = {
                    "verification_definition": "definition_sha256",
                    "verification_public_definition": "public_definition_sha256",
                    "verification_source": "source_sha256",
                    "verification_print_layout": "print_layout_sha256",
                    "verification_manifest": "catalog_manifest_sha256",
                }.get(corruption.removesuffix("_missing"))
                altered_schema = deepcopy(template["schema"])
                altered_verification = deepcopy(
                    altered_schema[FLOW_VERIFICATION_METADATA]
                )
                if corruption.endswith("_missing"):
                    if corruption == "verification_registration_source_missing":
                        altered_verification.pop("registration_source")
                    else:
                        altered_verification.pop(verification_key)
                else:
                    altered_verification[verification_key] = "0" * 64
                altered_schema[FLOW_VERIFICATION_METADATA] = altered_verification
                u.change(
                    "report_templates", {"id": template["id"]}, schema=altered_schema
                )
            elif corruption.startswith("db_"):
                column = corruption.removeprefix("db_")
                value = {
                    "definition_digest": "0" * 64,
                    "definition_format": "docx_v1",
                    "catalog_visibility": "template_only",
                }[column]
                u.change("report_templates", {"id": template["id"]}, **{column: value})
            else:
                role = "source" if template_key.startswith("D") else "markdown"
                asset = u.one(
                    "report_template_assets",
                    template_id=template["id"],
                    asset_role=role,
                )
                assert asset is not None
                storage.put(asset["object_key"], b"tampered source")

        with pytest.raises(AppError):
            ensure_default_catalog(app)
    finally:
        engine.dispose()


def test_dashboard_lists_default_catalog_after_member_app_startup(
    postgres_database_url, tmp_path, monkeypatch
):
    class DocumentIndexProbe:
        def __init__(self, url, *, ca_certs=""):
            self.url = url
            self.ca_certs = ca_certs

    monkeypatch.setattr("app.platform.document_index.DocumentIndex", DocumentIndexProbe)
    config = Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="development",
        database_url=postgres_database_url,
        document_index_backend="elasticsearch",
        local_integration_key="d" * 32,
        session_secret="dashboard-catalog-test-secret-0123456789",
        storage_dir=tmp_path / "storage",
    )
    schema_engine = create_engine(postgres_database_url)
    metadata.create_all(schema_engine)
    schema_engine.dispose()

    app = create_app(config)
    with TestClient(app) as client:
        runtime = app.state.runtime
        user_id = str(uuid4())
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.add(
                "users",
                id=user_id,
                google_sub=f"default-catalog-{user_id}",
                email=f"{user_id}@example.test",
                display_name="기본 카탈로그 사용자",
                status="active",
                state_version=1,
            )
            initialize(u, user_id)
            session = issue_session(u, user_id)

        client.cookies.set(config.session_cookie_name, session)
        response = client.get("/api/v1/dashboard")

    assert response.status_code == 200
    templates = response.json()["data"]["templates"]
    assert len(templates) == 34
    keys = {template["template_key"] for template in templates}
    assert keys == set(PUBLIC_LAYOUT_SOURCE_HASHES) | {
        "weekly_report",
        "periodic_report",
        "meeting_minutes",
        "expense_approval",
    }
    assert len({template["id"] for template in templates}) == 34
    assert not keys.intersection({"D01-01", "D01-03", "D02-01", "D04-06", "D12-01"})


def test_v2_카탈로그_업그레이드는_템플릿과_승인본을_보존하고_v3를_선택한다(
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


def test_검증된_상위_공용버전은_하위버전을_대체하지않고_비활성상태를_보존한다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "storage")
    app = SimpleNamespace(
        config=SimpleNamespace(app_env="development"), engine=engine, storage=storage
    )
    try:
        ensure_default_catalog(app)
        source_path = next(
            source
            for definition, source, *_ in _read_public_catalog()[1]
            if definition["template_key"] == "D04-04"
        )
        source = source_path.read_bytes()
        source_digest = sha256(source).hexdigest()
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            current = u.one("report_templates", template_key="D04-04", version=3)
            assert current is not None
            higher_schema = deepcopy(current["schema"])
            layout = higher_schema[FLOW_PRINT_LAYOUT]
            definition_digest = digest(
                approved_template_definition_payload(higher_schema)
            )
            public_digest = digest(public_template_schema(higher_schema))
            higher_schema[FLOW_VERIFICATION_METADATA] = {
                "definition_sha256": definition_digest,
                "public_definition_sha256": public_digest,
                "source_sha256": source_digest,
                "print_layout_sha256": digest(layout),
                "registration_source": "cli",
                "cases": [
                    {
                        "id": f"approved-registration-case-{number}",
                        "source_sha256": {"primary": source_digest},
                        "preview_bytes": 1,
                        "preview_sha256": "0" * 64,
                    }
                    for number in range(2)
                ],
            }
            higher = u.add(
                "report_templates",
                template_key="D04-04",
                owner_id=None,
                owner_company_id=None,
                version=4,
                schema=higher_schema,
                enabled=False,
            )
            higher_source_key = _template_asset_key("D04-04", 4, "source.pdf")
            storage.put(higher_source_key, source)
            u.add(
                "report_template_assets",
                template_id=higher["id"],
                asset_role="source",
                filename="source.pdf",
                media_type="application/pdf",
                object_key=higher_source_key,
                sha256=source_digest,
                size_bytes=len(source),
            )

        ensure_default_catalog(app)

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            preserved = u.get("report_templates", higher["id"])
            assert preserved["version"] == 4
            assert preserved["schema"] == higher_schema
            assert preserved["enabled"] is False
            assert u.get("report_templates", current["id"])["version"] == 3
            assert not any(
                row["template_key"] == "D04-04"
                for row in enabled_templates(u, owner_id=str(uuid4()))
            )
            assert (
                template_if_enabled(
                    u,
                    current["id"],
                    str(uuid4()),
                    require_latest_public_version=True,
                )
                is None
            )
            assert (
                len(u.rows("report_templates", owner_id=None, owner_company_id=None))
                == 35
            )
    finally:
        engine.dispose()


def test_검증된_상위_네이티브버전은_정의와_원본을_확인한뒤_선택한다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "storage")
    app = SimpleNamespace(
        config=SimpleNamespace(app_env="development"), engine=engine, storage=storage
    )
    native = json.loads(
        (
            default_catalog._NATIVE_DIRECTORY / "definitions/weekly_report.json"
        ).read_text(encoding="utf-8")
    )
    markdown = (default_catalog._NATIVE_DIRECTORY / "01_weekly_report.md").read_bytes()
    docx = (default_catalog._NATIVE_DIRECTORY / "01_weekly_report.docx").read_bytes()
    try:
        with engine.begin() as connection:
            higher = register_template(
                UnitOfWork(connection),
                "weekly_report",
                4,
                native["schema"],
                markdown_data=markdown,
                docx_data=docx,
                storage=storage,
            )
        ensure_default_catalog(app)

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            weekly_versions = u.rows(
                "report_templates", template_key="weekly_report", owner_id=None
            )
            assert [(row["version"], row["id"]) for row in weekly_versions] == [
                (4, higher["id"])
            ]
            assert (
                next(
                    item
                    for item in enabled_templates(u, owner_id=str(uuid4()))
                    if item["template_key"] == "weekly_report"
                )["version"]
                == 4
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("damage", ["missing", "corrupt"], ids=["원본누락", "원본손상"])
def test_기본버전이_있어도_상위_네이티브_원본을_검증한다(
    postgres_database_url, tmp_path, damage
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "storage")
    app = SimpleNamespace(
        config=SimpleNamespace(app_env="development"), engine=engine, storage=storage
    )
    native = json.loads(
        (
            default_catalog._NATIVE_DIRECTORY / "definitions/weekly_report.json"
        ).read_text(encoding="utf-8")
    )
    markdown = (default_catalog._NATIVE_DIRECTORY / "01_weekly_report.md").read_bytes()
    docx = (default_catalog._NATIVE_DIRECTORY / "01_weekly_report.docx").read_bytes()
    try:
        ensure_default_catalog(app)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            base = u.one(
                "report_templates",
                template_key="weekly_report",
                version=native["version"],
                owner_id=None,
            )
            u.change("report_templates", {"id": base["id"]}, enabled=False)
            higher = register_template(
                u,
                "weekly_report",
                native["version"] + 1,
                native["schema"],
                markdown_data=markdown,
                docx_data=docx,
                storage=storage,
            )
            higher_assets = {
                row["asset_role"]: row
                for row in u.rows("report_template_assets", template_id=higher["id"])
            }

        markdown_asset = higher_assets["markdown"]
        if damage == "missing":
            storage.delete(markdown_asset["object_key"])
        else:
            storage.put(markdown_asset["object_key"], b"corrupt markdown source")

        with pytest.raises(AppError) as invalid:
            ensure_default_catalog(app)
        assert invalid.value.info["code"] == "INVALID_STATE"

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            preserved_base = u.get("report_templates", base["id"])
            preserved_higher = u.get("report_templates", higher["id"])
            assert preserved_base["version"] == native["version"]
            assert preserved_base["enabled"] is False
            assert preserved_higher["version"] == native["version"] + 1
            assert preserved_higher["enabled"] is True
    finally:
        engine.dispose()


def test_마이그레이션후_격리_회원_API_시작이_기본_34종을_등록한다(
    postgres_database_url, tmp_path, monkeypatch
):
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    config = Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="test",
        database_url=postgres_database_url,
        document_index_backend="memory",
        session_secret="isolated-catalog-test-secret",
        storage_dir=tmp_path / "storage",
        use_test_adapters=True,
        install_default_catalog_in_test=True,
        test_login_key="local-test-only",
        test_run_id=f"haejwo-e2e-{uuid4().hex[:16]}",
        cookie_secure=False,
    )

    with TestClient(create_app(config)) as client:
        assert client.get("/api/v1/health").status_code == 200
        with client.app.state.runtime.engine.begin() as connection:
            rows = UnitOfWork(connection).rows(
                "report_templates", owner_id=None, owner_company_id=None
            )

    assert len(rows) == 34
    assert {row["catalog_visibility"] for row in rows} == {"official", "template_only"}


def test_두_API_시작과_CLI_등록이_경합해도_버전이_중복되지_않는다(
    postgres_database_url, tmp_path, monkeypatch
):
    class DocumentIndexProbe:
        def __init__(self, url, *, ca_certs=""):
            self.url = url
            self.ca_certs = ca_certs

    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "storage")
    monkeypatch.setattr("app.platform.document_index.DocumentIndex", DocumentIndexProbe)
    config = Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="development",
        database_url=postgres_database_url,
        document_index_backend="elasticsearch",
        local_integration_key="r" * 32,
        session_secret="catalog-race-test-secret-0123456789",
        storage_dir=tmp_path / "storage",
    )
    native = json.loads(
        (
            default_catalog._NATIVE_DIRECTORY / "definitions/weekly_report.json"
        ).read_text(encoding="utf-8")
    )
    markdown = (default_catalog._NATIVE_DIRECTORY / "01_weekly_report.md").read_bytes()
    docx = (default_catalog._NATIVE_DIRECTORY / "01_weekly_report.docx").read_bytes()

    def register_from_cli():
        with engine.begin() as connection:
            return register_template(
                UnitOfWork(connection),
                "weekly_report",
                native["version"],
                native["schema"],
                markdown_data=markdown,
                docx_data=docx,
                storage=storage,
            )

    def start_member_api():
        with TestClient(create_app(config)) as client:
            assert client.get("/api/v1/health").status_code == 200

    try:
        with ThreadPoolExecutor(max_workers=3) as workers:
            futures = [
                workers.submit(start_member_api),
                workers.submit(start_member_api),
                workers.submit(register_from_cli),
            ]
            for future in futures:
                future.result(timeout=180)
        with engine.begin() as connection:
            rows = UnitOfWork(connection).rows(
                "report_templates", owner_id=None, owner_company_id=None
            )
        assert len(rows) == 34
        assert len({(row["template_key"], row["version"]) for row in rows}) == 34
    finally:
        engine.dispose()


def test_일부_등록_실패후_재시작하면_완료된_등록을_보존하고_복구한다(
    postgres_database_url, tmp_path, monkeypatch
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    app = SimpleNamespace(
        config=SimpleNamespace(app_env="development"),
        engine=engine,
        storage=LocalStorage(tmp_path / "storage"),
    )
    original_register = default_catalog.register_catalog_default
    calls = 0

    def fail_after_some_templates(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 6:
            raise RuntimeError("주입된 격리 실패")
        return original_register(*args, **kwargs)

    try:
        monkeypatch.setattr(
            default_catalog, "register_catalog_default", fail_after_some_templates
        )
        with pytest.raises(RuntimeError, match="주입된 격리 실패"):
            ensure_default_catalog(app)
        with engine.begin() as connection:
            partial = UnitOfWork(connection).rows(
                "report_templates", owner_id=None, owner_company_id=None
            )
        assert len(partial) == 9

        monkeypatch.setattr(
            default_catalog, "register_catalog_default", original_register
        )
        ensure_default_catalog(app)
        with engine.begin() as connection:
            recovered = UnitOfWork(connection).rows(
                "report_templates", owner_id=None, owner_company_id=None
            )
        assert len(recovered) == 34
        assert len({(row["template_key"], row["version"]) for row in recovered}) == 34
    finally:
        engine.dispose()
