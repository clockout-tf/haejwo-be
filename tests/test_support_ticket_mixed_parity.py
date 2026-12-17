"""기존 문의 제약 하나만 존재하는 경우에도 제약과 자료를 보존한다."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.operations.base import Operations

from app.platform.database.store import UnitOfWork

CHECK_NAMES = {
    "minimum": "ck7_support_tickets_minimum",
    "required": "ck7_support_tickets_required",
}


def _migration_config(database_url: str, monkeypatch) -> AlembicConfig:
    monkeypatch.setenv("DATABASE_URL", database_url)
    return AlembicConfig("alembic.ini")


def _checks(connection) -> dict[str, tuple[int, bool]]:
    rows = connection.execute(
        sa.text(
            "SELECT conname, oid, convalidated FROM pg_constraint "
            "WHERE conrelid = 'support_tickets'::regclass "
            "AND conname IN ('ck7_support_tickets_minimum', "
            "'ck7_support_tickets_required')"
        )
    )
    return {name: (oid, validated) for name, oid, validated in rows}


def _ticket_rows(connection) -> tuple:
    return tuple(
        connection.execute(
            sa.text(
                "SELECT id, access_state, owner_id, type, status, updated_at "
                "FROM support_tickets ORDER BY id"
            )
        ).all()
    )


@pytest.mark.parametrize("kept", ["minimum", "required"])
def test_한_제약만_남은_DB에서_기존_OID와_문의자료를_보존한다(
    postgres_database_url, monkeypatch, kept
):
    engine = sa.create_engine(postgres_database_url)
    config = _migration_config(postgres_database_url, monkeypatch)
    missing = "required" if kept == "minimum" else "minimum"
    try:
        command.upgrade(config, "0044_owner_confirmation")
        with engine.begin() as connection:
            uow = UnitOfWork(connection)
            owner_id = str(uuid4())
            uow.add(
                "users",
                id=owner_id,
                google_sub=f"support-mixed-{owner_id}",
                email=f"{owner_id}@example.test",
                display_name="보존 시험 사용자",
                status="active",
                state_version=1,
            )
            uow.add(
                "support_tickets",
                owner_id=owner_id,
                type="general",
                status="open",
                updated_at=uow.timestamp,
            )
            uow.add(
                "support_tickets",
                access_state="purged",
                owner_id=None,
                type=None,
                status=None,
                updated_at=None,
            )
            existing = _checks(connection)
            assert set(existing) == set(CHECK_NAMES.values())
            kept_oid = existing[CHECK_NAMES[kept]][0]
            connection.execute(
                sa.text(
                    f'ALTER TABLE support_tickets DROP CONSTRAINT "{CHECK_NAMES[missing]}"'
                )
            )
            rows_before = _ticket_rows(connection)

        with engine.begin() as connection:
            remaining = _checks(connection)
            assert set(remaining) == {CHECK_NAMES[kept]}
            assert remaining[CHECK_NAMES[kept]][0] == kept_oid
        command.upgrade(config, "head")

        with engine.begin() as connection:
            upgraded = _checks(connection)
            assert set(upgraded) == set(CHECK_NAMES.values())
            assert upgraded[CHECK_NAMES[kept]] == (kept_oid, True)
            assert upgraded[CHECK_NAMES[missing]][1] is True
            assert _ticket_rows(connection) == rows_before
            assert (
                connection.execute(
                    sa.text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0045_support_ticket_parity"
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("kept", ["minimum", "required"])
def test_이행_중_제약_위반_자료가_추가되면_제약과_버전을_롤백한다(
    postgres_database_url, monkeypatch, kept
):
    engine = sa.create_engine(postgres_database_url)
    writer_engine = sa.create_engine(postgres_database_url)
    config = _migration_config(postgres_database_url, monkeypatch)
    missing = "required" if kept == "minimum" else "minimum"
    original_create_check = Operations.create_check_constraint
    injected = False
    try:
        command.upgrade(config, "0044_owner_confirmation")
        with engine.begin() as connection:
            uow = UnitOfWork(connection)
            owner_id = str(uuid4())
            uow.add(
                "users",
                id=owner_id,
                google_sub=f"support-race-{owner_id}",
                email=f"{owner_id}@example.test",
                display_name="경합 시험 사용자",
                status="active",
                state_version=1,
            )
            uow.add(
                "support_tickets",
                owner_id=owner_id,
                type="general",
                status="open",
                updated_at=uow.timestamp,
            )
            uow.add(
                "support_tickets",
                access_state="purged",
                owner_id=None,
                type=None,
                status=None,
                updated_at=None,
            )
            connection.execute(
                sa.text(
                    f'ALTER TABLE support_tickets DROP CONSTRAINT "{CHECK_NAMES[missing]}"'
                )
            )
            existing = _checks(connection)
            assert set(existing) == {CHECK_NAMES[kept]}
            kept_oid = existing[CHECK_NAMES[kept]][0]
            before_rows = _ticket_rows(connection)

        def insert_invalid_row_before_constraint(
            operations, constraint_name, table_name, condition, **kwargs
        ):
            nonlocal injected
            if not injected:
                injected = True
                with writer_engine.begin() as connection:
                    if missing == "required":
                        connection.execute(
                            sa.text(
                                "INSERT INTO support_tickets "
                                "(id, access_state, owner_id, type, status, updated_at, "
                                "created_at, expires_at) "
                                "VALUES (:id, 'active', NULL, 'general', 'open', now(), "
                                "now(), now() + interval '180 days')"
                            ),
                            {"id": str(uuid4())},
                        )
                    else:
                        connection.execute(
                            sa.text(
                                "INSERT INTO support_tickets "
                                "(id, access_state, owner_id, type, status, updated_at, "
                                "created_at, expires_at) "
                                "VALUES (:id, 'purged', :owner_id, NULL, NULL, NULL, "
                                "now(), now() + interval '180 days')"
                            ),
                            {"id": str(uuid4()), "owner_id": owner_id},
                        )
            return original_create_check(
                operations, constraint_name, table_name, condition, **kwargs
            )

        monkeypatch.setattr(
            Operations,
            "create_check_constraint",
            insert_invalid_row_before_constraint,
        )
        with pytest.raises(sa.exc.IntegrityError) as failure:
            command.upgrade(config, "head")
        assert failure.value.orig.diag.constraint_name == CHECK_NAMES[missing]

        assert injected
        with engine.begin() as connection:
            checks = _checks(connection)
            assert set(checks) == {CHECK_NAMES[kept]}
            assert checks[CHECK_NAMES[kept]][0] == kept_oid
            assert checks[CHECK_NAMES[kept]][1] is True
            assert (
                connection.execute(
                    sa.text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0044_owner_confirmation"
            )
            rows_after = _ticket_rows(connection)
            before_by_id = {row[0]: row for row in before_rows}
            after_by_id = {row[0]: row for row in rows_after}
            assert before_by_id.items() <= after_by_id.items()
            added_rows = [
                after_by_id[key] for key in after_by_id.keys() - before_by_id.keys()
            ]
            assert len(added_rows) == 1
            assert added_rows[0][1] == ("active" if missing == "required" else "purged")
    finally:
        engine.dispose()
        writer_engine.dispose()
