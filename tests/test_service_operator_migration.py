"""서비스 운영 권한과 개인 AI 사용량의 PostgreSQL 계약."""

from datetime import timedelta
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
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from scripts.seed import seed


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
    metadata.create_all(engine)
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
            "jobs", {"id": old_job["id"]}, expires_at=u.timestamp - timedelta(seconds=1)
        )
        RETENTION.minimize(u, "jobs", {"id": old_job["id"]}, independent=True)
        ordinary_job = register_job(u, "track_document", ids["author"], ids["author"])
        ordinary = u.add(
            "job_attempts",
            job_id=ordinary_job["id"],
            recovery_round=0,
            attempt_no=1,
            lease_epoch=1,
            started_at=u.timestamp,
        )
        connection.execute(sa.text("DROP TABLE service_operator_grants"))
        connection.execute(
            sa.text("ALTER TABLE job_attempts DROP COLUMN usage_user_id")
        )
        connection.execute(
            sa.text(
                "CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO alembic_version VALUES ('0012_document_tracking_success')"
            )
        )

    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "0013_service_operator_grants")
    assert "ix_job_attempts_usage_user_id" in {
        index["name"] for index in sa.inspect(engine).get_indexes("job_attempts")
    }
    with engine.begin() as connection:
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
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    engine = create_engine(postgres_database_url)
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
