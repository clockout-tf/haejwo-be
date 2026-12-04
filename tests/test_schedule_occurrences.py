from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from time import monotonic
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.modules.lifecycle.purge import disable_reference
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


@pytest.mark.parametrize(
    ("created", "check", "zone", "local_time", "expected"),
    [
        (
            at(2026, 3, 7),
            at(2026, 3, 8, 8),
            "America/New_York",
            "02:30",
            [at(2026, 3, 7, 7, 30), at(2026, 3, 8, 7)],
        ),
        (
            at(2026, 10, 31),
            at(2026, 11, 2, 8),
            "America/New_York",
            "01:30",
            [at(2026, 10, 31, 5, 30), at(2026, 11, 1, 5, 30), at(2026, 11, 2, 6, 30)],
        ),
        (
            at(2026, 1, 1),
            at(2026, 1, 2, 1),
            "Asia/Seoul",
            "09:00",
            [at(2026, 1, 1), at(2026, 1, 2)],
        ),
    ],
)
def test_일정의_시간대와_dst를_utc로_변환한다(
    database, created, check, zone, local_time, expected
):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        _, schedule, _ = make_schedule(
            u, created=created, frequency="daily", zone=zone, local_time=local_time
        )
        u.timestamp = check
        service.register_occurrences(u)
        rows = occurrences(u, schedule["id"])
        assert [row["scheduled_at"] for row in rows] == expected
        assert all(row["period_end"] == row["scheduled_at"] for row in rows)
        assert all(
            rows[i]["period_start"] == rows[i - 1]["scheduled_at"]
            for i in range(1, len(rows))
        )


@pytest.mark.parametrize(("year", "february_last"), [(2027, 28), (2028, 29)])
def test_월말과_윤년에는_존재하는_마지막_날에_예약한다(database, year, february_last):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        _, schedule, _ = make_schedule(
            u,
            created=at(year, 1, 1),
            frequency="monthly",
            zone="Asia/Seoul",
            local_time="09:00",
            month_day=31,
        )
        u.timestamp = at(year, 3, 31, 1)
        service.register_occurrences(u)
        rows = occurrences(u, schedule["id"])
        assert [row["scheduled_at"] for row in rows] == [
            at(year, 1, 31),
            at(year, 2, february_last),
            at(year, 3, 31),
        ]
        assert rows[1]["period_start"] == at(year, 1, 31)
        assert rows[2]["period_start"] == at(year, 2, february_last)


def test_주간_회차는_지정된_현지_요일에_등록한다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        _, schedule, _ = make_schedule(
            u,
            created=at(2026, 1, 1),
            frequency="weekly",
            zone="Asia/Seoul",
            local_time="09:00",
            weekday=0,
        )
        u.timestamp = at(2026, 1, 13)
        service.register_occurrences(u)
        rows = occurrences(u, schedule["id"])
        assert [row["scheduled_at"] for row in rows] == [
            at(2026, 1, 5),
            at(2026, 1, 12),
        ]
        assert rows[0]["period_start"] == at(2025, 12, 29)
        assert rows[1]["period_start"] == at(2026, 1, 5)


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


def test_일정_변경_전_회차의_버전을_보존하고_이후_설정을_사용한다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        user, schedule, config = make_schedule(
            u,
            created=at(2026, 1, 1, 8),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
        )
        u.timestamp = at(2026, 1, 3, 10)
        updated = service.update_schedule(
            u,
            user["id"],
            {
                "expected_schedule_version": 1,
                "config": {**config, "local_time": "12:00"},
            },
            {"schedule_id": schedule["id"]},
            {},
            None,
        )
        assert updated["schedule_version"] == 2
        u.timestamp = at(2026, 1, 4, 13)
        service.register_occurrences(u)
        rows = occurrences(u, schedule["id"])
        assert [(r["scheduled_at"], r["schedule_version"]) for r in rows] == [
            (at(2026, 1, 1, 9), 1),
            (at(2026, 1, 2, 9), 1),
            (at(2026, 1, 3, 9), 1),
            (at(2026, 1, 3, 12), 2),
            (at(2026, 1, 4, 12), 2),
        ]


