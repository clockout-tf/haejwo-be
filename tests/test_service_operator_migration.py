"""서비스 운영 권한과 개인 AI 사용량의 PostgreSQL 계약."""

import importlib.util
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.modules.lifecycle.purge import withdraw
from app.modules.lifecycle.team_purge import process_due
from app.modules.workflow.jobs import claim_job
from app.modules.workflow.retention import RETENTION
from app.modules.workflow.service import register_job
from app.platform.database import store
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from scripts.seed import seed


def _assert_postgres_constraints_and_indexes(engine) -> None:
    """같은 PostgreSQL에서 생성한 기대 스키마와 실제 정의를 비교한다."""
    schema_path = Path(__file__).parents[1] / "app/platform/database/schema.py"
    schema_spec = importlib.util.spec_from_file_location(
        "fresh_expected_schema", schema_path
    )
    expected = importlib.util.module_from_spec(schema_spec)
    schema_spec.loader.exec_module(expected)
    expected_schema = "haejwo_expected_" + uuid4().hex
    with engine.begin() as connection:
        actual_schema = connection.execute(
            sa.text("SELECT current_schema()")
        ).scalar_one()
        connection.execute(sa.text(f'CREATE SCHEMA "{expected_schema}"'))
        try:
            connection.execute(sa.text(f'SET LOCAL search_path TO "{expected_schema}"'))
            expected.metadata.create_all(connection)
            inspector = sa.inspect(connection)
            for name in expected.metadata.tables:
                assert inspector.has_table(name, schema=expected_schema), name

                def checks(schema):
                    return {
                        item["name"]: item["sqltext"]
                        for item in inspector.get_check_constraints(name, schema=schema)
                    }

                assert checks(actual_schema) == checks(expected_schema), name

                def indexes(schema):
                    return {
                        item["name"]: (
                            item["column_names"],
                            item["unique"],
                            item.get("expressions"),
                            item.get("dialect_options"),
                        )
                        for item in inspector.get_indexes(name, schema=schema)
                    }

                assert indexes(actual_schema) == indexes(expected_schema), name
        finally:
            connection.execute(sa.text(f'DROP SCHEMA "{expected_schema}" CASCADE'))


def test_서비스_운영_권한과_개인_사용량_귀속의_DB_계약():
    grant = metadata.tables.get("service_operator_grants")
    assert grant is not None
    assert set(grant.columns.keys()) == {"user_id", "granted_at", "revoked_at"}
    assert list(grant.primary_key.columns.keys()) == ["user_id"]
    assert next(iter(grant.c.user_id.foreign_keys)).ondelete == "CASCADE"
    assert any(
        isinstance(item, sa.CheckConstraint)
        and "revoked_at >= granted_at" in str(item.sqltext)
        for item in grant.constraints
    )
    usage = metadata.tables["job_attempts"].c.get("usage_user_id")
    assert usage is not None
    assert usage.nullable
    assert next(iter(usage.foreign_keys)).ondelete == "RESTRICT"


