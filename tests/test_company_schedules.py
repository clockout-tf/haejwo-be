"""Exercise a due company schedule, departure, and explicit handoff."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.platform.database.store import UnitOfWork
from app.use_cases.workflow_flow import schedule_tick
from tests.test_company_workflows import (
    _create,
    _reassign_company_run,
    _set_company_member,
    _start_company_run,
    company_case,
)

__all__ = ["company_case"]


def test_회사_예약은_퇴사로_중지된_뒤_담당자_변경과_명시적_재개가_필요하다(
    company_case,
):
    request, users, runtime = company_case
    company = _create(request, users["alice"], "회사 예약")
    base = f"/admin/companies/{company['id']}"
    member_path = f"{base}/members/{users['bob']}"
    joined = request(
        "alice",
        "PUT",
        member_path,
        json={
            "expected_company_revision": 1,
            "expected_member_revision": None,
            "active": True,
            "is_admin": False,
        },
    )
    assert joined.status_code == 200, joined.text
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        template = store.add(
            "report_templates",
            template_key="schedule-native",
            version=1,
            schema={"title": "회사 예약 시험"},
            enabled=True,
        )
    config = {
        "frequency": "daily",
        "local_time": "08:00",
        "timezone": "UTC",
        "period_rule": {},
        "enabled": True,
        "defaults": {
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "template_id": template["id"],
            "input_modes": ["direct"],
            "input_source_ids": [],
            "output_source_ids": [],
            "recipients": [],
        },
    }
    started = request("bob", "POST", "/schedules", json=config)
    assert started.status_code == 201, started.text
    schedule_id = started.json()["data"]["id"]

    def tick(day, *, from_day=None):
        with runtime.engine.begin() as connection:
            store = UnitOfWork(connection)
            if from_day is not None:
                store.change(
                    "schedules",
                    {"id": schedule_id},
                    updated_at=datetime(2040, 3, from_day, 7, tzinfo=timezone.utc),
                )
            store.timestamp = datetime(2040, 3, day, 9, tzinfo=timezone.utc)
            schedule_tick(store, runtime)
            work = store.rows("workflows", owner_company_id=company["id"])
            return [store.one("workflow_runs", workflow_id=row["id"]) for row in work]

    original = tick(1, from_day=1)
    assert len(original) == 1
    assert original[0]["assignee_user_id"] == users["bob"]
    assert original[0]["owner_id"] is None and original[0]["status"] == "collecting"
    assert len(tick(2)) == 1  # Bob's slot leaves the second occurrence queued.
    departed = request(
        "alice",
        "PUT",
        member_path,
        json={
            "expected_company_revision": 2,
            "expected_member_revision": 1,
            "active": False,
            "is_admin": False,
        },
    )
    assert departed.status_code == 200, departed.text
    assert (
        request("bob", "GET", f"/schedules/{schedule_id}/occurrences").status_code
        == 404
    )
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        pending = store.rows("schedule_occurrences", schedule_id=schedule_id)
        assert {row["status"] for row in pending} == {"started", "cancelled"}
        assert not store.rows("requests", workflow_id=original[0]["workflow_id"])
    assert len(tick(3)) == 1

    reassign_path = f"{base}/schedules/{schedule_id}/reassign"
    command = {
        "expected_company_revision": 3,
        "expected_schedule_version": 2,
        "assignee_user_id": users["alice"],
    }
    assert request("charlie", "POST", reassign_path, json=command).status_code == 404
    key = str(uuid4())
    reassign = request("alice", "POST", reassign_path, key=key, json=command)
    assert reassign.status_code == 200, reassign.text
    summary = reassign.json()["data"]
    assert summary["assignee_user_id"] == users["alice"] and not summary["enabled"]
    assert (
        request("alice", "POST", reassign_path, key=key, json=command).json()["data"]
        == summary
    )
    assert len(tick(4)) == 1
    resumed = request(
        "alice",
        "PATCH",
        f"/schedules/{schedule_id}",
        json={
            "expected_schedule_version": summary["schedule_version"],
            "config": config,
        },
    )
    assert resumed.status_code == 200, resumed.text
    after = tick(5, from_day=5)
    assert len(after) == 2
    assert {row["assignee_user_id"] for row in after} == {users["alice"], users["bob"]}


def test_기존_대기회사업무와_예약회차는_예약시각순서를_보존한다(company_case):
    from datetime import timedelta

    request, users, runtime = company_case
    company, template, work = _start_company_run(request, users, runtime)
    personal = request(
        "charlie",
        "POST",
        "/workflows",
        json={
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["direct"],
            "work_context": {"kind": "personal"},
            "completion_policy": "private_finalize",
        },
    )
    assert personal.status_code == 201, personal.json()

    _set_company_member(request, runtime, company["id"], users["bob"], False)
    _reassign_company_run(request, runtime, company, work, users["charlie"])
    blocked = request("charlie", "GET", f"/runs/{work['run']['id']}").json()["data"]
    resumed = request(
        "charlie",
        "POST",
        f"/runs/{work['run']['id']}/resume",
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert resumed.status_code == 200, resumed.json()
    assert resumed.json()["data"]["status"] == "waiting_slot"

    schedule = request(
        "charlie",
        "POST",
        "/schedules",
        json={
            "frequency": "daily",
            "local_time": "23:59",
            "timezone": "UTC",
            "period_rule": {},
            "enabled": True,
            "defaults": {
                "work_context": {
                    "kind": "company",
                    "company_id": company["id"],
                    "org_id": None,
                },
                "template_id": template["id"],
                "input_modes": ["direct"],
                "input_source_ids": [],
                "output_source_ids": [],
                "recipients": [],
            },
        },
    )
    assert schedule.status_code == 201, schedule.json()
    schedule_id = schedule.json()["data"]["id"]
    run_id = work["run"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        waiting = u.get("workflow_runs", run_id)
        queued_at = waiting["queue_at"]
        queued_order = waiting["queue_order"]
        schedule_row = u.get("schedules", schedule_id)
        before = u.add(
            "schedule_occurrences",
            schedule_id=schedule_id,
            scheduled_at=queued_at - timedelta(seconds=1),
            timezone="UTC",
            period_start=queued_at - timedelta(days=1),
            period_end=queued_at - timedelta(seconds=1),
            registration_order=queued_order + 100,
            status="queued",
            schedule_version=schedule_row["schedule_version"],
            settings_snapshot=schedule_row["settings_ref"],
            template_override_id=None,
            template_override_missing=False,
        )
        after = u.add(
            "schedule_occurrences",
            schedule_id=schedule_id,
            scheduled_at=queued_at + timedelta(seconds=1),
            timezone="UTC",
            period_start=queued_at - timedelta(days=1),
            period_end=queued_at + timedelta(seconds=1),
            registration_order=queued_order + 101,
            status="queued",
            schedule_version=schedule_row["schedule_version"],
            settings_snapshot=schedule_row["settings_ref"],
            template_override_id=None,
            template_override_missing=False,
        )

    personal_run_id = personal.json()["data"]["run"]["id"]
    ended = request("charlie", "POST", f"/runs/{personal_run_id}/end", json={})
    assert ended.status_code == 200, ended.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.timestamp = datetime.now(timezone.utc)
        schedule_tick(u, runtime)
        assert u.get("schedule_occurrences", before["id"])["status"] == "started"
        assert u.get("schedule_occurrences", after["id"])["status"] == "queued"
        first_schedule_work = u.one("workflows", occurrence_id=before["id"])
        first_schedule_run = u.one(
            "workflow_runs", workflow_id=first_schedule_work["id"]
        )
        assert first_schedule_run["status"] == "collecting"

    ended_schedule = request(
        "charlie", "POST", f"/runs/{first_schedule_run['id']}/end", json={}
    )
    assert ended_schedule.status_code == 200, ended_schedule.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.timestamp = datetime.now(timezone.utc)
        schedule_tick(u, runtime)
        restored = u.get("workflow_runs", run_id)
        assert restored["status"] == "collecting"
        assert u.get("schedule_occurrences", after["id"])["status"] == "queued"


def test_빈_슬롯의_명시_재개는_먼저_예약된_회사_회차_뒤에_대기한다(company_case):
    from app.modules.workflow import service as workflow_service

    request, users, runtime = company_case
    company, template, work = _start_company_run(request, users, runtime)
    _set_company_member(request, runtime, company["id"], users["bob"], False)
    _reassign_company_run(request, runtime, company, work, users["charlie"])

    config = {
        "frequency": "daily",
        "local_time": "23:59",
        "timezone": "UTC",
        "period_rule": {},
        "enabled": True,
        "defaults": {
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "template_id": template["id"],
            "input_modes": ["direct"],
            "input_source_ids": [],
            "output_source_ids": [],
            "recipients": [],
        },
    }
    created = request("charlie", "POST", "/schedules", json=config)
    assert created.status_code == 201, created.text
    schedule_id = created.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        scheduled_at = u.timestamp - timedelta(seconds=1)
        schedule = u.get("schedules", schedule_id)
        occurrence = u.add(
            "schedule_occurrences",
            schedule_id=schedule_id,
            scheduled_at=scheduled_at,
            timezone="UTC",
            period_start=scheduled_at - timedelta(days=1),
            period_end=scheduled_at,
            registration_order=workflow_service.queue_sequence(u),
            status="queued",
            schedule_version=schedule["schedule_version"],
            settings_snapshot=schedule["settings_ref"],
            template_override_id=None,
            template_override_missing=False,
        )

    blocked = request("charlie", "GET", f"/runs/{work['run']['id']}").json()["data"]
    resumed = request(
        "charlie",
        "POST",
        f"/runs/{work['run']['id']}/resume",
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert resumed.status_code == 200, resumed.json()
    assert resumed.json()["data"]["status"] == "waiting_slot"
    assert resumed.json()["data"]["slot_held"] is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        schedule_tick(u, runtime)
        current = u.get("workflow_runs", work["run"]["id"])
        assert current["status"] == "waiting_slot"
        assert u.get("schedule_occurrences", occurrence["id"])["status"] == "started"
        scheduled_work = u.one("workflows", occurrence_id=occurrence["id"])
        scheduled_run = u.one("workflow_runs", workflow_id=scheduled_work["id"])
        assert scheduled_run["status"] == "collecting"

    ended = request("charlie", "POST", f"/runs/{scheduled_run['id']}/end", json={})
    assert ended.status_code == 200, ended.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        schedule_tick(u, runtime)
        assert u.get("workflow_runs", work["run"]["id"])["status"] == "collecting"
