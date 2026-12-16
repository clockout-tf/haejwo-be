from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from time import monotonic
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.modules.workflow import service
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, run_db_transaction


@pytest.fixture
def database(postgres_database_url):
    engine = sa.create_engine(postgres_database_url, hide_parameters=True)
    metadata.create_all(engine)
    yield engine
    engine.dispose()


def at(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def make_schedule(u, *, created, frequency, zone, local_time, defaults=None, **rule):
    u.timestamp = created
    user = u.add(
        "users",
        google_sub=str(uuid4()),
        email=f"{uuid4()}@example.test",
        display_name="일정 사용자",
        status="active",
        state_version=1,
    )
    config = {
        "frequency": frequency,
        "timezone": zone,
        "local_time": local_time,
        "period_rule": {},
        "enabled": True,
        "defaults": defaults or {"input_modes": ["direct"], "input_source_ids": []},
        **rule,
    }
    schedule = service.create_schedule(u, user["id"], config, {}, {}, None)
    return user, schedule, config


def occurrences(u, schedule_id):
    return sorted(
        u.rows("schedule_occurrences", schedule_id=schedule_id, live=False),
        key=lambda row: row["scheduled_at"],
    )


def _pending_template_race(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        now = u.timestamp
        old = u.add(
            "report_templates", template_key="old", version=1, schema={}, enabled=True
        )
        new = u.add(
            "report_templates", template_key="new", version=1, schema={}, enabled=True
        )
        user, schedule, config = make_schedule(
            u,
            created=now - timedelta(minutes=2),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
            defaults={
                "input_modes": ["direct"],
                "input_source_ids": [],
                "template_id": old["id"],
            },
        )
        u.change("schedules", {"id": schedule["id"]}, enabled=False)
        occurrence = u.add(
            "schedule_occurrences",
            schedule_id=schedule["id"],
            scheduled_at=now - timedelta(minutes=1),
            timezone="UTC",
            period_start=now - timedelta(days=1),
            period_end=now - timedelta(minutes=1),
            registration_order=1,
            status="queued",
            schedule_version=1,
        )
    return user, schedule, config, occurrence, old, new


def _wait_for_database_lock(database, blocker):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        with database.connect() as connection:
            blocked = connection.execute(
                sa.text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE :blocker = ANY(pg_blocking_pids(pid)))"
                ),
                {"blocker": blocker},
            ).scalar_one()
        if blocked:
            return
        Event().wait(0.01)
    pytest.fail("다른 트랜잭션의 잠금 대기를 확인하지 못했습니다.")


def test_누락된_회차는_원래_기간으로_한번만_대기하고_취소가_유지된다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        user, schedule, _ = make_schedule(
            u,
            created=at(2026, 1, 1, 8),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
        )
        u.timestamp = at(2026, 1, 4, 10)
        service.register_occurrences(u)
        rows = occurrences(u, schedule["id"])
        assert [row["scheduled_at"] for row in rows] == [
            at(2026, 1, day, 9) for day in range(1, 5)
        ]
        assert rows[0]["period_start"] == at(2025, 12, 31, 9)
        assert [row["registration_order"] for row in rows] == sorted(
            row["registration_order"] for row in rows
        )
        service.cancel_occurrence(
            u, user["id"], {}, {"occurrence_id": rows[1]["id"]}, {}, None
        )
        service.register_occurrences(u)
        again = occurrences(u, schedule["id"])
        assert len(again) == 4
        assert again[1]["status"] == "cancelled"
        assert again[2]["period_start"] == at(2026, 1, 2, 9)


def test_같은_일정을_두_worker가_동시에_처리해도_회차는_중복되지_않는다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        _, schedule, _ = make_schedule(
            u,
            created=at(2026, 1, 1, 8),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
        )
    barrier = Barrier(2)

    def run(_):
        barrier.wait()

        def register(connection):
            u = UnitOfWork(connection)
            u.timestamp = at(2026, 1, 2, 10)
            service.register_occurrences(u)

        run_db_transaction(database, register)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run, range(2)))
    with database.begin() as connection:
        u = UnitOfWork(connection)
        u.timestamp = at(2026, 1, 2, 10)
        rows = occurrences(u, schedule["id"])
        assert [row["scheduled_at"] for row in rows] == [
            at(2026, 1, 1, 9),
            at(2026, 1, 2, 9),
        ]
