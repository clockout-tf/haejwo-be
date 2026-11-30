"""PostgreSQL coverage for the document tracking timestamp migration."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from scripts.seed import seed


def _document(u, owner_id, source_id, external_id, title, last_success=None):
    return u.add(
        "documents",
        owner_id=owner_id,
        source_id=source_id,
        external_id=external_id,
        title=title,
        latest_version_id=None,
        tracked=True,
        last_successful_check_at=last_success,
        expires_at=u.timestamp + timedelta(days=90),
    )


def _version(u, owner_id, doc_id):
    return u.add(
        "document_versions",
        owner_id=owner_id,
        document_id=doc_id,
        version_no=1,
        parent_version_id=None,
        source_version_ref=None,
        file_ref_id=None,
        extraction_version="v2",
        extracted_text="fixture",
        extraction_metadata={},
        source_modified_at=None,
    )


def _tracking_job(
    u,
    owner_id,
    document_id,
    result_ref,
    *,
    status,
    attempts,
):
    job = register_job(
        u,
        "track_document",
        document_id,
        owner_id,
        effect_key=f"migration:{uuid4()}",
    )
    lease_epoch = max((attempt["lease_epoch"] for attempt in attempts), default=0)
    u.change(
        "jobs",
        {"id": job["id"]},
        status=status,
        lease_epoch=lease_epoch,
        result_ref=result_ref,
    )
    base = datetime(2026, 11, 1, tzinfo=timezone.utc)
    for attempt in attempts:
        u.add(
            "job_attempts",
            job_id=job["id"],
            recovery_round=0,
            attempt_no=attempt["lease_epoch"],
            lease_epoch=attempt["lease_epoch"],
            started_at=base + timedelta(days=attempt["finished_day"] - 1),
            finished_at=base + timedelta(days=attempt["finished_day"]),
            outcome=attempt["outcome"],
        )
    return job


def test_0012는_현재문서에연결된최종성공시도만_마지막성공시각으로복구한다(
    postgres_database_url, monkeypatch
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    base = datetime(2026, 11, 1, tzinfo=timezone.utc)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        integration = u.one("integrations", user_id=ids["author"], provider="google")
        source = u.add(
            "sources",
            user_id=ids["author"],
            kind="drive",
            purpose="input",
            integration_id=integration["id"],
            device_id=None,
            locator="migration-fixture",
            status="active",
        )
        valid = _document(u, ids["author"], source["id"], "current", "valid")
        valid_version = _version(u, ids["author"], valid["id"])
        u.change(
            "documents", {"id": valid["id"]}, latest_version_id=valid_version["id"]
        )
        other = _document(u, ids["author"], source["id"], "other", "other")
        other_version = _version(u, ids["author"], other["id"])
        u.change(
            "documents", {"id": other["id"]}, latest_version_id=other_version["id"]
        )
        failed = _document(u, ids["author"], source["id"], "failed", "failed")
        failed_version = _version(u, ids["author"], failed["id"])
        unknown = _document(u, ids["author"], source["id"], "unknown", "unknown")
        unknown_version = _version(u, ids["author"], unknown["id"])
        cancelled = _document(u, ids["author"], source["id"], "cancelled", "cancelled")
        cancelled_version = _version(u, ids["author"], cancelled["id"])
        wrong_result = _document(
            u, ids["author"], source["id"], "wrong-result", "wrong-result"
        )
        no_source = _document(u, ids["author"], None, "deleted-source", "no source")
        no_source_version = _version(u, ids["author"], no_source["id"])
        _tracking_job(
            u,
            ids["author"],
            valid["id"],
            valid_version["id"],
            status="succeeded",
            attempts=[
                {"lease_epoch": 1, "finished_day": 9, "outcome": "succeeded"},
                {"lease_epoch": 2, "finished_day": 3, "outcome": "succeeded"},
            ],
        )
        _tracking_job(
            u,
            ids["author"],
            other["id"],
            other_version["id"],
            status="succeeded",
            attempts=[{"lease_epoch": 1, "finished_day": 4, "outcome": "succeeded"}],
        )
        _tracking_job(
            u,
            ids["author"],
            failed["id"],
            failed_version["id"],
            status="failed",
            attempts=[{"lease_epoch": 1, "finished_day": 5, "outcome": "failed"}],
        )
        _tracking_job(
            u,
            ids["author"],
            unknown["id"],
            unknown_version["id"],
            status="unknown",
            attempts=[{"lease_epoch": 1, "finished_day": 6, "outcome": "unknown"}],
        )
        _tracking_job(
            u,
            ids["author"],
            cancelled["id"],
            cancelled_version["id"],
            status="cancelled",
            attempts=[{"lease_epoch": 1, "finished_day": 7, "outcome": "succeeded"}],
        )
        _tracking_job(
            u,
            ids["author"],
            wrong_result["id"],
            other_version["id"],
            status="succeeded",
            attempts=[{"lease_epoch": 1, "finished_day": 8, "outcome": "succeeded"}],
        )
        _tracking_job(
            u,
            ids["author"],
            no_source["id"],
            no_source_version["id"],
            status="succeeded",
            attempts=[{"lease_epoch": 1, "finished_day": 10, "outcome": "succeeded"}],
        )

    # Model the deployed 0011 schema, where the new column is absent.
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO alembic_version (version_num) VALUES ('0011_team_withdrawal')"
            )
        )
        connection.execute(
            sa.text("ALTER TABLE documents DROP COLUMN last_successful_check_at")
        )

    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("documents", valid["id"])["last_successful_check_at"] == (
            base + timedelta(days=3)
        )
        assert u.get("documents", other["id"])["last_successful_check_at"] == (
            base + timedelta(days=4)
        )
        for doc in (failed, unknown, cancelled, wrong_result, no_source):
            assert u.get("documents", doc["id"])["last_successful_check_at"] is None
        version = connection.execute(sa.text("SELECT version_num FROM alembic_version"))
        assert version.scalar_one() == "0012_document_tracking_success"
    engine.dispose()
