"""Forward migration keeps support-ticket schema and retention constraints in parity."""

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.platform.database.store import UnitOfWork

CHECK_NAMES = {
    "ck7_support_tickets_minimum",
    "ck7_support_tickets_required",
}


def _fresh_metadata():
    schema_path = Path(__file__).parents[1] / "app/platform/database/schema.py"
    spec = importlib.util.spec_from_file_location(
        "support_ticket_expected", schema_path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.metadata


def test_기존_DB에_누락된_제약을_추가하고_자료와_신규_DB_구조를_보존한다(
    postgres_database_url, monkeypatch, request
):
    engine = sa.create_engine(postgres_database_url)
    request.addfinalizer(engine.dispose)
    metadata = _fresh_metadata()
    metadata.create_all(
        engine,
        tables=[
            table
            for table in metadata.sorted_tables
            if table.name != "report_warning_acknowledgements"
        ],
    )
    owner_id = str(uuid4())
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        uow.add(
            "users",
            id=owner_id,
            google_sub=f"support-parity-{owner_id}",
            email=f"{owner_id}@example.test",
            display_name="지원 티켓 테스트 사용자",
            status="active",
            state_version=1,
        )
        active = uow.add(
            "support_tickets",
            owner_id=owner_id,
            type="general",
            status="open",
            updated_at=uow.timestamp,
        )
        purged = uow.add(
            "support_tickets",
            access_state="purged",
            owner_id=None,
            type=None,
            status=None,
            updated_at=None,
        )
        connection.execute(
            sa.text(
                "ALTER TABLE support_tickets DROP CONSTRAINT ck7_support_tickets_minimum"
            )
        )
        connection.execute(
            sa.text(
                "ALTER TABLE support_tickets DROP CONSTRAINT ck7_support_tickets_required"
            )
        )
        connection.execute(
            sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        )
        connection.execute(
            sa.text("INSERT INTO alembic_version VALUES ('0044_owner_confirmation')")
        )
        before = uow.rows("support_tickets", live=False)

    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")

    actual_schema = (
        sa.engine.make_url(postgres_database_url).query["options"].split("=")[-1]
    )
    expected_schema = actual_schema.replace("haejwo_test_", "haejwo_expected_", 1)

    def cleanup_expected_schema():
        with engine.begin() as connection:
            connection.execute(
                sa.text(f'DROP SCHEMA IF EXISTS "{expected_schema}" CASCADE')
            )
            assert (
                connection.execute(
                    sa.text("SELECT to_regnamespace(:schema)"),
                    {"schema": expected_schema},
                ).scalar_one()
                is None
            )

    request.addfinalizer(cleanup_expected_schema)
    with engine.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{expected_schema}"'))
        connection.execute(sa.text(f'SET LOCAL search_path TO "{expected_schema}"'))
        metadata.create_all(connection)

    inspector = sa.inspect(engine)
    actual_checks = {
        (check["name"], check["sqltext"])
        for check in inspector.get_check_constraints(
            "support_tickets", schema=actual_schema
        )
    }
    expected_checks = {
        (check["name"], check["sqltext"])
        for check in inspector.get_check_constraints(
            "support_tickets", schema=expected_schema
        )
    }
    assert {name for name, _ in actual_checks} >= CHECK_NAMES
    assert actual_checks == expected_checks

    actual_columns = {
        (
            column["name"],
            column["nullable"],
            column["type"].compile(dialect=engine.dialect),
        )
        for column in inspector.get_columns("support_tickets", schema=actual_schema)
    }
    expected_columns = {
        (
            column["name"],
            column["nullable"],
            column["type"].compile(dialect=engine.dialect),
        )
        for column in inspector.get_columns("support_tickets", schema=expected_schema)
    }
    assert actual_columns == expected_columns
    actual_indexes = {
        (index["name"], tuple(index["column_names"] or ()), index["unique"])
        for index in inspector.get_indexes("support_tickets", schema=actual_schema)
    }
    expected_indexes = {
        (index["name"], tuple(index["column_names"] or ()), index["unique"])
        for index in inspector.get_indexes("support_tickets", schema=expected_schema)
    }
    assert actual_indexes == expected_indexes

    with engine.begin() as connection:
        after = UnitOfWork(connection).rows("support_tickets", live=False)
    assert {row["id"]: row for row in before} == {row["id"]: row for row in after}
    assert {active["id"], purged["id"]} == {row["id"] for row in after}

    with pytest.raises(sa.exc.IntegrityError, match="ck7_support_tickets_required"):
        with engine.begin() as connection:
            UnitOfWork(connection).add(
                "support_tickets",
                owner_id=None,
                type="general",
                status="open",
                updated_at=UnitOfWork(connection).timestamp,
            )
    with pytest.raises(sa.exc.IntegrityError, match="ck7_support_tickets_minimum"):
        with engine.begin() as connection:
            UnitOfWork(connection).add(
                "support_tickets",
                access_state="purged",
                owner_id=owner_id,
                type=None,
                status=None,
                updated_at=None,
            )


def _migration_config(database_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    return AlembicConfig("alembic.ini")


def _check_identities(connection):
    return dict(
        connection.execute(
            sa.text(
                "SELECT conname, oid FROM pg_constraint "
                "WHERE conrelid = 'support_tickets'::regclass "
                "AND conname IN ('ck7_support_tickets_minimum', "
                "'ck7_support_tickets_required')"
            )
        ).all()
    )


def test_신규_DB를_head까지_이행하고_동일한_기존_제약은_재생성하지_않는다(
    postgres_database_url, monkeypatch
):
    engine = sa.create_engine(postgres_database_url)
    config = _migration_config(postgres_database_url, monkeypatch)
    try:
        command.upgrade(config, "0044_owner_confirmation")
        with engine.begin() as connection:
            before = _check_identities(connection)
        assert set(before) == CHECK_NAMES
        command.upgrade(config, "head")
        with engine.begin() as connection:
            assert _check_identities(connection) == before
            assert (
                connection.execute(
                    sa.text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0047_concurrent_workflows"
            )
        command.upgrade(config, "head")
        with engine.begin() as connection:
            assert _check_identities(connection) == before
    finally:
        engine.dispose()


@pytest.mark.parametrize("existing_check", ["different", "unvalidated"])
def test_기존_제약이_다르거나_미검증이면_변경없이_중단한다(
    postgres_database_url, monkeypatch, existing_check
):
    engine = sa.create_engine(postgres_database_url)
    config = _migration_config(postgres_database_url, monkeypatch)
    try:
        command.upgrade(config, "0044_owner_confirmation")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "ALTER TABLE support_tickets DROP CONSTRAINT "
                    "ck7_support_tickets_minimum"
                )
            )
            expression = (
                "CHECK (true)"
                if existing_check == "different"
                else "CHECK (access_state <> 'purged' OR "
                "owner_id IS NULL AND type IS NULL AND status IS NULL "
                "AND updated_at IS NULL) NOT VALID"
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE support_tickets ADD CONSTRAINT "
                    f"ck7_support_tickets_minimum {expression}"
                )
            )
            UnitOfWork(connection).add(
                "support_tickets",
                access_state="purged",
                owner_id=None,
                type=None,
                status=None,
                updated_at=None,
            )
            rows_before = connection.execute(
                sa.text("SELECT * FROM support_tickets")
            ).all()
            checks_before = _check_identities(connection)

        with pytest.raises(RuntimeError, match="기존 제약.*일치하지"):
            command.upgrade(config, "head")

        with engine.begin() as connection:
            assert connection.execute(
                sa.text("SELECT * FROM support_tickets")
            ).all() == (rows_before)
            assert _check_identities(connection) == checks_before
            assert (
                connection.execute(
                    sa.text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0044_owner_confirmation"
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("invalid_state", ["active", "purged"])
def test_부적합한_기존_자료가_있으면_자료와_이행_버전을_변경하지_않는다(
    postgres_database_url, monkeypatch, invalid_state
):
    engine = sa.create_engine(postgres_database_url)
    config = _migration_config(postgres_database_url, monkeypatch)
    try:
        command.upgrade(config, "0044_owner_confirmation")
        with engine.begin() as connection:
            for name in CHECK_NAMES:
                connection.execute(
                    sa.text(f'ALTER TABLE support_tickets DROP CONSTRAINT "{name}"')
                )
            ticket = UnitOfWork(connection).add(
                "support_tickets",
                access_state=invalid_state,
                owner_id=None,
                type=None if invalid_state == "active" else "general",
                status=None,
                updated_at=None,
            )
            before = connection.execute(sa.text("SELECT * FROM support_tickets")).all()
        with pytest.raises(RuntimeError, match="기존 행 1개"):
            command.upgrade(config, "head")
        with engine.begin() as connection:
            assert (
                connection.execute(sa.text("SELECT * FROM support_tickets")).all()
                == before
            )
            assert (
                connection.execute(
                    sa.text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0044_owner_confirmation"
            )
            assert _check_identities(connection) == {}
            assert UnitOfWork(connection).one(
                "support_tickets", id=ticket["id"], live=False
            )
    finally:
        engine.dispose()
