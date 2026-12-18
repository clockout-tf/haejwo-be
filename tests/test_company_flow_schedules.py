"""회사 flow_v2 직접 입력 일정의 범위와 실행 경계를 검증한다."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.settings import public_template_schema
from app.modules.workflow import service as workflow_service
from app.platform.database.store import UnitOfWork
from tests.test_company_calculation_templates import _register_template
from tests.test_company_workflows import _create, _set_company_member

pytest_plugins = ["tests.test_company_workflows"]


@pytest.mark.parametrize("company_owned", [False, True])
@pytest.mark.parametrize("snapshot_state", ["valid", "digest_mismatch", "missing"])
def test_회사_flow_v2_일정은_범위와_양식스냅샷을_확인한다(
    company_case, snapshot_state, company_owned
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"회사 직접 계산 일정 {uuid4()}")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(
            u,
            company["id"] if company_owned else None,
            "declarative",
            runtime,
            ids["alice"],
        )
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        defaults = {
            "template_id": registered["template"]["id"],
            "recipients": [],
            "input_modes": ["direct"],
            "input_source_ids": [],
            "output_source_ids": [],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "completion_policy": "independent_review",
            "scope_values": registered["scope"],
        }
        config = {
            "frequency": "daily",
            "timezone": "UTC",
            "local_time": due.strftime("%H:%M"),
            "period_rule": {"days": 7},
            "enabled": True,
            "defaults": defaults,
        }
        u.timestamp = due - timedelta(minutes=1)
        schedule = workflow_service.create_schedule(
            u, ids["alice"], config, {}, {}, runtime
        )

        u.timestamp = due + timedelta(minutes=1)
        workflow_service.register_occurrences(
            u, owner_id=ids["alice"], schedule_id=schedule["id"]
        )
        [occurrence] = u.rows(
            "schedule_occurrences", schedule_id=schedule["id"], live=False
        )
        assert (
            occurrence["settings_snapshot"]["template_version"]
            == registered["template"]["version"]
        )
        assert occurrence["settings_snapshot"]["template_digest"] == digest(
            public_template_schema(registered["template"]["schema"])
        )
        if snapshot_state == "digest_mismatch":
            u.change(
                "schedule_occurrences",
                {"id": occurrence["id"]},
                settings_snapshot={
                    **occurrence["settings_snapshot"],
                    "template_digest": "0" * 64,
                },
            )
        elif snapshot_state == "missing":
            u.change(
                "schedule_occurrences",
                {"id": occurrence["id"]},
                settings_snapshot={
                    key: value
                    for key, value in occurrence["settings_snapshot"].items()
                    if key not in {"template_version", "template_digest"}
                },
            )

        generation_calls = []
        recovery_requests = []
        workflow_service.activate_occurrences(
            u,
            runtime,
            lambda *_: False,
            lambda work, run_id, _: generation_calls.append(run_id),
            lambda unit, owner, workflow_id, run_id: recovery_requests.append(
                (owner, workflow_id, run_id)
            ),
        )

        persisted = u.get("schedule_occurrences", occurrence["id"])
        workflow = u.one("workflows", occurrence_id=occurrence["id"])
        run = u.one("workflow_runs", workflow_id=workflow["id"]) if workflow else None
        if snapshot_state == "valid":
            assert persisted["status"] == "started"
            assert workflow["owner_company_id"] == company["id"]
            assert run["scope_values"] == registered["scope"]
            assert (
                run["settings_snapshot"]["template_version"]
                == registered["template"]["version"]
            )
            assert run["status"] == "blocked"
            assert run["blocked_stage"] == "input_collection"
            assert recovery_requests == [(ids["alice"], workflow["id"], run["id"])]
            assert not u.rows("jobs", run_id=run["id"])
        else:
            assert persisted["status"] == "queued"
            assert workflow is None
            assert run is None
            assert not recovery_requests
        assert not generation_calls


def test_다른_회사_사용자는_flow_v2_일정을_등록할_수_없다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"회사 일정 권한 {uuid4()}")
    with runtime.engine.begin() as connection:
        registered = _register_template(
            UnitOfWork(connection), None, "declarative", runtime, ids["alice"]
        )

    response = request(
        "charlie",
        "POST",
        "/schedules",
        json={
            "frequency": "daily",
            "timezone": "UTC",
            "local_time": "09:00",
            "period_rule": {"days": 7},
            "enabled": True,
            "defaults": {
                "template_id": registered["template"]["id"],
                "recipients": [],
                "input_modes": ["direct"],
                "input_source_ids": [],
                "output_source_ids": [],
                "work_context": {
                    "kind": "company",
                    "company_id": company["id"],
                    "org_id": None,
                },
                "completion_policy": "independent_review",
                "scope_values": registered["scope"],
            },
        },
    )

    assert response.status_code == 404, response.json()


@pytest.mark.parametrize("input_modes", [["automatic"], ["recording"]])
def test_회사_flow_v2_일정은_자동수집과_녹음을_거부한다(company_case, input_modes):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"자동수집 차단 일정 {uuid4()}")
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(u, None, "declarative", runtime, ids["alice"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        u.timestamp = due - timedelta(minutes=1)
        defaults = {
            "template_id": registered["template"]["id"],
            "recipients": [],
            "input_modes": input_modes,
            "input_source_ids": [],
            "output_source_ids": [],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "completion_policy": "independent_review",
            "scope_values": registered["scope"],
        }
        config = {
            "frequency": "daily",
            "timezone": "UTC",
            "local_time": due.strftime("%H:%M"),
            "period_rule": {"days": 7},
            "enabled": True,
            "defaults": defaults,
        }

        with pytest.raises(AppError) as error:
            workflow_service.create_schedule(u, ids["alice"], config, {}, {}, runtime)

        assert error.value.status == 409
        assert not u.rows("schedules", owner_company_id=company["id"])


def test_회사_일정은_domain_flow를_지원하지_않는다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"domain 일정 차단 {uuid4()}")
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(u, None, "domain", runtime, ids["alice"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        u.timestamp = due - timedelta(minutes=1)
        config = {
            "frequency": "daily",
            "timezone": "UTC",
            "local_time": due.strftime("%H:%M"),
            "period_rule": {"days": 7},
            "enabled": True,
            "defaults": {
                "template_id": registered["template"]["id"],
                "recipients": [],
                "input_modes": ["direct"],
                "input_source_ids": [],
                "output_source_ids": [],
                "work_context": {
                    "kind": "company",
                    "company_id": company["id"],
                    "org_id": None,
                },
                "completion_policy": "independent_review",
                "scope_values": registered["scope"],
            },
        }

        with pytest.raises(AppError) as error:
            workflow_service.create_schedule(u, ids["alice"], config, {}, {}, runtime)

        assert error.value.status == 409
        assert not u.rows("schedules", owner_company_id=company["id"])


def test_회사_일정은_다른_회사의_flow_v2_양식을_거부한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"대상 회사 {uuid4()}")
    other_company = _create(request, ids["charlie"], f"다른 회사 {uuid4()}")
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(
            u,
            other_company["id"],
            "declarative",
            runtime,
            ids["charlie"],
        )
        defaults = {
            "template_id": registered["template"]["id"],
            "recipients": [],
            "input_modes": ["direct"],
            "input_source_ids": [],
            "output_source_ids": [],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "completion_policy": "independent_review",
            "scope_values": registered["scope"],
        }
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        u.timestamp = due - timedelta(minutes=1)
        config = {
            "frequency": "daily",
            "timezone": "UTC",
            "local_time": due.strftime("%H:%M"),
            "period_rule": {"days": 7},
            "enabled": True,
            "defaults": defaults,
        }

        with pytest.raises(AppError) as error:
            workflow_service.create_schedule(u, ids["alice"], config, {}, {}, runtime)

        assert error.value.status == 404
        assert not u.rows("schedules", owner_company_id=company["id"])


def test_회사_권한이_회수된_예약회차는_실행되지_않는다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"권한 회수 일정 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(u, None, "declarative", runtime, ids["bob"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        defaults = {
            "template_id": registered["template"]["id"],
            "recipients": [],
            "input_modes": ["direct"],
            "input_source_ids": [],
            "output_source_ids": [],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "completion_policy": "independent_review",
            "scope_values": registered["scope"],
        }
        config = {
            "frequency": "daily",
            "timezone": "UTC",
            "local_time": due.strftime("%H:%M"),
            "period_rule": {"days": 7},
            "enabled": True,
            "defaults": defaults,
        }
        u.timestamp = due - timedelta(minutes=1)
        schedule = workflow_service.create_schedule(
            u, ids["bob"], config, {}, {}, runtime
        )
        u.timestamp = due + timedelta(minutes=1)
        workflow_service.register_occurrences(
            u, owner_id=ids["bob"], schedule_id=schedule["id"]
        )
        occurrence = u.one("schedule_occurrences", schedule_id=schedule["id"])
        membership = u.one(
            "company_memberships", company_id=company["id"], user_id=ids["bob"]
        )
        u.change("company_memberships", {"id": membership["id"]}, active=False)

        generation_calls = []
        recovery_requests = []
        workflow_service.activate_occurrences(
            u,
            runtime,
            lambda *_: False,
            lambda work, run_id, _: generation_calls.append(run_id),
            lambda unit, owner, workflow_id, run_id: recovery_requests.append(run_id),
        )

        assert u.get("schedule_occurrences", occurrence["id"])["status"] == "queued"
        assert not u.one("workflows", occurrence_id=occurrence["id"])
        assert not generation_calls
        assert not recovery_requests
