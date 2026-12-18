"""정책 변경 영향 미리보기의 사용자 수 계산 회귀."""

from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.modules.auth import companies
from app.modules.classification import initialize_policy
from app.modules.classification.domain import PolicySnapshot
from app.modules.classification.impact import access_loss_user_count
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.storage.company_grants import set_resource_grant
from app.use_cases.classification_flow import can_read_classification_resource
from scripts.seed import seed


def _count_access_losses(uow, before, after):
    return access_loss_user_count(
        uow,
        before,
        after,
        can_read_resource=lambda actor, policy: can_read_classification_resource(
            uow, actor, policy
        ),
    )


@pytest.fixture
def impact_case(postgres_database_url):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    users = seed(engine)
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        company = companies.create(uow, "영향 계산 회사", users["author"], 1_000_000)
        uow.add(
            "company_memberships",
            company_id=company["id"],
            user_id=users["reviewer"],
            active=True,
            is_admin=False,
            revision=1,
        )
        workflow = uow.add(
            "workflows",
            owner_id=None,
            owner_company_id=company["id"],
            owner_kind="company",
            start_key=f"impact-{uuid4()}",
        )
        report = uow.add(
            "reports",
            owner_id=None,
            owner_company_id=company["id"],
            owner_kind="company",
            workflow_id=workflow["id"],
            known_max_version=1,
            state_version=1,
        )
        initialize_policy(uow, "report", report["id"], None, users["author"])
        uow.add(
            "review_assignments",
            workflow_id=workflow["id"],
            reviewer_id=users["reviewer"],
            assigned_by=users["author"],
            assigned_at=uow.timestamp,
        )
        for user_id in (users["author"], users["reviewer"]):
            grant, _ = set_resource_grant(
                uow,
                {
                    "owner_company_id": company["id"],
                    "resource_kind": "report",
                    "resource_id": report["id"],
                    "user_id": user_id,
                    "role": "reader",
                },
                active=True,
                expires_at=uow.timestamp + timedelta(days=1),
            )
    yield engine, users, company["id"], report["id"], grant["id"]
    engine.dispose()


def _policies(report_id, owner_id):
    before = PolicySnapshot("report", report_id, "L2", "unconfirmed")
    after = PolicySnapshot("report", report_id, "L3", "confirmed", True, str(owner_id))
    return before, after


def test_살아있는_회사열람권중_정책변경으로_차단되는사용자만_센다(impact_case):
    engine, users, _, report_id, _ = impact_case
    before, after = _policies(report_id, users["author"])
    with engine.begin() as connection:
        count = _count_access_losses(UnitOfWork(connection), before, after)

    assert count == 1


def test_대상정책이_읽기를계속허용하면_손실은_없다(impact_case):
    engine, users, _, report_id, _ = impact_case
    before, _ = _policies(report_id, users["author"])
    after = PolicySnapshot("report", report_id, "L3", "confirmed")
    with engine.begin() as connection:
        count = _count_access_losses(UnitOfWork(connection), before, after)

    assert count == 0


@pytest.mark.parametrize("grant_state", ["expired", "revoked"])
def test_만료되거나_철회된_열람권은_손실대상에_포함하지않는다(impact_case, grant_state):
    engine, users, _, report_id, grant_id = impact_case
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        values = (
            {"valid_until": uow.timestamp - timedelta(seconds=1)}
            if grant_state == "expired"
            else {"revoked_at": uow.timestamp}
        )
        uow.change("resource_grants", {"id": grant_id}, **values)
        workflow_id = uow.get("reports", report_id)["workflow_id"]
        uow.remove("review_assignments", workflow_id=workflow_id)
    before, after = _policies(report_id, users["author"])
    with engine.begin() as connection:
        count = _count_access_losses(UnitOfWork(connection), before, after)

    assert count == 0


def test_사용자목록대신_정수만반환한다(impact_case):
    engine, users, _, report_id, _ = impact_case
    before, after = _policies(report_id, users["author"])
    with engine.begin() as connection:
        result = _count_access_losses(UnitOfWork(connection), before, after)

    assert type(result) is int


def test_배정된_검토자도_단독열람전환의_손실에포함한다(impact_case):
    engine, users, _, report_id, reviewer_grant_id = impact_case
    with engine.begin() as connection:
        UnitOfWork(connection).remove("resource_grants", id=reviewer_grant_id)
    before, after = _policies(report_id, users["author"])
    with engine.begin() as connection:
        count = _count_access_losses(UnitOfWork(connection), before, after)

    assert count == 1


def test_서로다른_자원정책은_비교하지않는다(impact_case):
    engine, users, _, report_id, _ = impact_case
    before, _ = _policies(report_id, users["author"])
    mismatched = PolicySnapshot("report", str(uuid4()), "L3", "confirmed")
    with engine.begin() as connection:
        with pytest.raises(ValueError, match="같은 자원"):
            _count_access_losses(UnitOfWork(connection), before, mismatched)