def test_기존_시도의_확인된_소유자만_귀속하고_권한_제약을_적용한다(
    postgres_database_url, monkeypatch
):
    engine = create_engine(postgres_database_url)
    # 기존 0001은 실행 시점의 metadata를 사용한다. dev 6881669의 스키마를
    # 고정해 실제 0012까지의 마이그레이션을 실행한다.
    snapshot_path = Path(__file__).parent / "fixtures/migration_0012/schema.py"
    spec = importlib.util.spec_from_file_location(
        "historical_schema_0012", snapshot_path
    )
    historical_schema = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(historical_schema)
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    with monkeypatch.context() as historical:
        historical.setitem(
            sys.modules, "app.platform.database.schema", historical_schema
        )
        historical.setattr(store, "metadata", historical_schema.metadata)
        command.upgrade(AlembicConfig("alembic.ini"), "0012_document_tracking_success")
        inspector = sa.inspect(engine)
        assert not inspector.has_table("service_operator_grants")
        assert "usage_user_id" not in {
            column["name"] for column in inspector.get_columns("job_attempts")
        }
        ids = seed(engine)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            job = register_job(u, "generate_report", ids["author"], ids["author"])
            attempt = u.add(
                "job_attempts",
                job_id=job["id"],
                recovery_round=0,
                attempt_no=1,
                lease_epoch=1,
                started_at=u.timestamp,
                usage_state="not_started",
            )
            no_reservation = u.add(
                "job_attempts",
                job_id=job["id"],
                recovery_round=0,
                attempt_no=2,
                lease_epoch=2,
                started_at=u.timestamp,
            )
            old_job = register_job(u, "check_report", ids["author"], ids["author"])
            unknown = u.add(
                "job_attempts",
                job_id=old_job["id"],
                recovery_round=0,
                attempt_no=1,
                lease_epoch=1,
                started_at=u.timestamp,
                usage_state="not_started",
            )
            u.change(
                "jobs",
                {"id": old_job["id"]},
                expires_at=u.timestamp - timedelta(seconds=1),
            )
            RETENTION.minimize(u, "jobs", {"id": old_job["id"]}, independent=True)
            ordinary_job = register_job(
                u, "track_document", ids["author"], ids["author"]
            )
            ordinary = u.add(
                "job_attempts",
                job_id=ordinary_job["id"],
                recovery_round=0,
                attempt_no=1,
                lease_epoch=1,
                started_at=u.timestamp,
            )
            original_user = u.get("users", ids["author"])
            original_job = u.get("jobs", job["id"])
            original_attempt = u.get("job_attempts", attempt["id"])

    command.upgrade(AlembicConfig("alembic.ini"), "0013_service_operator_grants")
    assert "ix_job_attempts_usage_user_id" in {
        index["name"] for index in sa.inspect(engine).get_indexes("job_attempts")
    }
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        historical_user = dict(
            connection.execute(
                sa.text(
                    "SELECT id, google_sub, email, display_name, status, state_version, created_at "
                    "FROM users WHERE id = :id"
                ),
                {"id": ids["author"]},
            )
            .mappings()
            .one()
        )
        historical_user["id"] = str(historical_user["id"])
        assert historical_user == original_user
        with monkeypatch.context() as historical:
            # Read the old column set at the intermediate revision. The new
            # attribution is verified independently below using the 0013 column.
            historical.setattr(store, "metadata", historical_schema.metadata)
            assert u.get("jobs", job["id"]) == original_job
            preserved_attempt = u.get("job_attempts", attempt["id"])
        assert {
            key: preserved_attempt[key] for key in original_attempt
        } == original_attempt
        for owned in (attempt, no_reservation):
            owner = connection.execute(
                sa.text("SELECT usage_user_id FROM job_attempts WHERE id = :id"),
                {"id": owned["id"]},
            ).scalar_one()
            assert str(owner) == ids["author"]
        for no_owner in (unknown, ordinary):
            result = connection.execute(
                sa.text("SELECT usage_user_id FROM job_attempts WHERE id = :id"),
                {"id": no_owner["id"]},
            ).scalar_one()
            assert result is None
        connection.execute(
            metadata.tables["service_operator_grants"]
            .insert()
            .values(user_id=ids["author"], granted_at=u.timestamp, revoked_at=None)
        )
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
        connection.execute(
            metadata.tables["service_operator_grants"]
            .update()
            .values(revoked_at=u.timestamp - timedelta(seconds=1))
        )
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    _assert_postgres_constraints_and_indexes(engine)
    engine.dispose()


def test_AI_작업_시도는_생성할_때_개인_소유자를_고정한다(postgres_database_url):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        job = register_job(u, "generate_report", ids["author"], ids["author"])
        claimed = claim_job(u, job["id"], "test-worker")
        assert claimed is not None
        attempt = u.get("job_attempts", claimed["attempt_id"])
        assert attempt["usage_user_id"] == ids["author"]
        u.change(
            "jobs", {"id": job["id"]}, expires_at=u.timestamp - timedelta(seconds=1)
        )
        RETENTION.minimize(u, "jobs", {"id": job["id"]}, independent=True)
        assert u.get("job_attempts", attempt["id"])["usage_user_id"] == ids["author"]
    engine.dispose()


