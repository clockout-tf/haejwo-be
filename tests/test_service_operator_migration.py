"""서비스 운영 권한과 개인 AI 사용량의 PostgreSQL 계약."""

import importlib.util
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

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
            actual_tables = set(inspector.get_table_names(schema=actual_schema)) - {
                "alembic_version"
            }
            assert actual_tables == set(expected.metadata.tables)
            for name in expected.metadata.tables:
                assert inspector.has_table(name, schema=expected_schema), name
                actual_columns = {
                    column["name"]: column
                    for column in inspector.get_columns(name, schema=actual_schema)
                }
                expected_table = expected.metadata.tables[name]
                assert set(actual_columns) == set(expected_table.c.keys()), name
                for column in expected_table.c:
                    assert actual_columns[column.name]["nullable"] == column.nullable, (
                        name,
                        column.name,
                    )
                    assert actual_columns[column.name]["type"].compile(
                        dialect=engine.dialect
                    ) == column.type.compile(dialect=engine.dialect), (
                        name,
                        column.name,
                    )
                assert set(
                    inspector.get_pk_constraint(name, schema=actual_schema)[
                        "constrained_columns"
                    ]
                ) == {column.name for column in expected_table.primary_key.columns}, (
                    name
                )
                actual_foreign_keys = {
                    (
                        tuple(item["constrained_columns"]),
                        item["referred_table"],
                        tuple(item["referred_columns"]),
                        item.get("options", {}).get("ondelete", "NO ACTION"),
                    )
                    for item in inspector.get_foreign_keys(name, schema=actual_schema)
                }
                expected_foreign_keys = {
                    (
                        tuple(element.parent.name for element in constraint.elements),
                        constraint.referred_table.name,
                        tuple(element.column.name for element in constraint.elements),
                        constraint.ondelete or "NO ACTION",
                    )
                    for constraint in expected_table.foreign_key_constraints
                }
                assert actual_foreign_keys == expected_foreign_keys, name
                actual_uniques = {
                    tuple(item["column_names"])
                    for item in inspector.get_unique_constraints(
                        name, schema=actual_schema
                    )
                }
                expected_uniques = {
                    tuple(column.name for column in item.columns)
                    for item in expected_table.constraints
                    if isinstance(item, sa.UniqueConstraint)
                }
                assert actual_uniques == expected_uniques, name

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


def test_빈_DB_마이그레이션_결과가_현재_스키마와_일치한다(
    postgres_database_url, monkeypatch
):
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    # 기존 마이그레이션의 DDL 컴파일이 프로세스 전역 metadata를 바꾸므로
    # 빈 DB 이력은 별도 프로세스에서 실행해 다른 테스트에 영향을 주지 않는다.
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    engine = create_engine(postgres_database_url)
    _assert_postgres_constraints_and_indexes(engine)

    # Previous deployments ran 0041 without replacing the minimum check. Stamp
    # that persisted shape and verify the additive revision repairs it.
    migration_path = (
        Path(__file__).parents[1] / "migrations/versions/0041_company_run_resume.py"
    )
    migration_spec = importlib.util.spec_from_file_location(
        "migration_0041_resume", migration_path
    )
    migration_0041 = importlib.util.module_from_spec(migration_spec)
    migration_spec.loader.exec_module(migration_0041)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE workflow_runs DROP CONSTRAINT ck7_workflow_runs_minimum"
        )
        connection.exec_driver_sql(
            "ALTER TABLE workflow_runs ADD CONSTRAINT ck7_workflow_runs_minimum "
            f"CHECK ({migration_0041.BASE_MINIMUM_CHECK})"
        )
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :revision"),
            {"revision": "0041_company_run_resume"},
        )
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    _assert_postgres_constraints_and_indexes(engine)

    # 0042_support_ticket_checks intentionally has no downgrade. Exercise the
    # reversible 0041 -> 0040 path in its own schema so the head-parity schema
    # retains every protected support-ticket constraint.
    raw_url = sa.engine.make_url(postgres_database_url)
    downgrade_schema = "haejwo_test_migration_" + uuid4().hex
    schema_admin = sa.create_engine(raw_url, hide_parameters=True)
    with schema_admin.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{downgrade_schema}"'))
    downgrade_url = raw_url.update_query_dict(
        {"options": f"-csearch_path={downgrade_schema}"}
    )
    downgrade_engine = create_engine(
        downgrade_url.render_as_string(hide_password=False)
    )
    try:
        with monkeypatch.context() as downgrade_environment:
            downgrade_environment.setenv(
                "DATABASE_URL", downgrade_url.render_as_string(hide_password=False)
            )
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "upgrade",
                    "0041_company_run_resume",
                ],
                check=True,
            )
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "downgrade",
                    "0040_flow_verification_metadata",
                ],
                check=True,
            )
            inspector = sa.inspect(downgrade_engine)
            workflow_run_columns = {
                column["name"] for column in inspector.get_columns("workflow_runs")
            }
            assert not workflow_run_columns.intersection(
                {"resume_status", "resume_blocked_stage", "resume_slot_held"}
            )
            minimum_check = next(
                check["sqltext"]
                for check in inspector.get_check_constraints("workflow_runs")
                if check["name"] == "ck7_workflow_runs_minimum"
            )
            assert "resume_" not in minimum_check
            assert "assignment_epoch" in minimum_check
            subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                check=True,
            )
            _assert_postgres_constraints_and_indexes(downgrade_engine)
    finally:
        downgrade_engine.dispose()
        with schema_admin.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA "{downgrade_schema}" CASCADE'))
        schema_admin.dispose()
