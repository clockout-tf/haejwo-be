"""실제 이전 PostgreSQL 버전에서 고객 문의 스키마를 이관한다."""

import importlib.util
import sys
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.platform.database import store
from app.platform.database.store import UnitOfWork, create_engine
from tests.test_service_operator_migration import (
    _assert_postgres_constraints_and_indexes,
)


def test_기존가입자보존과_문의테이블및제약조건이관(postgres_database_url, monkeypatch):
    engine = create_engine(postgres_database_url)
    path = Path(__file__).parent / "fixtures/migration_0012/schema.py"
    spec = importlib.util.spec_from_file_location("support_historical_schema", path)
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
                    "VALUES (:id, 'support-old-subject', 'old@example.test', '기존 이름', 'active', 7, now())"
                ),
                {"id": user_id},
            )
        command.upgrade(AlembicConfig("alembic.ini"), "0016_support_tickets")
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            ticket = u.add(
                "support_tickets", owner_id=user_id, type="이관 확인", status="answered"
            )
            message = u.add(
                "support_messages",
                ticket_id=ticket["id"],
                author_id=user_id,
                author_kind="operator",
                body="기존 답변",
                expires_at=ticket["expires_at"],
            )
            delivery = u.add(
                "support_email_deliveries",
                message_id=message["id"],
                recipient_ciphertext="기존 보호 주소",
                status="accepted",
                expires_at=ticket["expires_at"],
            )
        command.upgrade(AlembicConfig("alembic.ini"), "head")
        _assert_postgres_constraints_and_indexes(engine)
        checks = {
            check["name"]
            for check in sa.inspect(engine).get_check_constraints("support_tickets")
        }
        assert {
            "ck7_support_tickets_minimum",
            "ck7_support_tickets_required",
        } <= checks
        with engine.begin() as connection:
            user = UnitOfWork(connection).get("users", user_id)
            assert (user["id"], user["display_name"], user["state_version"]) == (
                user_id,
                "기존 이름",
                7,
            )
            u = UnitOfWork(connection)
            assert u.get("support_tickets", ticket["id"])["status"] == "answered"
            assert u.get("support_messages", message["id"])["body"] == "기존 답변"
            assert (
                u.get("support_email_deliveries", delivery["id"])["status"]
                == "accepted"
            )
        assert {
            "support_tickets",
            "support_messages",
            "support_email_deliveries",
        } <= set(sa.inspect(engine).get_table_names())
        invalid_active_ticket = sa.text(
            "INSERT INTO support_tickets (id, created_at, expires_at, access_state) "
            "VALUES (:id, now(), now() + interval '1 day', 'active')"
        )
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(invalid_active_ticket, {"id": str(uuid4())})
        invalid_purged_ticket = sa.text(
            "INSERT INTO support_tickets "
            "(id, type, status, updated_at, created_at, expires_at, access_state) "
            "VALUES (:id, '이관 확인', 'open', now(), now(), now(), 'purged')"
        )
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(invalid_purged_ticket, {"id": str(uuid4())})
    finally:
        engine.dispose()
