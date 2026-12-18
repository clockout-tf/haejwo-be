"""개인 전용 판정의 선행 조건인 타인 공유 조회 회귀."""

from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.modules.classification.resources import has_other_user_grants
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from scripts.seed import seed


@pytest.fixture
def sharing_case(postgres_database_url):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    users = seed(engine)
    yield engine, users
    engine.dispose()


def _add_grant(uow, user_id, kind, identity, *, revoked_at=None, valid_until=None):
    return uow.add(
        "resource_grants",
        resource_kind=kind,
        resource_id=identity,
        user_id=user_id,
        role="reader",
        scope={},
        valid_until=valid_until or uow.timestamp + timedelta(days=1),
        revoked_at=revoked_at,
    )


def test_현재_활성_타인공유는_참이다(sharing_case):
    engine, users = sharing_case
    resource_id = str(uuid4())
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        _add_grant(uow, users["reviewer"], "document", resource_id)
        assert has_other_user_grants(uow, users["author"], [("document", resource_id)])


def test_소유자본인에게_부여된_권한은_타인공유가아니다(sharing_case):
    engine, users = sharing_case
    resource_id = str(uuid4())
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        _add_grant(uow, users["author"], "document", resource_id)
        assert not has_other_user_grants(
            uow, users["author"], [("document", resource_id)]
        )


@pytest.mark.parametrize("grant_state", ["expired", "revoked", "inactive_user"])
def test_만료철회_또는_비활성계정_권한은_공유가아니다(sharing_case, grant_state):
    engine, users = sharing_case
    resource_id = str(uuid4())
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        if grant_state == "expired":
            _add_grant(
                uow,
                users["reviewer"],
                "document",
                resource_id,
                valid_until=uow.timestamp - timedelta(seconds=1),
            )
        elif grant_state == "revoked":
            _add_grant(
                uow,
                users["reviewer"],
                "document",
                resource_id,
                revoked_at=uow.timestamp,
            )
        else:
            uow.change("users", {"id": users["reviewer"]}, status="withdrawing")
            _add_grant(uow, users["reviewer"], "document", resource_id)
        assert not has_other_user_grants(
            uow, users["author"], [("document", resource_id)]
        )


@pytest.mark.parametrize(
    "kind", ["file_ref", "workflow", "workflow_run", "report_revision"]
)
def test_연결된_파일과_업무경로_대상공유를_확인한다(sharing_case, kind):
    engine, users = sharing_case
    identity = str(uuid4())
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        _add_grant(uow, users["reviewer"], kind, identity)
        assert has_other_user_grants(uow, users["author"], [(kind, identity)])


@pytest.mark.parametrize(
    ("owner_id", "targets"),
    [
        ("not-a-uuid", [("document", str(uuid4()))]),
        (str(uuid4()), [("document", "malformed-id")]),
        (str(uuid4()), [("", str(uuid4()))]),
        (str(uuid4()), "not-a-target-sequence"),
    ],
)
def test_불명확한_소유자나_대상은_공유로_닫는다(sharing_case, owner_id, targets):
    engine, _ = sharing_case
    with engine.begin() as connection:
        assert has_other_user_grants(UnitOfWork(connection), owner_id, targets)
