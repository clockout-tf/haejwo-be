"""회사 flow_v2 정기 예약의 scope_values 검증을 확인한다."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.report import domain_calculations
from app.modules.workflow import service as workflow_service
from app.platform.database.store import UnitOfWork
from tests.test_company_calculation_templates import _register_template
from tests.test_company_workflows import _create

pytest_plugins = ["tests.test_company_workflows"]


def _template_with_scope(u, company_id: str, runtime, actor: str) -> dict:
    registered = _register_template(u, company_id, "declarative", runtime, actor)
    schema = {
        **registered["template"]["schema"],
        "scope_schema": {
            "type": "object",
            "properties": {
                "report_month": {"type": "string", "pattern": "^\\d{4}-\\d{2}$"}
            },
            "required": ["report_month"],
            "additionalProperties": False,
        },
    }
    u.change("report_templates", {"id": registered["template"]["id"]}, schema=schema)
    return registered["template"]


def _defaults(company_id: str, template: dict) -> dict:
    return {
        "template_id": template["id"],
        "recipients": [],
        "input_modes": ["direct"],
        "input_source_ids": [],
        "output_source_ids": [],
        "work_context": {"kind": "company", "company_id": company_id, "org_id": None},
        "completion_policy": "independent_review",
        "scope_values": {"report_month": "2026-12"},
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


@pytest.mark.parametrize(
    "scope_values",
    [None, {}, {"report_month": 202612}],
    ids=["미지정", "필수값-누락", "형식오류"],
)
def test_회사_flow_예약생성은_미지정_또는_잘못된_scope를_거부한다(
    company_case, scope_values
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"범위 예약 {uuid4()}")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = _template_with_scope(u, company["id"], runtime, ids["alice"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        defaults = _defaults(company["id"], template)
        if scope_values is None:
            defaults.pop("scope_values")
        else:
            defaults["scope_values"] = scope_values

        with pytest.raises(AppError) as error:
            workflow_service.create_schedule(
                u, ids["alice"], _schedule_config(due, defaults), {}, {}, runtime
            )

        assert error.value.status == 422
        assert error.value.info["code"] == "INVALID_CONTENT"
        assert not u.rows("schedules", owner_company_id=company["id"])


def test_회사_flow_예약수정은_scope를_재검증한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"범위 예약 수정 {uuid4()}")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = _template_with_scope(u, company["id"], runtime, ids["alice"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        defaults = _defaults(company["id"], template)
        schedule = workflow_service.create_schedule(
            u, ids["alice"], _schedule_config(due, defaults), {}, {}, runtime
        )

        with pytest.raises(AppError) as error:
            workflow_service.update_schedule(
                u,
                ids["alice"],
                {
                    "expected_schedule_version": schedule["schedule_version"],
                    "config": _schedule_config(due, {**defaults, "scope_values": {}}),
                },
                {"schedule_id": schedule["id"]},
                {},
                runtime,
            )

        assert error.value.status == 422
        assert error.value.info["code"] == "INVALID_CONTENT"
        assert u.get("schedules", schedule["id"])["schedule_version"] == 1


def test_회사_flow_예약회차는_실제기간으로_scope를_검증한다(company_case, monkeypatch):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"실행 범위 검증 {uuid4()}")
    original_validate_scope = domain_calculations.validate_scope
    validated_periods = []

    def record_scope_validation(definition, values, period_start, period_end):
        validated_periods.append((period_start, period_end))
        original_validate_scope(definition, values, period_start, period_end)

    monkeypatch.setattr(domain_calculations, "validate_scope", record_scope_validation)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = _template_with_scope(u, company["id"], runtime, ids["alice"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        defaults = _defaults(company["id"], template)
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
        workflow_service.activate_occurrences(
            u,
            runtime,
            lambda *_: False,
            lambda *_: None,
            lambda *_: None,
        )

        [run] = u.rows("workflow_runs", owner_company_id=company["id"])
        assert run["scope_values"] == defaults["scope_values"]
        assert run["period_start"] == occurrence["period_start"]
        assert run["period_end"] == occurrence["period_end"]
        assert validated_periods[-1] == (
            occurrence["period_start"],
            occurrence["period_end"],
        )


def test_회사flow_예약회차의_미지정_scope는_생성을_막는다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"실행 누락 범위 {uuid4()}")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = _template_with_scope(u, company["id"], runtime, ids["alice"])
        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        defaults = _defaults(company["id"], template)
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
        u.change(
            "schedule_occurrences",
            {"id": occurrence["id"]},
            settings_snapshot={**occurrence["settings_snapshot"], "scope_values": {}},
        )

        workflow_service.activate_occurrences(
            u, runtime, lambda *_: False, lambda *_: None, lambda *_: None
        )

        assert u.get("schedule_occurrences", occurrence["id"])["status"] == "queued"
        assert not u.one("workflows", occurrence_id=occurrence["id"])


def test_회사flow_none_예약은_계산계획_생략과_빈_scope를_허용한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"계획 생략 예약 {uuid4()}")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = _register_template(u, company["id"], "none", runtime, ids["alice"])[
            "template"
        ]
        schema = dict(template["schema"])
        schema.pop("calculation_plan")
        u.change("report_templates", {"id": template["id"]}, schema=schema)

        due = (u.timestamp + timedelta(minutes=5)).replace(second=0, microsecond=0)
        defaults = _defaults(company["id"], template)
        defaults["scope_values"] = {}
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

        workflow_service.activate_occurrences(
            u, runtime, lambda *_: False, lambda *_: None, lambda *_: None
        )

        assert u.get("schedule_occurrences", occurrence["id"])["status"] == "started"
        workflow = u.one("workflows", occurrence_id=occurrence["id"])
        assert workflow
        run = u.one("workflow_runs", workflow_id=workflow["id"])
        assert run
        assert run["scope_values"] == {}
        assert run["period_start"] == occurrence["period_start"]
        assert run["period_end"] == occurrence["period_end"]
