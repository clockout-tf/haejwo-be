"""팀 삭제 작업의 만료된 실행권 인계를 PostgreSQL에서 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork


@pytest.fixture
def database(postgres_database_url):
    engine = sa.create_engine(postgres_database_url, hide_parameters=True)
    metadata.create_all(engine)
    yield engine
    engine.dispose()


def add_due_purge(u):
    now = u.timestamp
    org = u.add(
        "organizations",
        name="삭제 대기 팀",
        retired_at=now,
        purge_due_at=now,
    )
    task = u.add(
        "team_purge_tasks",
        org_id=org["id"],
        status="pending",
        purge_due_at=now,
        lease_owner=None,
        lease_until=None,
        lease_epoch=0,
        attempt_count=0,
        last_error_code=None,
        completed_at=None,
        expires_at=None,
    )
    return org, task


def expire_lease(database, task_id):
    with database.begin() as conn:
        u = UnitOfWork(conn)
        task = u.one("team_purge_tasks", id=task_id, live=False)
        assert task is not None
        u.change(
            "team_purge_tasks",
            {"id": task_id},
            lease_until=u.timestamp - timedelta(seconds=1),
        )
        return task


def assert_single_success(database, org_id, task_id):
    with database.begin() as conn:
        u = UnitOfWork(conn)
        task = u.one("team_purge_tasks", id=task_id, live=False)
        assert task is not None
        assert task["status"] == "succeeded"
        assert task["lease_epoch"] == 2
        assert task["attempt_count"] == 2
        assert task["lease_owner"] is None
        assert u.one("organizations", id=org_id) is None
        events = u.rows("minimum_audit_events", live=False)
        assert [(event["event_type"], event["outcome"]) for event in events] == [
            ("team_purge", "succeeded")
        ]
        assert set(events[0]) == {
            "id",
            "event_type",
            "outcome",
            "occurred_at",
            "expires_at",
        }


class PauseAfterClaim:
    """첫 Worker의 실행권 커밋 직후, 삭제 트랜잭션 전에 정지한다."""

    def __init__(self, engine, claimed, resume):
        self._engine = engine
        self._claimed = claimed
        self._resume = resume
        self._transactions = 0

    def begin(self):
        engine = self

        class Transaction:
            def __enter__(self):
                self.context = engine._engine.begin()
                return self.context.__enter__()

            def __exit__(self, *args):
                result = self.context.__exit__(*args)
                engine._transactions += 1
                if engine._transactions == 2:
                    engine._claimed.set()
                    if not engine._resume.wait(timeout=10):
                        raise TimeoutError("첫 Worker 재개 대기 시간 초과")
                return result

        return Transaction()


def test_만료된_실행권은_새_worker에게_인계되고_늦은_성공은_무시된다(database):
    from app.modules.lifecycle import team_purge

    with database.begin() as conn:
        org, task = add_due_purge(UnitOfWork(conn))

    claimed = Event()
    resume = Event()
    first_runtime = SimpleNamespace(engine=PauseAfterClaim(database, claimed, resume))
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(team_purge.process_due, first_runtime)
        try:
            assert claimed.wait(timeout=10), "첫 Worker가 실행권을 얻지 못함"
            lease = expire_lease(database, task["id"])
            assert lease["lease_epoch"] == 1
            team_purge.process_due(SimpleNamespace(engine=database))
        finally:
            resume.set()
        first.result(timeout=10)

    assert_single_success(database, org["id"], task["id"])


def test_만료된_이전_실행권의_늦은_실패는_인계된_결과를_덮지_않는다(
    database, monkeypatch
):
    from app.modules.lifecycle import team_purge

    with database.begin() as conn:
        org, task = add_due_purge(UnitOfWork(conn))

    failure_reached = Event()
    resume_failure = Event()
    original_remove = UnitOfWork.remove
    original_one = UnitOfWork.one
    first_worker_id = None

    def fail_org_delete(u, name, **filters):
        if (
            get_ident() == first_worker_id
            and name == "organizations"
            and filters.get("id") == org["id"]
        ):
            failure_reached.set()
            raise RuntimeError("실패 주입: 이전 실행권의 삭제 작업")
        return original_remove(u, name, **filters)

    def pause_old_failure(u, name, *args, **filters):
        if (
            get_ident() == first_worker_id
            and name == "team_purge_tasks"
            and failure_reached.is_set()
            and not resume_failure.is_set()
        ):
            if not resume_failure.wait(timeout=10):
                raise TimeoutError("이전 Worker 실패 처리 재개 대기 시간 초과")
        return original_one(u, name, *args, **filters)

    monkeypatch.setattr(UnitOfWork, "remove", fail_org_delete)
    monkeypatch.setattr(UnitOfWork, "one", pause_old_failure)

    def run_first_worker():
        nonlocal first_worker_id
        first_worker_id = get_ident()
        team_purge.process_due(SimpleNamespace(engine=database))

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(run_first_worker)
        try:
            assert failure_reached.wait(timeout=10), (
                "첫 Worker가 실패 분기에 도달하지 못함"
            )
            lease = expire_lease(database, task["id"])
            assert lease["status"] == "running"
            assert lease["lease_epoch"] == 1
            team_purge.process_due(SimpleNamespace(engine=database))
        finally:
            resume_failure.set()
        first.result(timeout=10)

    assert_single_success(database, org["id"], task["id"])
