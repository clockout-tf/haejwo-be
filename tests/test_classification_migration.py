"""기밀 정책 0044 마이그레이션과 ERD 메타데이터 parity."""

from datetime import datetime, timedelta, timezone
from importlib import import_module
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory

from app.platform.database.schema import metadata

_POLICY_TABLES = {
    "classification_policies",
    "classification_source_defaults",
    "classification_requests",
    "classification_audit_events",
}
_PC_SOURCE_TABLES = {
    "company_pc_input_source_designations",
    "company_pc_input_source_defaults",
}
_MIGRATED_TABLES = _POLICY_TABLES | _PC_SOURCE_TABLES
_PREEXISTING_EXCLUDED_TABLES = _MIGRATED_TABLES | {"report_warning_acknowledgements"}
_HEAD_REVISION = "0048_company_pc_sources"
_MAIN_MERGE_REVISION = "0043_merge_0042_heads"
_RESUME_MINIMUM_CHECK = import_module(
    "migrations.versions.0042_resume_minimum_check"
).RESUME_MINIMUM_CHECK


def _add_resume_minimum_check(connection):
    connection.execute(
        sa.text(
            "ALTER TABLE workflow_runs ADD CONSTRAINT "
            f"ck7_workflow_runs_minimum CHECK ({_RESUME_MINIMUM_CHECK})"
        )
    )


def _seed_support_ticket(connection):
    user_id = str(uuid4())
    ticket_id = str(uuid4())
    now = datetime.now(timezone.utc)
    connection.execute(
        sa.text(
            """INSERT INTO users
            (id, google_sub, email, display_name, status, state_version, created_at)
            VALUES (:id, :google_sub, :email, '가상 문의 소유자', 'active', 0, :created_at)"""
        ),
        {
            "id": user_id,
            "google_sub": f"migration-user-{user_id}",
            "email": f"migration-{user_id}@example.test",
            "created_at": now,
        },
    )
    connection.execute(
        sa.text(
            """INSERT INTO support_tickets
            (id, owner_id, type, status, updated_at, created_at, expires_at, access_state)
            VALUES (:id, :owner_id, 'migration-check', 'open', :updated_at,
                    :created_at, :expires_at, 'active')"""
        ),
        {
            "id": ticket_id,
            "owner_id": user_id,
            "updated_at": now,
            "created_at": now,
            "expires_at": now + timedelta(days=90),
        },
    )
    return ticket_id


def test_main의_문의와_재개_이력을_포함해_분류가_유일한_head가된다():
    script = ScriptDirectory.from_config(AlembicConfig("alembic.ini"))

    assert script.get_heads() == [_HEAD_REVISION]
    assert script.get_revision("0043_classification_policy").down_revision == (
        _MAIN_MERGE_REVISION
    )


def test_empty_database_upgrades_to_head_without_duplicate_policy_tables(
    postgres_database_url, monkeypatch
):
    engine = sa.create_engine(postgres_database_url)
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    inspector = sa.inspect(engine)
    assert _MIGRATED_TABLES.issubset(set(inspector.get_table_names()))
    audit_checks = {
        item["name"]
        for item in inspector.get_check_constraints("classification_audit_events")
    }
    assert {
        "ck_classification_audit_events_0",
        "ck_classification_audit_events_1",
    } <= audit_checks
    expiry_indexes = [
        index
        for index in inspector.get_indexes("classification_audit_events")
        if index["column_names"] == ["expires_at"]
    ]
    assert [index["name"] for index in expiry_indexes] == [
        "ix7_classification_audit_events_0"
    ]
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
        if table.name not in _PREEXISTING_EXCLUDED_TABLES:
            table.to_metadata(old_metadata)
    old_metadata.create_all(engine)
    with engine.begin() as connection:
        ticket_id = _seed_support_ticket(connection)
        _add_resume_minimum_check(connection)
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
        ticket = connection.execute(
            sa.text(
                "SELECT owner_id, type, status, updated_at "
                "FROM support_tickets WHERE id = :id"
            ),
            {"id": ticket_id},
        ).one()
        assert ticket.type == "migration-check"
        assert ticket.status == "open"
        assert ticket.updated_at is not None
        support_checks = {
            item["name"]
            for item in sa.inspect(connection).get_check_constraints("support_tickets")
        }
        assert {
            "ck7_support_tickets_minimum",
            "ck7_support_tickets_required",
        } <= support_checks
        resume_check = next(
            item["sqltext"]
            for item in sa.inspect(connection).get_check_constraints("workflow_runs")
            if item["name"] == "ck7_workflow_runs_minimum"
        )
        assert "resume_status" in resume_check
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


