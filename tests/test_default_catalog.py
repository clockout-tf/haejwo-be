import json
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Config
from app.core.contracts import digest
from app.core.exceptions import AppError
from app.core.template_payload import (
    FLOW_VERIFICATION_METADATA,
    USER_AUTHORED_SECTIONS,
    approved_template_definition_payload,
    public_template_schema,
)
from app.main import create_app
from app.modules.auth.service import issue_session
from app.modules.report.public_print_layout import PUBLIC_LAYOUT_SOURCE_HASHES
from app.modules.settings.service import initialize
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage
from app.use_cases import default_catalog
from app.use_cases.default_catalog import _read_public_catalog, ensure_default_catalog


def test_default_public_catalog_contains_only_the_30_approved_forms():
    manifest_sha256, templates = _read_public_catalog()

    assert len(manifest_sha256) == 64
    assert len(templates) == 30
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
            legacy = next(row for row in rows if row["template_key"] == "D04-04")
            legacy_schema = deepcopy(legacy["schema"])
            legacy_verification = legacy_schema[FLOW_VERIFICATION_METADATA]
            legacy_verification["definition_sha256"] = digest(
                public_template_schema(legacy_schema)
            )
            legacy_verification.pop("public_definition_sha256")
            u.change("report_templates", {"id": legacy["id"]}, schema=legacy_schema)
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
            template = u.one("report_templates", template_key=template_key)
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
                }[corruption]
                altered_schema = deepcopy(template["schema"])
                altered_verification = deepcopy(
                    altered_schema[FLOW_VERIFICATION_METADATA]
                )
                altered_verification[verification_key] = "0" * 64
                altered_schema[FLOW_VERIFICATION_METADATA] = altered_verification
                u.change(
                    "report_templates", {"id": template["id"]}, schema=altered_schema
                )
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