def test_대기_회차가_시작될_때_등록_시점의_설정과_기간을_사용한다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        template1 = u.add(
            "report_templates", template_key="old", version=1, schema={}, enabled=True
        )
        template2 = u.add(
            "report_templates", template_key="new", version=1, schema={}, enabled=True
        )
        user, schedule, original = make_schedule(
            u,
            created=at(2026, 1, 1, 8),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
            defaults={
                "input_modes": ["direct"],
                "input_source_ids": [],
                "template_id": template1["id"],
            },
        )
        u.timestamp = at(2026, 1, 2, 10)
        service.update_schedule(
            u,
            user["id"],
            {
                "expected_schedule_version": 1,
                "config": {
                    **original,
                    "defaults": {
                        **original["defaults"],
                        "template_id": template2["id"],
                    },
                },
            },
            {"schedule_id": schedule["id"]},
            {},
            None,
        )
        rows = occurrences(u, schedule["id"])
        service.activate_occurrences(
            u, None, lambda *_: False, lambda *_: None, lambda *_: None
        )
        workflow = u.one("workflows", occurrence_id=rows[0]["id"])
        run = u.one("workflow_runs", workflow_id=workflow["id"])
        assert run["template_id"] == template1["id"]
        assert run["period_start"] == rows[0]["period_start"]
        assert run["period_end"] == rows[0]["period_end"]
        assert u.get("schedule_occurrences", rows[0]["id"])["status"] == "started"
        assert u.get("schedule_occurrences", rows[1]["id"])["status"] == "queued"


def test_양식재선택은_미실행회차에만적용하고_기간과다른설정을보존한다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        old = u.add(
            "report_templates", template_key="old", version=1, schema={}, enabled=True
        )
        new = u.add(
            "report_templates", template_key="new", version=1, schema={}, enabled=True
        )
        user, schedule, config = make_schedule(
            u,
            created=at(2026, 1, 1, 8),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
            defaults={
                "input_modes": ["direct"],
                "input_source_ids": [],
                "template_id": old["id"],
            },
        )
        u.timestamp = at(2026, 1, 3, 10)
        service.register_occurrences(u)
        u.add(
            "schedule_occurrences",
            schedule_id=schedule["id"],
            scheduled_at=at(2026, 1, 4, 9),
            timezone="UTC",
            period_start=at(2026, 1, 3, 9),
            period_end=at(2026, 1, 4, 9),
            registration_order=100,
            status="scheduled",
            schedule_version=1,
        )
        before = occurrences(u, schedule["id"])
        u.change("schedule_occurrences", {"id": before[0]["id"]}, status="started")
        u.change("schedule_occurrences", {"id": before[1]["id"]}, status="cancelled")
        service.update_schedule(
            u,
            user["id"],
            {
                "expected_schedule_version": 1,
                "config": {
                    **config,
                    "defaults": {
                        **config["defaults"],
                        "template_id": new["id"],
                        "input_modes": ["automatic"],
                    },
                },
                "apply_template_to_pending": True,
            },
            {"schedule_id": schedule["id"]},
            {},
            None,
        )
        after = occurrences(u, schedule["id"])
        assert [row["template_override_id"] for row in after] == [
            None,
            None,
            new["id"],
            new["id"],
        ]
        assert after[2]["template_override_missing"] is False
        assert (
            after[2]["period_start"],
            after[2]["period_end"],
            after[2]["schedule_version"],
            after[2]["registration_order"],
        ) == (
            before[2]["period_start"],
            before[2]["period_end"],
            before[2]["schedule_version"],
            before[2]["registration_order"],
        )
        service.activate_occurrences(
            u, None, lambda *_: False, lambda *_: None, lambda *_: None
        )
        workflow = u.one("workflows", occurrence_id=after[2]["id"])
        run = u.one("workflow_runs", workflow_id=workflow["id"])
        assert run["template_id"] == new["id"]
        assert run["settings_snapshot"]["input_modes"] == ["direct"]


def test_사용할수없는양식의_미실행회차에_재선택을안내한다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        template = u.add(
            "report_templates", template_key="old", version=1, schema={}, enabled=True
        )
        user, schedule, _ = make_schedule(
            u,
            created=at(2026, 1, 1, 8),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
            defaults={
                "input_modes": ["direct"],
                "input_source_ids": [],
                "template_id": template["id"],
            },
        )
        u.timestamp = at(2026, 1, 1, 10)
        service.register_occurrences(u)
        occurrence = occurrences(u, schedule["id"])[0]
        assert (
            service.occurrence_dto(u, occurrence)["template_action_required"] is False
        )
        u.change("report_templates", {"id": template["id"]}, enabled=False)
        assert service.occurrence_dto(u, occurrence)["template_action_required"] is True
        assert not service.eligible_queued_occurrences(u, user["id"])


