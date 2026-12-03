"""실제 이전 버전의 PostgreSQL에서 닉네임 이관을 검증한다."""

import importlib.util
import sys
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.platform.database import store
from app.platform.database.store import UnitOfWork, create_engine
from tests.test_service_operator_migration import (
    _assert_postgres_constraints_and_indexes,
)


def test_기존가입자는_식별자와표시이름을유지하고_닉네임미설정으로이관된다(
    postgres_database_url, monkeypatch
):
    engine = create_engine(postgres_database_url)
    path = Path(__file__).parent / "fixtures/migration_0012/schema.py"
    spec = importlib.util.spec_from_file_location("historical_schema_0012", path)
    historical_schema = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(historical_schema)
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    user_id = str(uuid4())
    try:
        with monkeypatch.context() as previous:
            previous.setitem(
                sys.modules, "app.platform.database.schema", historical_schema
            )
            previous.setattr(store, "metadata", historical_schema.metadata)
            command.upgrade(
                AlembicConfig("alembic.ini"), "0012_document_tracking_success"
            )
        command.upgrade(AlembicConfig("alembic.ini"), "0014_report_template_ownership")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (id, google_sub, email, display_name, status, state_version, created_at) "
                    "VALUES (:id, 'old-subject', 'old@example.test', '기존 이름', 'active', 7, now())"
                ),
                {"id": user_id},
            )
        command.upgrade(AlembicConfig("alembic.ini"), "0015_user_nicknames")
        command.upgrade(AlembicConfig("alembic.ini"), "head")
        _assert_postgres_constraints_and_indexes(engine)
        with engine.begin() as connection:
            user = UnitOfWork(connection).get("users", user_id)
            assert (
                user["id"],
                user["google_sub"],
                user["display_name"],
                user["state_version"],
            ) == (user_id, "old-subject", "기존 이름", 7)
            assert user["nickname"] is None
            assert user["nickname_key"] is None
    finally:
        engine.dispose()