def test_main_merge_database_upgrades_without_losing_main_constraints(
    postgres_database_url, monkeypatch
):
    engine = sa.create_engine(postgres_database_url)
    old_metadata = sa.MetaData()
    for table in metadata.sorted_tables:
        if table.name not in _PREEXISTING_EXCLUDED_TABLES:
            table.to_metadata(old_metadata)
    old_metadata.create_all(engine)
    with engine.begin() as connection:
        ticket_id = _seed_support_ticket(connection)
        _add_resume_minimum_check(connection)
        connection.execute(
            sa.text(
                """ALTER TABLE support_tickets
                ADD CONSTRAINT ck7_support_tickets_minimum CHECK (
                    access_state <> 'purged' OR
                    owner_id IS NULL AND type IS NULL AND status IS NULL
                    AND updated_at IS NULL),
                ADD CONSTRAINT ck7_support_tickets_required CHECK (
                    access_state <> 'active' OR owner_id IS NOT NULL
                    AND type IS NOT NULL AND status IS NOT NULL
                    AND updated_at IS NOT NULL)"""
            )
        )
        connection.execute(
            sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        )
        connection.execute(
            sa.text("INSERT INTO alembic_version VALUES (:revision)"),
            {"revision": _MAIN_MERGE_REVISION},
        )

    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    inspector = sa.inspect(engine)
    support_checks = {
        item["name"] for item in inspector.get_check_constraints("support_tickets")
    }
    assert {
        "ck7_support_tickets_minimum",
        "ck7_support_tickets_required",
    } <= support_checks
    with engine.connect() as connection:
        ticket = connection.execute(
            sa.text(
                "SELECT owner_id, type, status, updated_at "
                "FROM support_tickets WHERE id = :id"
            ),
            {"id": ticket_id},
        ).one()
        assert ticket.type == "migration-check"
        assert ticket.status == "open"
        assert ticket.updated_at is not None
        resume_check = next(
            item["sqltext"]
            for item in inspector.get_check_constraints("workflow_runs")
            if item["name"] == "ck7_workflow_runs_minimum"
        )
        assert "resume_status" in resume_check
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
        if table.name not in _PREEXISTING_EXCLUDED_TABLES:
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
    try:
        with engine.begin() as connection:
            connection.execute(sa.text(f'CREATE SCHEMA "{expected_schema}"'))
            connection.execute(sa.text(f'SET LOCAL search_path TO "{expected_schema}"'))
            metadata.create_all(connection)
        inspector = sa.inspect(engine)
        expected_inspector = sa.inspect(engine)

        for name in sorted(_POLICY_TABLES | _PC_SOURCE_TABLES):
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

            assert unique_constraints(actual_schema) == unique_constraints(
                expected_schema
            )

            def check_constraints(schema):
                return {
                    (item["name"], item["sqltext"])
                    for item in inspector.get_check_constraints(name, schema=schema)
                }

            assert check_constraints(actual_schema) == check_constraints(
                expected_schema
            )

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
                    (
                        item["name"],
                        tuple(item["column_names"] or ()),
                        item["unique"],
                    )
                    for item in inspector.get_indexes(name, schema=schema)
                }

            assert indexes(actual_schema) == indexes(expected_schema)
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text(f'DROP SCHEMA IF EXISTS "{expected_schema}" CASCADE')
            )
        engine.dispose()
