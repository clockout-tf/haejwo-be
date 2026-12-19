"""개인 소유자 확인 상태의 0044 마이그레이션 회귀."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from scripts.seed import seed

PREVIOUS_CHECK = "status IN ('pending','approved','rejected','expired')"


def test_0043_database_preserves_requests_and_allows_owner_confirmation(
    postgres_database_url, monkeypatch
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(
        engine,
        tables=[
            table
            for table in metadata.sorted_tables
            if table.name != "report_warning_acknowledgements"
        ],
    )
    identities = seed(engine)
    now = datetime.now(timezone.utc)
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "ALTER TABLE classification_requests "
                "DROP CONSTRAINT ck_classification_requests_1"
            )
        )
        connection.execute(
            sa.text(
                "ALTER TABLE classification_requests "
                f"ADD CONSTRAINT ck_classification_requests_1 CHECK ({PREVIOUS_CHECK})"
            )
        )
        uow = UnitOfWork(connection)
        existing = uow.add(
            "classification_requests",
            resource_type="document",
            resource_id=str(uuid4()),
            requested_by=identities["author"],
            requested_classification="L1",
            requested_owner_only_read=False,
            requested_sole_viewer_user_id=None,
            previous_policy={"classification": "L2"},
            expected_policy_version=2,
            status="pending",
            reason="기존 요청 보존 확인",
            decision_due_at=uow.timestamp + timedelta(days=1),
            decided_by=None,
            decision_reason=None,
            decided_at=None,
        )
    with engine.begin() as connection:
        connection.execute(
            sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        )
        connection.execute(
            sa.text("INSERT INTO alembic_version VALUES ('0043_classification_policy')")
        )
    with pytest.raises(sa.exc.IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                sa.text("""INSERT INTO classification_requests
                    (id, resource_type, resource_id, requested_by,
                     requested_classification, requested_owner_only_read,
                     previous_policy, expected_policy_version, status, reason,
                     decision_due_at, created_at)
                    VALUES (:id, 'document', :resource, :user, 'L1', false,
                            '{}', 1, 'owner_confirmed', 'before upgrade', :due, :now)"""),
                {
                    "id": str(uuid4()),
                    "resource": str(uuid4()),
                    "user": identities["author"],
                    "due": now + timedelta(days=1),
                    "now": now,
                },
            )

    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    with engine.begin() as connection:
        saved = UnitOfWork(connection).get("classification_requests", existing["id"])
        now = UnitOfWork(connection).timestamp
        result = connection.execute(
            sa.text("""INSERT INTO classification_requests
                (id, resource_type, resource_id, requested_by,
                 requested_classification, requested_owner_only_read,
                 previous_policy, expected_policy_version, status, reason,
                 decision_due_at, decided_by, decided_at, created_at)
                VALUES (:id, 'document', :resource, :user, 'L1', false,
                        '{}', 1, 'owner_confirmed', '본인 확인', :due, NULL, :now, :now)
                RETURNING status, decided_by"""),
            {
                "id": str(uuid4()),
                "resource": str(uuid4()),
                "user": identities["author"],
                "due": now + timedelta(days=1),
                "now": now,
            },
        ).one()
        version = connection.execute(
            sa.text("SELECT version_num FROM alembic_version")
        ).scalar_one()

    assert saved["status"] == "pending"
    assert saved["decided_by"] is None
    assert result == ("owner_confirmed", None)
    assert version == "0047_concurrent_workflows"
    engine.dispose()
