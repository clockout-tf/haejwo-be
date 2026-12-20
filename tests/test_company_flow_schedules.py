"""회사 flow_v2 직접 입력 일정의 범위와 실행 경계를 검증한다."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.settings import public_template_schema
from app.modules.workflow import service as workflow_service
from app.platform.database.store import UnitOfWork
from tests.fixtures.template_assets import seed_template_assets
from tests.test_company_calculation_templates import _register_template
from tests.test_company_workflows import (
    _create,
    _set_company_member,
    _set_company_team_member,
)

pytest_plugins = ["tests.test_company_workflows"]


@pytest.mark.parametrize("company_owned", [False, True])
@pytest.mark.parametrize(
    "snapshot_state", ["valid", "digest_mismatch", "version_mismatch", "missing"]
)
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
        elif snapshot_state == "version_mismatch":
            u.change(
                "schedule_occurrences",
                {"id": occurrence["id"]},
                settings_snapshot={
                    **occurrence["settings_snapshot"],
                    "template_version": registered["template"]["version"] + 1,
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


def test_회사_일정은_domain_flow를_지원한다(company_case):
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

        schedule = workflow_service.create_schedule(
            u, ids["alice"], config, {}, {}, runtime
        )
        assert schedule["config"]["defaults"]["scope_values"] == registered["scope"]
        assert u.rows("schedules", owner_company_id=company["id"])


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


def _add_input_source(u, user_id: str, *, status: str = "active") -> dict:
    return u.add(
        "sources",
        user_id=user_id,
        kind="drive",
        purpose="input",
        integration_id=None,
        device_id=None,
        locator=f"drive:{uuid4()}",
        status=status,
    )


def _automatic_defaults(
    company_id: str,
    org_id: str | None,
    template: dict,
    source_id: str,
    *,
    role_id: str = "ledger",
    scope_values: dict | None = None,
):
    return {
        "template_id": template["id"],
        "recipients": [],
        "input_modes": ["automatic"],
        "input_source_ids": [source_id],
        "role_mappings": [
            {"role_id": role_id, "source_ids": [source_id], "title_query": "장부"}
        ],
        "output_source_ids": [],
        "work_context": {
            "kind": "company",
            "company_id": company_id,
            "org_id": org_id,
        },
        "completion_policy": "independent_review",
        "scope_values": scope_values or {},
    }


def _schedule_config(due, defaults: dict) -> dict:
    return {
        "frequency": "daily",
        "timezone": "UTC",
        "local_time": due.strftime("%H:%M"),
        "period_rule": {"days": 7},
        "enabled": True,
        "defaults": defaults,
    }


@pytest.mark.parametrize("revoke_team_access", [False, True])
def test_회사_자동일정은_역할과출처를_스냅샷하고_권한에따라_처리한다(
    company_case, revoke_team_access
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"역할 출처 예약 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    with runtime.engine.begin() as connection:
        company_revision = UnitOfWork(connection).get("companies", company["id"])[
            "revision"
        ]
    team_response = request(
        "alice",
        "POST",
        f"/admin/companies/{company['id']}/teams",
        json={
            "expected_company_revision": company_revision,
            "initial_admin_id": ids["alice"],
            "name": "역할 예약 팀",
        },
    )
    assert team_response.status_code == 201, team_response.text
    org_id = team_response.json()["data"]["id"]
    _set_company_team_member(request, runtime, company["id"], org_id, ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(
            u, company["id"], "declarative", runtime, ids["bob"]
        )
        source = _add_input_source(u, ids["bob"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        u.timestamp = due - timedelta(minutes=1)
        schedule = workflow_service.create_schedule(
            u,
            ids["bob"],
            _schedule_config(
                due,
                _automatic_defaults(
                    company["id"], org_id, registered["template"], source["id"]
                ),
            ),
            {},
            {},
            runtime,
        )
        u.timestamp = due + timedelta(minutes=1)
        workflow_service.register_occurrences(
            u, owner_id=ids["bob"], schedule_id=schedule["id"]
        )
        [occurrence] = u.rows(
            "schedule_occurrences", schedule_id=schedule["id"], live=False
        )
        assert occurrence["settings_snapshot"]["input_source_ids"] == [source["id"]]
        assert occurrence["settings_snapshot"]["role_mappings"] == [
            {"role_id": "ledger", "source_ids": [source["id"]], "title_query": "장부"}
        ]
        replacement_source = _add_input_source(u, ids["bob"])
        updated = workflow_service.update_schedule(
            u,
            ids["bob"],
            {
                "expected_schedule_version": schedule["schedule_version"],
                "config": _schedule_config(
                    due,
                    _automatic_defaults(
                        company["id"],
                        org_id,
                        registered["template"],
                        replacement_source["id"],
                    ),
                ),
            },
            {"schedule_id": schedule["id"]},
            {},
            runtime,
        )
        assert updated["config"]["defaults"]["input_source_ids"] == [
            replacement_source["id"]
        ]
        assert u.get("schedule_occurrences", occurrence["id"])["settings_snapshot"][
            "input_source_ids"
        ] == [source["id"]]
        if revoke_team_access:
            membership = u.one("org_memberships", org_id=org_id, user_id=ids["bob"])
            u.change("org_memberships", {"id": membership["id"]}, active=False)
        generation_calls = []
        recovery_requests = []
        workflow_service.activate_occurrences(
            u,
            runtime,
            lambda *_: False,
            lambda work, run_id, _: generation_calls.append(run_id),
            lambda unit, owner, workflow_id, run_id: recovery_requests.append(run_id),
        )
        workflow = u.one("workflows", occurrence_id=occurrence["id"])
        if revoke_team_access:
            assert u.get("schedule_occurrences", occurrence["id"])["status"] == "queued"
            assert workflow is None
            assert not recovery_requests
        else:
            run = u.one("workflow_runs", workflow_id=workflow["id"])
            assert run["settings_snapshot"]["source_ids"] == [source["id"]]
            assert (
                run["settings_snapshot"]["role_mappings"]
                == occurrence["settings_snapshot"]["role_mappings"]
            )
            assert run["status"] == "collecting"
            assert run["input_selection_closed_at"] is not None
            assert not recovery_requests
            jobs = u.rows("jobs", run_id=run["id"])
            assert len(jobs) == 1
            assert jobs[0]["kind"] == "collect_document"
            assert jobs[0]["input_ref"]["automatic_input_collection"]
        assert not generation_calls


@pytest.mark.parametrize("source_state", ["foreign_owner", "disconnected"])
def test_회사_자동일정은_현재_출처권한이_없으면_등록과실행을_차단한다(
    company_case, source_state
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"출처 권한 확인 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(
            u, company["id"], "declarative", runtime, ids["bob"]
        )
        source_owner = ids["charlie"] if source_state == "foreign_owner" else ids["bob"]
        source = _add_input_source(
            u,
            source_owner,
            status="disconnected" if source_state == "disconnected" else "active",
        )
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        u.timestamp = due - timedelta(minutes=1)
        defaults = _automatic_defaults(
            company["id"], None, registered["template"], source["id"]
        )
        with pytest.raises(AppError) as error:
            workflow_service.create_schedule(
                u,
                ids["bob"],
                _schedule_config(due, defaults),
                {},
                {},
                runtime,
            )
        assert error.value.status == 409
        assert not u.rows("schedules", owner_company_id=company["id"])


def test_회사_자동일정은_출처회수후_회차를_시작하지_않는다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"출처 회수 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(
            u, company["id"], "declarative", runtime, ids["bob"]
        )
        source = _add_input_source(u, ids["bob"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        u.timestamp = due - timedelta(minutes=1)
        schedule = workflow_service.create_schedule(
            u,
            ids["bob"],
            _schedule_config(
                due,
                _automatic_defaults(
                    company["id"], None, registered["template"], source["id"]
                ),
            ),
            {},
            {},
            runtime,
        )
        u.timestamp = due + timedelta(minutes=1)
        workflow_service.register_occurrences(
            u, owner_id=ids["bob"], schedule_id=schedule["id"]
        )
        [occurrence] = u.rows(
            "schedule_occurrences", schedule_id=schedule["id"], live=False
        )
        u.change("sources", {"id": source["id"]}, status="disconnected")
        assert not workflow_service.eligible_queued_occurrences(
            u, ids["bob"], include_company=True
        )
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


def test_회사_DOCX_직접일정은_생성후_대기회차를_실행한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"회사 DOCX 일정 {uuid4()}")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template_id = seed_template_assets(u, runtime.storage)
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        u.timestamp = due - timedelta(minutes=1)
        schedule = workflow_service.create_schedule(
            u,
            ids["alice"],
            _schedule_config(
                due,
                {
                    "template_id": template_id,
                    "recipients": [],
                    "input_modes": ["direct"],
                    "input_source_ids": [],
                    "role_mappings": [],
                    "output_source_ids": [],
                    "work_context": {
                        "kind": "company",
                        "company_id": company["id"],
                        "org_id": None,
                    },
                    "completion_policy": "independent_review",
                },
            ),
            {},
            {},
            runtime,
        )
        u.timestamp = due + timedelta(minutes=1)
        workflow_service.register_occurrences(
            u, owner_id=ids["alice"], schedule_id=schedule["id"]
        )
        [occurrence] = u.rows(
            "schedule_occurrences", schedule_id=schedule["id"], live=False
        )
        assert occurrence["status"] == "queued"

        generated = []
        recoveries = []
        workflow_service.activate_occurrences(
            u,
            runtime,
            lambda *_: False,
            lambda _work, run_id, _runtime: generated.append(run_id),
            lambda _u, owner_id, workflow_id, run_id: recoveries.append(
                (owner_id, workflow_id, run_id)
            ),
        )

        started = u.get("schedule_occurrences", occurrence["id"])
        workflow = u.one("workflows", occurrence_id=occurrence["id"])
        run = u.one("workflow_runs", workflow_id=workflow["id"])
        assert started["status"] == "started"
        assert run["owner_company_id"] == company["id"]
        assert run["status"] == "blocked"
        assert recoveries == [(ids["alice"], workflow["id"], run["id"])]
        assert generated == []


def test_회사_자동일정은_역할스냅샷이_변조되면_회차를_시작하지_않는다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"역할 스냅샷 변조 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(
            u, company["id"], "declarative", runtime, ids["bob"]
        )
        source = _add_input_source(u, ids["bob"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        u.timestamp = due - timedelta(minutes=1)
        schedule = workflow_service.create_schedule(
            u,
            ids["bob"],
            _schedule_config(
                due,
                _automatic_defaults(
                    company["id"], None, registered["template"], source["id"]
                ),
            ),
            {},
            {},
            runtime,
        )
        u.timestamp = due + timedelta(minutes=1)
        workflow_service.register_occurrences(
            u, owner_id=ids["bob"], schedule_id=schedule["id"]
        )
        [occurrence] = u.rows(
            "schedule_occurrences", schedule_id=schedule["id"], live=False
        )
        tampered = [
            {
                **occurrence["settings_snapshot"]["role_mappings"][0],
                "role_id": "unknown",
            }
        ]
        u.change(
            "schedule_occurrences",
            {"id": occurrence["id"]},
            settings_snapshot={
                **occurrence["settings_snapshot"],
                "role_mappings": tampered,
            },
        )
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


def test_회사_domain_자동일정은_역할과출처를_저장한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"도메인 자동 일정 거부 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(u, company["id"], "domain", runtime, ids["bob"])
        source = _add_input_source(u, ids["bob"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        u.timestamp = due - timedelta(minutes=1)
        schedule = workflow_service.create_schedule(
            u,
            ids["bob"],
            _schedule_config(
                due,
                _automatic_defaults(
                    company["id"],
                    None,
                    registered["template"],
                    source["id"],
                    role_id="investment_documents_dataset",
                    scope_values=registered["scope"],
                ),
            ),
            {},
            {},
            runtime,
        )
        assert schedule["config"]["defaults"]["input_source_ids"] == [source["id"]]


@pytest.mark.parametrize("plan_state", ["missing", "empty"])
def test_회사_flow_예약은_계산모드가_없으면_거부한다(company_case, plan_state):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"모드 미확정 예약 {uuid4()}")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = _register_template(u, company["id"], "none", runtime, ids["alice"])[
            "template"
        ]
        schema = dict(template["schema"])
        if plan_state == "missing":
            schema.pop("calculation_plan")
        else:
            schema["calculation_plan"] = {}
        u.change("report_templates", {"id": template["id"]}, schema=schema)
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        defaults = {
            "template_id": template["id"],
            "recipients": [],
            "input_modes": ["direct"],
            "input_source_ids": [],
            "role_mappings": [],
            "output_source_ids": [],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "completion_policy": "independent_review",
            "scope_values": {},
        }

        with pytest.raises(AppError) as error:
            workflow_service.create_schedule(
                u,
                ids["alice"],
                _schedule_config(due, defaults),
                {},
                {},
                runtime,
            )

        assert error.value.status == 422
        assert error.value.info["code"] == "VALIDATION_ERROR"
        assert not u.rows("schedules", owner_company_id=company["id"])


def test_명시적_none_계산모드_회사flow_예약은_계속_허용한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"명시 none 예약 {uuid4()}")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = _register_template(u, company["id"], "none", runtime, ids["alice"])[
            "template"
        ]
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        defaults = {
            "template_id": template["id"],
            "recipients": [],
            "input_modes": ["direct"],
            "input_source_ids": [],
            "role_mappings": [],
            "output_source_ids": [],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "completion_policy": "independent_review",
            "scope_values": {},
        }

        schedule = workflow_service.create_schedule(
            u,
            ids["alice"],
            _schedule_config(due, defaults),
            {},
            {},
            runtime,
        )

        assert schedule["config"]["defaults"]["template_id"] == template["id"]


def test_계산모드가_사라진_기존_예약회차는_실행되지_않는다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"미확정 모드 회차 {uuid4()}")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(u, company["id"], "none", runtime, ids["alice"])
        template = registered["template"]
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        defaults = {
            "template_id": template["id"],
            "recipients": [],
            "input_modes": ["direct"],
            "input_source_ids": [],
            "role_mappings": [],
            "output_source_ids": [],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "completion_policy": "independent_review",
            "scope_values": {},
        }
        u.timestamp = due - timedelta(minutes=1)
        schedule = workflow_service.create_schedule(
            u, ids["alice"], _schedule_config(due, defaults), {}, {}, runtime
        )
        u.timestamp = due + timedelta(minutes=1)
        workflow_service.register_occurrences(
            u, owner_id=ids["alice"], schedule_id=schedule["id"]
        )
        [occurrence] = u.rows(
            "schedule_occurrences", schedule_id=schedule["id"], live=False
        )

        schema = dict(template["schema"])
        schema.pop("calculation_plan")
        u.change("report_templates", {"id": template["id"]}, schema=schema)
        u.change(
            "schedule_occurrences",
            {"id": occurrence["id"]},
            settings_snapshot={
                **occurrence["settings_snapshot"],
                "template_digest": digest(public_template_schema(schema)),
            },
        )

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


@pytest.mark.parametrize(
    ("scheduled", "month", "start", "end"),
    [
        ("2025-07-01T09:00:00+09:00", "2025-06", "2025-06-01", "2025-07-01"),
        ("2026-01-01T09:00:00+09:00", "2025-12", "2025-12-01", "2026-01-01"),
    ],
)
def test_domain_monthly_schedule_uses_previous_korean_calendar_month(
    scheduled, month, start, end
):
    from datetime import datetime

    template = {
        "schema": {
            "calculation_plan": {"mode": "domain"},
            "scope_schema": {
                "type": "object",
                "properties": {"month": {"type": "string"}},
                "required": ["month"],
                "additionalProperties": False,
            },
        }
    }
    scope, period_start, period_end = workflow_service._occurrence_domain_scope(
        template, {"month": "2024-01"}, datetime.fromisoformat(scheduled)
    )
    assert scope == {"month": month}
    assert period_start.date().isoformat() == start
    assert period_end.date().isoformat() == end


def test_invalid_month_is_a_validation_error():
    from datetime import datetime, timezone

    template = {
        "schema": {
            "calculation_plan": {"mode": "domain"},
            "scope_schema": {
                "type": "object",
                "properties": {"month": {"type": "string"}},
                "required": ["month"],
                "additionalProperties": False,
            },
        }
    }
    with pytest.raises(AppError) as error:
        workflow_service._schedule_scope_bounds(
            template, {"month": "invalid"}, datetime.now(timezone.utc)
        )
    assert error.value.status == 422


def test_two_roles_can_share_one_scheduled_source():
    template = {
        "schema": {
            "calculation_plan": {
                "mode": "domain",
                "input_roles": [
                    {"id": "finops_billing_raw", "required": True},
                    {"id": "finops_cost_mart_daily", "required": True},
                ],
            }
        }
    }
    mappings = [
        {"role_id": role, "source_ids": ["folder"], "title_query": role}
        for role in ("finops_billing_raw", "finops_cost_mart_daily")
    ]
    assert (
        workflow_service._role_mappings_for_run(
            template,
            {
                "input_modes": ["automatic"],
                "source_ids": ["folder"],
                "role_mappings": mappings,
            },
        )
        == mappings
    )
