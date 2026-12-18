"""정책 변경 요청 만료의 원자성·알림 상태 회귀."""

from datetime import timedelta

import pytest
import sqlalchemy as sa

from app.core.exceptions import AppError
from app.modules.auth import companies
from app.modules.classification import initialize_policy, request_policy_change
from app.modules.classification.expiration import expire_requests
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from scripts.seed import seed


@pytest.fixture
def expiration_case(postgres_database_url):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    identities = seed(engine)
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        company = companies.create(
            uow, "기밀 요청 시험 회사", identities["author"], 1024 * 1024
        )
        uow.add(
            "company_memberships",
            company_id=company["id"],
            user_id=identities["reviewer"],
            active=True,
            is_admin=True,
            revision=1,
        )
        document = uow.add(
            "documents",
            owner_id=None,
            owner_company_id=company["id"],
            source_id=None,
            external_id=None,
            title="회사 기밀 문서",
            latest_version_id=None,
            tracked=False,
        )
    yield engine, identities, company["id"], document["id"]
    engine.dispose()


def _create_downgrade_request(engine, identities, document_id):
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        initialize_policy(uow, "document", document_id, "L3", identities["author"])
        return request_policy_change(
            uow,
            identities["author"],
            "document",
            document_id,
            {
                "target_classification": "L1",
                "expected_policy_version": 1,
                "reason": "기한 만료 동작 검증",
            },
        )


def test_만료는_높은정책을유지하고_승인자상태를갱신하며_재실행안전하다(
    expiration_case,
):
    engine, identities, _, document_id = expiration_case
    request = _create_downgrade_request(engine, identities, document_id)
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        uow.change(
            "classification_requests",
            {"id": request["id"]},
            decision_due_at=uow.timestamp - timedelta(seconds=1),
        )
        versions_before = {
            identity: uow.get("users", identities[identity])["state_version"]
            for identity in ("author", "reviewer")
        }

    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        assert expire_requests(uow) == [request["id"]]
        policy = uow.one(
            "classification_policies",
            resource_type="document",
            resource_id=document_id,
        )
        request_row = uow.get("classification_requests", request["id"])
        audit = uow.one(
            "classification_audit_events",
            request_id=request["id"],
            event_type="expired",
        )
        versions_after = {
            identity: uow.get("users", identities[identity])["state_version"]
            for identity in ("author", "reviewer")
        }
        assert expire_requests(uow) == []
        versions_after_retry = {
            identity: uow.get("users", identities[identity])["state_version"]
            for identity in ("author", "reviewer")
        }
        audit_count = connection.execute(
            sa.text(
                "SELECT count(*) FROM classification_audit_events "
                "WHERE request_id=:request AND event_type='expired'"
            ),
            {"request": request["id"]},
        ).scalar_one()

    assert request_row["status"] == "expired"
    assert policy["classification"] == "L3"
    assert audit["expires_at"] - audit["created_at"] == timedelta(days=180)
    assert versions_after["author"] == versions_before["author"] + 1
    assert versions_after["reviewer"] == versions_before["reviewer"] + 1
    assert versions_after_retry == versions_after
    assert audit_count == 1

    with engine.begin() as connection:
        with pytest.raises(AppError) as error:
            from app.modules.classification import decide_policy_request

            decide_policy_request(
                UnitOfWork(connection),
                identities["reviewer"],
                request["id"],
                {
                    "decision": "approve",
                    "reason": "만료 후 승인",
                    "expected_policy_version": 2,
                },
            )
    assert error.value.status == 409


def test_요청자는_자기요청을_승인할수없다(expiration_case):
    engine, identities, _, document_id = expiration_case
    request = _create_downgrade_request(engine, identities, document_id)
    from app.modules.classification import decide_policy_request

    with engine.begin() as connection:
        with pytest.raises(AppError) as error:
            decide_policy_request(
                UnitOfWork(connection),
                identities["author"],
                request["id"],
                {
                    "decision": "approve",
                    "reason": "자기 승인",
                    "expected_policy_version": 2,
                },
            )
    assert error.value.status == 403
