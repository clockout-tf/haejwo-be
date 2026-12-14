"""Verify registered template, edit and schedule scope is persisted."""

import sqlalchemy as sa

from app.core.contracts import digest
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from tests.test_poc_company import company_case
from tests.test_poc_company_delivery import _approve, _company_form, _connect
from tests.test_poc_company_registration import _change_member, _data

__all__ = ["company_case"]


def test_일정과_백업의_소유_종류는_물리_NOT_NULL이다(postgres_database_url):
    engine = create_engine(postgres_database_url)
    try:
        metadata.create_all(engine)
        inspector = sa.inspect(engine)
        for name in ("schedules", "backup_packages"):
            owner = next(
                column
                for column in inspector.get_columns(name)
                if column["name"] == "owner_kind"
            )
            assert owner["nullable"] is False, name
    finally:
        engine.dispose()


def test_실제_회사_양식과_편집_일정의_계약_메타데이터를_고정한다(company_case):
    request, users, runtime = company_case
    company = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": users["alice"],
                "name": "회사 메타데이터",
                "quota_bytes": 5_000_000,
            },
        ),
        201,
    )["id"]
    _change_member(request, users, company, "bob", revision=1, admin=True)
    template_id, definition = _company_form(request, runtime, company)
    _connect(runtime, users["alice"])
    _approve(company_case, company, template_id, definition, ["recipient@example.test"])
    with runtime.engine.begin() as connection:
        native = UnitOfWork(connection).add(
            "report_templates",
            template_key="schedule-persist-scope",
            version=1,
            schema={"title": "회사 예약 시험"},
            enabled=True,
        )
    context = {"kind": "company", "company_id": company, "org_id": None}
    schedule = _data(
        request(
            "alice",
            "POST",
            "/schedules",
            json={
                "frequency": "daily",
                "local_time": "08:00",
                "timezone": "UTC",
                "period_rule": {},
                "enabled": True,
                "defaults": {
                    "work_context": context,
                    "template_id": native["id"],
                    "input_modes": ["direct"],
                    "input_source_ids": [],
                    "output_source_ids": [],
                    "recipients": [],
                },
            },
        ),
        201,
    )
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        template = store.get("report_templates", template_id)
        assert (
            template["owner_kind"],
            template["definition_format"],
            template["catalog_visibility"],
            template["definition_digest"],
        ) == ("company", "flow_v2", "template_only", digest(template["schema"]))
        edit = store.one("edit_sessions", user_id=users["alice"])
        run = store.get("workflow_runs", edit["run_id"])
        assert edit["assignment_epoch"] == run["assignment_epoch"]
        assert (
            edit["authz_revision"] == store.get("companies", company)["authz_revision"]
        )
        pinned = store.get("schedules", schedule["id"])
        assert (
            pinned["work_context"] == context
            and pinned["completion_policy"] == "independent_review"
        )
        assert pinned["scope_values"] is None