def test_변경한양식이삭제돼도_이전양식으로자동복구하지않는다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        old = u.add(
            "report_templates", template_key="old", version=1, schema={}, enabled=True
        )
        new = u.add(
            "report_templates", template_key="new", version=1, schema={}, enabled=True
        )
        user, schedule, config = make_schedule(
            u,
            created=at(2026, 1, 1, 8),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
            defaults={
                "input_modes": ["direct"],
                "input_source_ids": [],
                "template_id": old["id"],
            },
        )
        u.timestamp = at(2026, 1, 1, 10)
        service.register_occurrences(u)
        occurrence = occurrences(u, schedule["id"])[0]
        new_config = {
            **config,
            "defaults": {**config["defaults"], "template_id": new["id"]},
        }
        service.update_schedule(
            u,
            user["id"],
            {
                "expected_schedule_version": 1,
                "config": new_config,
                "apply_template_to_pending": True,
            },
            {"schedule_id": schedule["id"]},
            {},
            None,
        )
        disable_reference(u, "report_templates", new)
        u.remove("report_templates", id=new["id"])
        missing = u.get("schedule_occurrences", occurrence["id"])
        assert missing["template_override_id"] is None
        assert missing["template_override_missing"] is True
        assert service.occurrence_dto(u, missing)["template_action_required"] is True
        assert not service.eligible_queued_occurrences(u, user["id"])
        service.update_schedule(
            u,
            user["id"],
            {
                "expected_schedule_version": 2,
                "config": config,
                "apply_template_to_pending": True,
            },
            {"schedule_id": schedule["id"]},
            {},
            None,
        )
        restored = u.get("schedule_occurrences", occurrence["id"])
        assert restored["template_override_id"] == old["id"]
        assert restored["template_override_missing"] is False
        assert service.occurrence_dto(u, restored)["template_action_required"] is False
        assert (
            service.eligible_queued_occurrences(u, user["id"])[0]["id"]
            == occurrence["id"]
        )


