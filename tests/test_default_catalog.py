from collections import Counter
from hashlib import sha256
from types import SimpleNamespace

from app.modules.report.public_print_layout import PUBLIC_LAYOUT_SOURCE_HASHES
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage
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
            disabled = next(row for row in rows if row["template_key"] == "D04-01")
            u.change("report_templates", {"id": disabled["id"]}, enabled=False)

        ensure_default_catalog(app)

        with engine.begin() as connection:
            rows = UnitOfWork(connection).rows(
                "report_templates", owner_id=None, owner_company_id=None
            )
            assert len(rows) == 34
            assert not next(row for row in rows if row["template_key"] == "D04-01")[
                "enabled"
            ]
    finally:
        engine.dispose()
