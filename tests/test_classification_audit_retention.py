"""Classification audit expiry and append-only retention boundaries."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig


def _insert_audit_event(connection, *, created_at, expires_at):
    event_id = str(uuid4())
    connection.execute(
        sa.text(
            """INSERT INTO classification_audit_events
            (id, resource_type, resource_id, event_type, policy_version,
             after_policy, created_at, expires_at)
            VALUES (:id, 'document', :resource_id, 'initialized', 1,
                    CAST('{}' AS jsonb), :created_at, :expires_at)"""
        ),
        {
            "id": event_id,
            "resource_id": str(uuid4()),
            "created_at": created_at,
            "expires_at": expires_at,
        },
    )
    return event_id


def _upgrade_head(postgres_database_url, monkeypatch):
    engine = sa.create_engine(postgres_database_url)
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    return engine


def test_감사_만료일은_생성후_180일보다_앞설수없다(postgres_database_url, monkeypatch):
    engine = _upgrade_head(postgres_database_url, monkeypatch)
    created_at = datetime.now(timezone.utc) - timedelta(days=181)
    early_expiry = created_at + timedelta(days=179)

    with pytest.raises(sa.exc.IntegrityError):
        with engine.begin() as connection:
            _insert_audit_event(
                connection, created_at=created_at, expires_at=early_expiry
            )

    event_id = None
    valid_expiry = created_at + timedelta(days=180)
    with engine.begin() as connection:
        event_id = _insert_audit_event(
            connection, created_at=created_at, expires_at=valid_expiry
        )

    # The append-only trigger rejects even an expired row UPDATE, so expiry
    # cannot be shortened to make a later DELETE appear eligible.
    with pytest.raises(sa.exc.DBAPIError):
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "UPDATE classification_audit_events "
                    "SET expires_at = :expires_at WHERE id = :id"
                ),
                {"id": event_id, "expires_at": early_expiry},
            )

    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.text(
                    "SELECT expires_at FROM classification_audit_events WHERE id = :id"
                ),
                {"id": event_id},
            ).scalar_one()
            == valid_expiry
        )
    engine.dispose()


def test_감사_만료전_수정으로_보존기간을_우회할수없다(
    postgres_database_url, monkeypatch
):
    engine = _upgrade_head(postgres_database_url, monkeypatch)
    created_at = datetime.now(timezone.utc) - timedelta(days=30)
    valid_expiry = created_at + timedelta(days=180)
    event_id = None
    with engine.begin() as connection:
        event_id = _insert_audit_event(
            connection, created_at=created_at, expires_at=valid_expiry
        )

    with pytest.raises(sa.exc.DBAPIError):
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "UPDATE classification_audit_events "
                    "SET expires_at = :expires_at WHERE id = :id"
                ),
                {
                    "id": event_id,
                    "expires_at": datetime.now(timezone.utc) - timedelta(seconds=1),
                },
            )

    with pytest.raises(sa.exc.DBAPIError):
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM classification_audit_events WHERE id = :id"),
                {"id": event_id},
            )

    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.text(
                    "SELECT count(*) FROM classification_audit_events WHERE id = :id"
                ),
                {"id": event_id},
            ).scalar_one()
            == 1
        )

    expired_created_at = datetime.now(timezone.utc) - timedelta(days=181)
    expired_id = None
    with engine.begin() as connection:
        expired_id = _insert_audit_event(
            connection,
            created_at=expired_created_at,
            expires_at=expired_created_at + timedelta(days=180),
        )
    with engine.begin() as connection:
        result = connection.execute(
            sa.text("DELETE FROM classification_audit_events WHERE id = :id"),
            {"id": expired_id},
        )
        assert result.rowcount == 1
    engine.dispose()
