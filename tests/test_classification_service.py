"""기밀 정책의 PostgreSQL 서비스 계약 회귀."""

from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine

from app.core.exceptions import AppError
from app.modules.classification import (
    decide_policy_request,
    effective_policy,
    initialize_policy,
    request_policy_change,
)
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from scripts.seed import seed


@pytest.fixture
def classification_case(postgres_database_url):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    identities = seed(engine)
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        document = uow.add(
            "documents",
            owner_id=identities["author"],
            source_id=None,
            external_id=None,
            title="가상 문서",
            latest_version_id=None,
            tracked=False,
        )
    yield engine, identities, document["id"]
    engine.dispose()


def test_missing_policy_defaults_to_unconfirmed_l2(classification_case):
    engine, identities, document_id = classification_case
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        policy = initialize_policy(
            uow, "document", document_id, None, identities["author"]
        )

    assert policy.classification == "L2"
    assert policy.confirmation_state == "unconfirmed"
    assert policy.policy_version == 1


def test_stronger_request_applies_immediately_and_self_approval_is_denied(
    classification_case,
):
    engine, identities, document_id = classification_case
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        initialize_policy(uow, "document", document_id, "L1", identities["author"])
        request = request_policy_change(
            uow,
            identities["author"],
            "document",
            document_id,
            {
                "target_classification": "L3",
                "expected_policy_version": 1,
                "reason": "보호",
            },
        )
        current = effective_policy(uow, "document", document_id)

    assert request["status"] == "pending"
    assert current.classification == "L3"
    with engine.begin() as connection:
        with pytest.raises(AppError) as error:
            decide_policy_request(
                UnitOfWork(connection),
                identities["author"],
                request["id"],
                {"decision": "approve", "reason": "자기 승인"},
            )
    assert error.value.status == 403


def test_stale_policy_version_conflicts(classification_case):
    engine, identities, document_id = classification_case
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        initialize_policy(uow, "document", document_id, "L1", identities["author"])
        with pytest.raises(AppError) as error:
            request_policy_change(
                uow,
                identities["author"],
                "document",
                document_id,
                {
                    "target_classification": "L2",
                    "expected_policy_version": 0,
                    "reason": "변경",
                },
            )
    assert error.value.status == 409


def test_policy_audit_expires_after_180_days(classification_case):
    engine, identities, document_id = classification_case
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        initialize_policy(uow, "document", document_id, "L1", identities["author"])
        audit = uow.one(
            "classification_audit_events",
            resource_type="document",
            resource_id=document_id,
        )
    assert audit["expires_at"] - audit["created_at"] == timedelta(days=180)


def test_감사기록은_보존기간중_수정과_삭제를_거부한다(classification_case):
    engine, identities, document_id = classification_case
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        initialize_policy(uow, "document", document_id, "L1", identities["author"])
        audit = uow.one(
            "classification_audit_events",
            resource_type="document",
            resource_id=document_id,
        )
    with pytest.raises(Exception, match="append-only"):
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "UPDATE classification_audit_events SET reason = 'changed' WHERE id = :id"
                ),
                {"id": audit["id"]},
            )
    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.text("SELECT 1 FROM classification_audit_events WHERE id = :id"),
                {"id": audit["id"]},
            ).first()
            is not None
        )
    with pytest.raises(Exception, match="retention has not expired"):
        with engine.begin() as connection:
            result = connection.execute(
                sa.text("DELETE FROM classification_audit_events WHERE id = :id"),
                {"id": audit["id"]},
            )
            assert result.rowcount == 1


def test_감사기록은_180일이_지난후_삭제할수있다(classification_case):
    engine, identities, document_id = classification_case
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        initialize_policy(uow, "document", document_id, "L1", identities["author"])
        expired_at = uow.timestamp - timedelta(seconds=1)
        connection.execute(
            sa.text("""INSERT INTO classification_audit_events
                (id, resource_type, resource_id, actor_user_id, request_id,
                 event_type, policy_version, before_policy, after_policy,
                 reason, created_at, expires_at)
                VALUES (:id, 'document', :resource, :actor, NULL, 'expired', 1,
                        NULL, '{}', NULL, :created, :expires)"""),
            {
                "id": str(uuid4()),
                "resource": document_id,
                "actor": identities["author"],
                "created": expired_at - timedelta(days=180),
                "expires": expired_at,
            },
        )
        expired_id = connection.execute(
            sa.text(
                "SELECT id FROM classification_audit_events WHERE expires_at = :expires"
            ),
            {"expires": expired_at},
        ).scalar_one()
    with engine.begin() as connection:
        connection.execute(
            sa.text("DELETE FROM classification_audit_events WHERE id = :id"),
            {"id": expired_id},
        )
        assert (
            connection.execute(
                sa.text("SELECT 1 FROM classification_audit_events WHERE id = :id"),
                {"id": expired_id},
            ).first()
            is None
        )