def test_빈_DB_마이그레이션_결과가_현재_스키마와_일치한다(
    postgres_database_url, monkeypatch
):
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    # 기존 마이그레이션의 DDL 컴파일이 프로세스 전역 metadata를 바꾸므로
    # 빈 DB 이력은 별도 프로세스에서 실행해 다른 테스트에 영향을 주지 않는다.
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    engine = create_engine(postgres_database_url)
    _assert_postgres_constraints_and_indexes(engine)
    inspector = sa.inspect(engine)
    assert set(inspector.get_table_names()) - {"alembic_version"} == set(
        metadata.tables
    )
    for name, table in metadata.tables.items():
        columns = {column["name"]: column for column in inspector.get_columns(name)}
        assert set(columns) == set(table.c.keys()), name
        for column in table.c:
            assert columns[column.name]["nullable"] == column.nullable, (
                name,
                column.name,
            )
            assert columns[column.name]["type"].compile(
                dialect=engine.dialect
            ) == column.type.compile(dialect=engine.dialect), (name, column.name)
        assert set(inspector.get_pk_constraint(name)["constrained_columns"]) == {
            column.name for column in table.primary_key.columns
        }, name
        actual_foreign_keys = {
            (
                tuple(item["constrained_columns"]),
                item["referred_table"],
                tuple(item["referred_columns"]),
                item.get("options", {}).get("ondelete", "NO ACTION"),
            )
            for item in inspector.get_foreign_keys(name)
        }
        expected_foreign_keys = {
            (
                tuple(element.parent.name for element in constraint.elements),
                constraint.referred_table.name,
                tuple(element.column.name for element in constraint.elements),
                constraint.ondelete or "NO ACTION",
            )
            for constraint in table.foreign_key_constraints
        }
        assert actual_foreign_keys == expected_foreign_keys, name
        actual_uniques = {
            tuple(item["column_names"])
            for item in inspector.get_unique_constraints(name)
        }
        expected_uniques = {
            tuple(column.name for column in item.columns)
            for item in table.constraints
            if isinstance(item, sa.UniqueConstraint)
        }
        assert actual_uniques == expected_uniques, name
        assert {item["name"] for item in inspector.get_check_constraints(name)} == {
            item.name
            for item in table.constraints
            if isinstance(item, sa.CheckConstraint)
        }, name
        assert {item["name"] for item in inspector.get_indexes(name)} >= {
            item.name for item in table.indexes
        }, name
    engine.dispose()


def test_계정_탈퇴_후_운영_감사에_대상_식별자가_남지_않는다(postgres_database_url):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        user = u.add(
            "users",
            google_sub=str(uuid4()),
            email="deletion-fixture@example.test",
            display_name="탈퇴 대상",
            status="active",
            state_version=1,
        )
        u.add("service_operator_grants", user_id=user["id"], granted_at=u.timestamp)
        job = register_job(u, "generate_report", user["id"], user["id"])
        claimed = claim_job(u, job["id"], "test-worker")
        assert claimed is not None
        attempt_id = claimed["attempt_id"]
        event = u.add(
            "service_operator_audit_events",
            actor_id=ids["author"],
            actor_kind="operator",
            action="grant",
            target_kind="user",
            target_id=user["id"],
            request_id=str(uuid4()),
            outcome="succeeded",
        )
        u.change("users", {"id": user["id"]}, status="withdrawing")
        withdraw(u, None, user["id"])
        assert u.one("users", id=user["id"], live=False) is None
        assert u.one("job_attempts", id=attempt_id, live=False) is None
        assert u.one("service_operator_grants", user_id=user["id"], live=False) is None
        remaining = u.one("service_operator_audit_events", id=event["id"], live=False)
        assert remaining is None or (
            remaining["target_kind"],
            remaining["target_id"],
        ) == (
            None,
            None,
        )
    engine.dispose()


def test_운영_감사는_보존_기한이_지난_것만_정리한다(postgres_database_url):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        values = {
            "actor_id": ids["author"],
            "actor_kind": "operator",
            "action": "teams_read",
            "request_id": str(uuid4()),
            "outcome": "succeeded",
        }
        expired = u.add(
            "service_operator_audit_events",
            **values,
            created_at=u.timestamp - timedelta(days=91),
            expires_at=u.timestamp - timedelta(days=1),
        )
        live = u.add(
            "service_operator_audit_events",
            **values,
            created_at=u.timestamp - timedelta(days=89),
            expires_at=u.timestamp + timedelta(days=1),
        )
    process_due(SimpleNamespace(engine=engine))
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            u.one("service_operator_audit_events", id=expired["id"], live=False) is None
        )
        assert (
            u.one("service_operator_audit_events", id=live["id"], live=False)
            is not None
        )
    engine.dispose()
