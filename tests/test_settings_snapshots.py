"""User settings remain isolated and are frozen into new workflow runs."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.report import service as report_service
from app.modules.report.native_flow import RENDERER_KEY
from app.modules.settings import service as settings_service
from app.modules.workflow import service as workflow_service
from app.platform.database.store import UnitOfWork

pytest_plugins = ("tests.test_company_workflows",)


def _personal_run(u, runtime, owner_id):
    settings_service.initialize(u, owner_id)
    template = u.add(
        "report_templates",
        template_key=f"settings-snapshot-{uuid4()}",
        schema={"title": "시간대 설정 시험", "sections": ["summary"]},
        version=1,
        enabled=True,
    )
    return workflow_service.start(
        u,
        owner_id,
        {
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["direct"],
        },
        {},
        {},
        runtime,
    )["run"]


def test_실행_시작_후_시간대_변경은_새_실행에만_적용된다(company_case):
    _, ids, runtime = company_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = _personal_run(u, runtime, ids["alice"])
        assert run["settings_snapshot"]["timezone"] == "Asia/Seoul"

        updated = settings_service.update_settings(
            u,
            ids["alice"],
            {"expected_settings_version": 1, "timezone": "America/Los_Angeles"},
            {},
            {},
            runtime,
        )
        assert updated["timezone"] == "America/Los_Angeles"
        assert (
            u.get("workflow_runs", run["id"])["settings_snapshot"]["timezone"]
            == "Asia/Seoul"
        )


def test_생성은_고정된_시간대를_사용하고_레거시_실행은_기존_시간대를_유지한다(
    company_case, monkeypatch
):
    _, ids, runtime = company_case
    observed_zones = []

    class GenerationObserved(Exception):
        pass

    def capture_zone(*_, zone, **__):
        observed_zones.append(zone.key)
        raise GenerationObserved

    monkeypatch.setattr(report_service, "document_facts", capture_zone)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = _personal_run(u, runtime, ids["alice"])
        run_id = run["id"]
        u.change("workflow_runs", {"id": run_id}, status="generating")
        u.change(
            "user_settings",
            {"user_id": ids["alice"]},
            timezone="America/Los_Angeles",
            settings_version=2,
        )
        job = {"id": str(uuid4()), "run_id": run_id, "created_at": u.timestamp}
        template = {
            "definition_format": "flow_v2",
            "calculation_plan": {"mode": "none"},
            "render_spec": {"renderer_key": RENDERER_KEY},
        }
        prepared = {
            "sources": [],
            "template": template,
            "template_definition": {},
            "snapshot": {},
        }

    with pytest.raises(GenerationObserved):
        with runtime.engine.begin() as connection:
            report_service.generate_job(
                UnitOfWork(connection), job, runtime, {}, prepared
            )
    assert observed_zones == ["Asia/Seoul"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "workflow_runs",
            {"id": run_id},
            settings_snapshot={"input_modes": ["direct"], "source_ids": []},
        )
    with pytest.raises(GenerationObserved):
        with runtime.engine.begin() as connection:
            report_service.generate_job(
                UnitOfWork(connection), job, runtime, {}, prepared
            )
    assert observed_zones == ["Asia/Seoul", "America/Los_Angeles"]


def test_예약실행은_발생시점의_IANA_시간대를_스냅샷한다(company_case):
    _, ids, runtime = company_case
    fixed = datetime(2026, 1, 1, 8, tzinfo=timezone.utc)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.timestamp = fixed
        settings_service.initialize(u, ids["alice"])
        template = u.add(
            "report_templates",
            template_key=f"settings-schedule-{uuid4()}",
            schema={"title": "예약 시간대 시험", "sections": ["summary"]},
            version=1,
            enabled=True,
        )
        schedule = workflow_service.create_schedule(
            u,
            ids["alice"],
            {
                "frequency": "daily",
                "timezone": "Pacific/Honolulu",
                "period_rule": {},
                "enabled": True,
                "local_time": "09:00",
                "defaults": {
                    "template_id": template["id"],
                    "input_modes": ["direct"],
                    "input_source_ids": [],
                },
            },
            {},
            {},
            runtime,
        )
        u.timestamp = fixed + timedelta(days=1, hours=2)
        workflow_service.register_occurrences(
            u, owner_id=ids["alice"], schedule_id=schedule["id"]
        )
        workflow_service.activate_occurrences(
            u,
            runtime,
            lambda *_: False,
            lambda *_: None,
            lambda *_: None,
        )
        [run] = u.rows("workflow_runs", owner_id=ids["alice"])
        assert run["settings_snapshot"]["timezone"] == "Pacific/Honolulu"


def test_설정버전충돌은_다른_계정에_영향을_주지_않는다(company_case):
    _, ids, runtime = company_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        settings_service.initialize(u, ids["alice"])
        settings_service.initialize(u, ids["bob"])
        settings_service.update_settings(
            u,
            ids["alice"],
            {"expected_settings_version": 1, "deletion_default": "source_only"},
            {},
            {},
            runtime,
        )
        with pytest.raises(AppError) as stale:
            settings_service.update_settings(
                u,
                ids["alice"],
                {"expected_settings_version": 1, "timezone": "Asia/Tokyo"},
                {},
                {},
                runtime,
            )
        assert stale.value.info["code"] == "SETTINGS_VERSION_CONFLICT"
        with pytest.raises(AppError) as invalid_timezone:
            settings_service.update_settings(
                u,
                ids["alice"],
                {"expected_settings_version": 2, "timezone": "Not/AZone"},
                {},
                {},
                runtime,
            )
        assert invalid_timezone.value.info["code"] == "VALIDATION_ERROR"
        assert u.one("user_settings", user_id=ids["alice"])["deletion_default"] == (
            "source_only"
        )
        assert u.one("user_settings", user_id=ids["alice"])["timezone"] == "Asia/Seoul"
        assert u.one("user_settings", user_id=ids["bob"])["settings_version"] == 1
        assert u.one("user_settings", user_id=ids["bob"])["deletion_default"] == "ask"
