"""출처 분류 기본값의 동시 버전 갱신 회귀."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import create_engine

from app.core.exceptions import AppError
from app.modules.classification.changes import set_source_default
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from scripts.seed import seed


@pytest.fixture
def source_default_case(postgres_database_url):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    users = seed(engine)
    with engine.begin() as connection:
        source = UnitOfWork(connection).add(
            "sources",
            user_id=users["author"],
            kind="manual",
            purpose="classification_default_test",
            integration_id=None,
            device_id=None,
            locator="synthetic-source",
            status="active",
        )
    yield engine, users["author"], source["id"]
    engine.dispose()


def _update(engine, actor, source_id, version, grade):
    return _update_scope(engine, actor, source_id, "personal", actor, version, grade)


def _update_scope(engine, actor, source_id, scope_type, scope_id, version, grade):
    with engine.begin() as connection:
        return set_source_default(
            UnitOfWork(connection),
            actor,
            source_id,
            scope_type,
            scope_id,
            {
                "expected_policy_version": version,
                "classification_default": grade,
            },
        )


def _race_two_updates(engine, actor, source_id, version):
    start = Barrier(2)

    def update(grade):
        start.wait(timeout=5)
        try:
            return _update(engine, actor, source_id, version, grade)
        except AppError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as workers:
        return list(workers.map(update, ("L1", "L3")))


@pytest.mark.parametrize(("initial", "version"), [(False, 1), (True, 2)])
def test_동일버전_출처기본값_경합은_한변경만_감사한다(
    source_default_case, initial, version
):
    engine, actor, source_id = source_default_case
    if initial:
        _update(engine, actor, source_id, 1, "L2")

    results = _race_two_updates(engine, actor, source_id, version)
    successes = [result for result in results if isinstance(result, dict)]
    conflicts = [result for result in results if isinstance(result, AppError)]

    assert len(successes) == 1, [
        result.info if isinstance(result, AppError) else result for result in results
    ]
    assert len(conflicts) == 1
    assert conflicts[0].info["code"] == "CLASSIFICATION_CONFLICT"
    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        stored = uow.one(
            "classification_source_defaults",
            source_id=source_id,
            scope_type="personal",
            scope_id=actor,
        )
        audits = uow.rows(
            "classification_audit_events",
            resource_type="source",
            resource_id=source_id,
            event_type="source_default_changed",
        )

    assert stored["policy_version"] == version + 1
    assert len(audits) == version
    audits.sort(key=lambda audit: audit["policy_version"])
    assert [audit["policy_version"] for audit in audits] == list(range(2, version + 2))
    assert audits[-1]["after_policy"]["policy_version"] == stored["policy_version"]


def test_독립_조직관리자는_본인출처의_기본등급을_변경한다(source_default_case):
    engine, actor, source_id = source_default_case
    with engine.begin() as connection:
        team = UnitOfWork(connection).add("organizations", name="가상 독립 조직")
        UnitOfWork(connection).add(
            "org_memberships",
            org_id=team["id"],
            user_id=actor,
            is_admin=True,
            active=True,
        )

    result = _update_scope(
        engine, actor, source_id, "organization", team["id"], 1, "L1"
    )

    assert result["scope_type"] == "organization"
    assert result["scope_id"] == team["id"]
    assert result["classification_default"] == "L1"


@pytest.mark.parametrize("membership_admin", [False, True])
def test_독립조직_비활성계정과_일반구성원은_출처기본값을_변경하지_못한다(
    source_default_case, membership_admin
):
    engine, actor, source_id = source_default_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        team = u.add("organizations", name="가상 독립 조직")
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=actor,
            is_admin=membership_admin,
            active=True,
        )
        if membership_admin:
            u.change("users", {"id": actor}, status="inactive")

    with pytest.raises(AppError) as error:
        _update_scope(engine, actor, source_id, "organization", team["id"], 1, "L2")

    assert error.value.info["code"] == "ACCESS_DENIED"
    with engine.begin() as connection:
        assert not UnitOfWork(connection).rows("classification_source_defaults")


def test_조직관리자는_다른구성원의_개인출처를_조직출처로_간주하지_않는다(
    source_default_case,
):
    engine, actor, _ = source_default_case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        other_user = next(row["id"] for row in u.rows("users") if row["id"] != actor)
        other_source = u.add(
            "sources",
            user_id=other_user,
            kind="manual",
            purpose="classification_default_test",
            integration_id=None,
            device_id=None,
            locator="another-users-source",
            status="active",
        )
        team = u.add("organizations", name="가상 독립 조직")
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=actor,
            is_admin=True,
            active=True,
        )

    with pytest.raises(AppError) as error:
        _update_scope(
            engine, actor, other_source["id"], "organization", team["id"], 1, "L2"
        )

    assert error.value.info["code"] == "RESOURCE_NOT_FOUND"
    with engine.begin() as connection:
        assert not UnitOfWork(connection).rows("classification_source_defaults")
