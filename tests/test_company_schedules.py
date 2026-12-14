"""Exercise a due company schedule, departure, and explicit handoff."""

from datetime import datetime, timezone
from uuid import uuid4

from app.platform.database.store import UnitOfWork
from app.use_cases.workflow_flow import schedule_tick
from tests.test_company_workflows import _create, company_case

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
