import importlib.util
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.platform.database import store
from app.platform.database.store import UnitOfWork, create_engine
from scripts.seed import seed


def test_빈_DB_이관시_외래키와_ERD_주요_인덱스가_존재한다(
    postgres_database_url, monkeypatch
):
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    engine = create_engine(postgres_database_url)
    try:
        inspector = sa.inspect(engine)
        missing = []
        for table in inspector.get_table_names():
            if table == "alembic_version":
                continue
            primary = inspector.get_pk_constraint(table)["constrained_columns"]
            indexed = {primary[0]} if primary else set()
            indexed.update(
                item["column_names"][0]
                for item in inspector.get_indexes(table)
                if item["column_names"]
                and not item.get("dialect_options", {}).get("postgresql_where")
            )
            for foreign_key in inspector.get_foreign_keys(table):
                first_column = foreign_key["constrained_columns"][0]
                if first_column not in indexed:
                    missing.append(f"{table}.{first_column}")
        assert not missing, missing
        expected_indexes = {
            "jobs": {
                ("status", "next_dispatch_at", "next_attempt_at"),
                ("status", "lease_until"),
                ("status", "next_reconcile_at"),
            },
            "job_attempts": {("job_id", "recovery_round", "attempt_no")},
            "sessions": {("user_id", "expires_at", "last_activity_at")},
            "schedule_occurrences": {("status", "scheduled_at", "registration_order")},
            "review_requests": {("reviewer_id", "status")},
            "requests": {("target_user_id", "status", "next_notify_at")},
            "file_refs": {("blob_id", "access_state", "expires_at")},
            "report_revisions": {("report_id", "version_no")},
        }
        for table, expected in expected_indexes.items():
            actual = {
                tuple(item["column_names"])
                for item in inspector.get_indexes(table)
                if not item.get("dialect_options", {}).get("postgresql_where")
            }
            assert expected <= actual, table
    finally:
        engine.dispose()


def test_기존_알림_설정은_외래키_인덱스_이관_후에도_유지된다(
    postgres_database_url, monkeypatch
):
    engine = create_engine(postgres_database_url)
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    snapshot_path = Path(__file__).parent / "fixtures/migration_0012/schema.py"
    spec = importlib.util.spec_from_file_location("old_schema_0012", snapshot_path)
    historical_schema = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(historical_schema)
    try:
        with monkeypatch.context() as historical:
            historical.setitem(
                sys.modules, "app.platform.database.schema", historical_schema
            )
            historical.setattr(store, "metadata", historical_schema.metadata)
            command.upgrade(
                AlembicConfig("alembic.ini"), "0012_document_tracking_success"
            )
        command.upgrade(AlembicConfig("alembic.ini"), "0018_pending_template_choice")

        def has_workflow_index() -> bool:
            return any(
                index["column_names"][:1] == ["workflow_id"]
                and not index.get("dialect_options", {}).get("postgresql_where")
                for index in sa.inspect(engine).get_indexes(
                    "workflow_notification_preferences"
                )
            )

        def read_preference():
            with engine.begin() as connection:
                return UnitOfWork(connection).one(
                    "workflow_notification_preferences", **identity
                )

        # Test the reversible index migration at 0019 using the actual 0018 tables.
        # The v3 migrations require a database snapshot for rollback.
        historical_tables = sa.MetaData()
        historical_tables.reflect(bind=engine)
        with monkeypatch.context() as historical:
            historical.setattr(store, "metadata", historical_tables)
            ids = seed(engine)
            with engine.begin() as connection:
                unit = UnitOfWork(connection)
                workflow = unit.add(
                    "workflows", owner_id=ids["author"], start_key=str(uuid4())
                )
                identity = {"user_id": ids["author"], "workflow_id": workflow["id"]}
                preference = unit.add(
                    "workflow_notification_preferences", **identity, interval_min=15
                )
            assert not has_workflow_index()
            command.upgrade(
                AlembicConfig("alembic.ini"), "0019_workflow_preference_index"
            )
            assert has_workflow_index()
            assert read_preference() == preference
            command.downgrade(
                AlembicConfig("alembic.ini"), "0018_pending_template_choice"
            )
            assert not has_workflow_index()
            assert read_preference() == preference

        command.upgrade(AlembicConfig("alembic.ini"), "head")
        assert has_workflow_index()
        assert read_preference() == {
            **preference,
            "user_id": str(preference["user_id"]),
            "workflow_id": str(preference["workflow_id"]),
        }
    finally:
        engine.dispose()
