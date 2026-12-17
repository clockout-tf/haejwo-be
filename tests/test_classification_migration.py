"""기밀 정책과 현재 마이그레이션 head의 ERD 메타데이터 parity."""

import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.platform.database.schema import metadata

_POLICY_TABLES = {
    "classification_policies",
    "classification_source_defaults",
    "classification_requests",
    "classification_audit_events",
}
_HEAD_REVISION = "0045_support_ticket_parity"


def test_empty_database_upgrades_to_head_without_duplicate_policy_tables(
    postgres_database_url, monkeypatch
):
    engine = sa.create_engine(postgres_database_url)
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    inspector = sa.inspect(engine)
    assert _POLICY_TABLES.issubset(set(inspector.get_table_names()))
    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == _HEAD_REVISION
        )
        assert connection.execute(
            sa.text("""SELECT EXISTS (
            SELECT 1 FROM pg_trigger AS trigger
            JOIN pg_class AS relation ON relation.oid = trigger.tgrelid
            JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
            WHERE trigger.tgname = 'trg_classification_audit_events_append_only'
              AND NOT trigger.tgisinternal
              AND namespace.nspname = current_schema()
        )""")
        ).scalar_one()
    engine.dispose()


def test_0042_database_upgrades_to_classification_policy_head(
    postgres_database_url, monkeypatch
):
    engine = sa.create_engine(postgres_database_url)
    old_metadata = sa.MetaData()
    for table in metadata.sorted_tables:
        if table.name not in _POLICY_TABLES:
            table.to_metadata(old_metadata)
    old_metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        )
        connection.execute(
            sa.text("INSERT INTO alembic_version (version_num) VALUES (:revision)"),
            {"revision": "0042_resume_minimum_check"},
        )

    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    inspector = sa.inspect(engine)
    assert {
        name
        for name in inspector.get_table_names()
        if name.startswith("classification_")
    } == _POLICY_TABLES
    with engine.connect() as connection:
        check = next(
            item["sqltext"]
            for item in sa.inspect(connection).get_check_constraints(
                "classification_requests"
            )
            if item["name"] == "ck_classification_requests_1"
        )
        assert "owner_confirmed" in check
        assert (
            connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == _HEAD_REVISION
        )
    engine.dispose()


def test_policy_migration_matches_metadata_constraints_and_indexes(
    postgres_database_url, monkeypatch
):
    engine = sa.create_engine(postgres_database_url)
    old_metadata = sa.MetaData()
    for table in metadata.sorted_tables:
        if table.name not in _POLICY_TABLES:
            table.to_metadata(old_metadata)
    old_metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        )
        connection.execute(
            sa.text("INSERT INTO alembic_version VALUES ('0042_resume_minimum_check')")
        )
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    actual_schema = (
        sa.engine.make_url(postgres_database_url).query["options"].split("=")[-1]
    )
    expected_schema = actual_schema.replace("haejwo_test_", "haejwo_expected_", 1)
    with engine.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{expected_schema}"'))
        connection.execute(sa.text(f'SET LOCAL search_path TO "{expected_schema}"'))
        metadata.create_all(connection)
    inspector = sa.inspect(engine)
    expected_inspector = sa.inspect(engine)

    for name in sorted(_POLICY_TABLES):
        actual_columns = {
            item["name"]: item
            for item in inspector.get_columns(name, schema=actual_schema)
        }
        expected_columns = {
            item["name"]: item
            for item in expected_inspector.get_columns(name, schema=expected_schema)
        }
        assert set(actual_columns) == set(expected_columns)
        for column in actual_columns:
            assert (
                actual_columns[column]["nullable"]
                == expected_columns[column]["nullable"]
            )
            assert actual_columns[column]["type"].compile(
                dialect=engine.dialect
            ) == expected_columns[column]["type"].compile(dialect=engine.dialect)

        def unique_constraints(schema):
            return {
                tuple(item["column_names"])
                for item in inspector.get_unique_constraints(name, schema=schema)
            }

        assert unique_constraints(actual_schema) == unique_constraints(expected_schema)

        def check_constraints(schema):
            return {
                (item["name"], item["sqltext"])
                for item in inspector.get_check_constraints(name, schema=schema)
            }

        assert check_constraints(actual_schema) == check_constraints(expected_schema)

        def foreign_keys(schema):
            return {
                (
                    item["name"],
                    tuple(item["constrained_columns"]),
                    item["referred_table"],
                    tuple(item["referred_columns"]),
                    item.get("options", {}).get("ondelete", "NO ACTION"),
                )
                for item in inspector.get_foreign_keys(name, schema=schema)
            }

        assert foreign_keys(actual_schema) == foreign_keys(expected_schema)

        def indexes(schema):
            return {
                (item["name"], tuple(item["column_names"] or ()), item["unique"])
                for item in inspector.get_indexes(name, schema=schema)
            }

        assert indexes(actual_schema) == indexes(expected_schema)
    engine.dispose()