def test_예약시작이잠금대기중이면_확정된양식변경을다시읽는다(database):
    user, schedule, config, occurrence, _, new = _pending_template_race(database)
    started = Event()

    def activate():
        with database.begin() as connection:
            u = UnitOfWork(connection)
            started.set()
            service.activate_occurrences(
                u, None, lambda *_: False, lambda *_: None, lambda *_: None
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with database.begin() as connection:
            u = UnitOfWork(connection)
            u.lock_users(user["id"])
            blocker = connection.execute(
                sa.text("SELECT pg_backend_pid()")
            ).scalar_one()
            future = pool.submit(activate)
            assert started.wait(timeout=5)
            _wait_for_database_lock(database, blocker)
            service.update_schedule(
                u,
                user["id"],
                {
                    "expected_schedule_version": 1,
                    "config": {
                        **config,
                        "enabled": False,
                        "defaults": {**config["defaults"], "template_id": new["id"]},
                    },
                    "apply_template_to_pending": True,
                },
                {"schedule_id": schedule["id"]},
                {},
                None,
            )
        future.result(timeout=10)
    with database.begin() as connection:
        u = UnitOfWork(connection)
        work = u.one("workflows", occurrence_id=occurrence["id"])
        assert work is not None
        run = u.one("workflow_runs", workflow_id=work["id"])
        assert run["template_id"] == new["id"]
        assert run["period_start"] == occurrence["period_start"]
        assert run["period_end"] == occurrence["period_end"]


def test_이미시작한회차는_대기중인일정변경으로바뀌지않는다(database):
    user, schedule, config, occurrence, old, new = _pending_template_race(database)
    started = Event()

    def change_schedule():
        with database.begin() as connection:
            u = UnitOfWork(connection)
            started.set()
            service.update_schedule(
                u,
                user["id"],
                {
                    "expected_schedule_version": 1,
                    "config": {
                        **config,
                        "enabled": False,
                        "defaults": {**config["defaults"], "template_id": new["id"]},
                    },
                    "apply_template_to_pending": True,
                },
                {"schedule_id": schedule["id"]},
                {},
                None,
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with database.begin() as connection:
            u = UnitOfWork(connection)
            service.activate_occurrences(
                u, None, lambda *_: False, lambda *_: None, lambda *_: None
            )
            blocker = connection.execute(
                sa.text("SELECT pg_backend_pid()")
            ).scalar_one()
            future = pool.submit(change_schedule)
            assert started.wait(timeout=5)
            _wait_for_database_lock(database, blocker)
        future.result(timeout=10)
    with database.begin() as connection:
        u = UnitOfWork(connection)
        saved = u.get("schedule_occurrences", occurrence["id"])
        work = u.one("workflows", occurrence_id=occurrence["id"])
        run = u.one("workflow_runs", workflow_id=work["id"])
        assert saved["status"] == "started"
        assert saved["template_override_id"] is None
        assert run["template_id"] == old["id"]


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


def test_같은_예정_시각에는_등록_순서에_따라_하나만_시작한다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        template = u.add(
            "report_templates", template_key="queue", version=1, schema={}, enabled=True
        )
        user, first, config = make_schedule(
            u,
            created=at(2026, 1, 1, 8),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
            defaults={
                "input_modes": ["direct"],
                "input_source_ids": [],
                "template_id": template["id"],
            },
        )
        second = service.create_schedule(u, user["id"], config, {}, {}, None)
        u.timestamp = at(2026, 1, 1, 10)
        service.register_occurrences(u)
        rows = sorted(
            occurrences(u, first["id"]) + occurrences(u, second["id"]),
            key=lambda row: row["registration_order"],
        )
        assert len(rows) == 2
        assert rows[0]["scheduled_at"] == rows[1]["scheduled_at"]
        service.activate_occurrences(
            u, None, lambda *_: False, lambda *_: None, lambda *_: None
        )
        assert u.get("schedule_occurrences", rows[0]["id"])["status"] == "started"
        assert u.get("schedule_occurrences", rows[1]["id"])["status"] == "queued"


def test_실행_시각_변경_후_기간은_직전_실제_회차에서_이어진다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        user, schedule, config = make_schedule(
            u,
            created=at(2026, 1, 1, 8),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
        )
        u.timestamp = at(2026, 1, 2, 10)
        service.register_occurrences(u)
        service.update_schedule(
            u,
            user["id"],
            {
                "expected_schedule_version": 1,
                "config": {**config, "local_time": "12:00"},
            },
            {"schedule_id": schedule["id"]},
            {},
            None,
        )
        u.timestamp = at(2026, 1, 3, 13)
        service.register_occurrences(u)
        rows = occurrences(u, schedule["id"])
        assert [row["scheduled_at"] for row in rows] == [
            at(2026, 1, 1, 9),
            at(2026, 1, 2, 9),
            at(2026, 1, 2, 12),
            at(2026, 1, 3, 12),
        ]
        assert [row["period_start"] for row in rows[1:]] == [
            at(2026, 1, 1, 9),
            at(2026, 1, 2, 9),
            at(2026, 1, 2, 12),
        ]


def test_서로_다른_사용자_일정의_동시_등록_순번은_충돌하지_않는다(
    database, monkeypatch
):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        schedules = [
            make_schedule(
                u,
                created=at(2026, 1, 1, 8),
                frequency="daily",
                zone="UTC",
                local_time="09:00",
            )[:2]
            for _ in range(2)
        ]

    barrier = Barrier(2)
    original = service.queue_sequence

    def synchronize_sequence(u):
        barrier.wait(timeout=5)
        return original(u)

    monkeypatch.setattr(service, "queue_sequence", synchronize_sequence)

    def register(user_schedule):
        user, schedule = user_schedule

        def action(connection):
            u = UnitOfWork(connection)
            u.timestamp = at(2026, 1, 1, 10)
            service.register_occurrences(u, owner_id=user["id"])

        run_db_transaction(database, action)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(register, schedules))

    with database.begin() as connection:
        rows = [
            row
            for _, schedule in schedules
            for row in occurrences(UnitOfWork(connection), schedule["id"])
        ]
        assert len(rows) == 2
        assert len({row["registration_order"] for row in rows}) == 2


def test_90일_만료된_취소_회차는_삭제_후_다시_등록되지_않는다(database):
    from app.modules.lifecycle.purge import expire_due

    with database.begin() as connection:
        u = UnitOfWork(connection)
        user, schedule, _ = make_schedule(
            u,
            created=at(2026, 1, 1, 8),
            frequency="daily",
            zone="UTC",
            local_time="09:00",
        )
        u.timestamp = at(2026, 1, 1, 10)
        service.register_occurrences(u)
        first = occurrences(u, schedule["id"])[0]
        service.cancel_occurrence(
            u, user["id"], {}, {"occurrence_id": first["id"]}, {}, None
        )

    with database.begin() as connection:
        u = UnitOfWork(connection)
        u.timestamp = first["expires_at"] + timedelta(seconds=1)
        expire_due(u, None)
        assert not u.one("schedule_occurrences", id=first["id"], live=False)
        service.register_occurrences(u)
        assert not u.one(
            "schedule_occurrences",
            schedule_id=schedule["id"],
            scheduled_at=first["scheduled_at"],
            live=False,
        )
