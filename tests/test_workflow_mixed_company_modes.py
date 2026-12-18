"""Q5 workflow input-mode snapshots and role mappings."""

from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.workflow import automatic_role_mappings_for_source
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork

pytest_plugins = ["tests.test_input_readiness"]


def _add_role_to_seed_template(u: UnitOfWork, template_id: str) -> dict:
    template = u.get("report_templates", template_id)
    schema = {
        **template["schema"],
        "calculation_plan": {
            "mode": "declarative",
            "input_roles": [
                {"id": "ledger", "required": True},
                {"id": "payroll", "required": True},
            ],
        },
    }
    u.change("report_templates", {"id": template_id}, schema=schema)
    return u.get("report_templates", template_id)


def test_자동수집_역할매핑은_검증후_실행설정에_고정된다(collection_case):
    case = collection_case
    actor = case["ids"]["author"]
    app = case["runtime"]
    app.command_key = f"q5-role-mapping-{uuid4()}"

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        workflow.end_run(u, actor, {}, {"run_id": case["run"]["id"]}, {}, app)
        template = _add_role_to_seed_template(u, case["ids"]["template"])
        mappings = [
            {
                "role_id": "ledger",
                "source_ids": [case["drive_source"]["id"]],
                "title_query": "ledger",
            }
        ]

        created = workflow.start(
            u,
            actor,
            {
                "template_id": template["id"],
                "input_modes": ["automatic", "direct"],
                "source_ids": [
                    case["drive_source"]["id"],
                    case["pc_source"]["id"],
                ],
                "role_mappings": mappings,
            },
            {},
            {},
            app,
        )

        assert created["run"]["settings_snapshot"]["role_mappings"] == mappings
        assert (
            automatic_role_mappings_for_source(
                created["run"], case["drive_source"]["id"]
            )
            == mappings
        )


def test_하나의_출처를_서로다른_역할에_매핑할수_있다(collection_case):
    case = collection_case
    actor = case["ids"]["author"]
    app = case["runtime"]
    app.command_key = f"q5-shared-role-source-{uuid4()}"

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        workflow.end_run(u, actor, {}, {"run_id": case["run"]["id"]}, {}, app)
        template = _add_role_to_seed_template(u, case["ids"]["template"])
        source_id = case["drive_source"]["id"]
        mappings = [
            {"role_id": role_id, "source_ids": [source_id], "title_query": role_id}
            for role_id in ("ledger", "payroll")
        ]

        created = workflow.start(
            u,
            actor,
            {
                "template_id": template["id"],
                "input_modes": ["automatic", "direct"],
                "source_ids": [source_id],
                "role_mappings": mappings,
            },
            {},
            {},
            app,
        )

        assert created["run"]["settings_snapshot"]["role_mappings"] == mappings
        assert automatic_role_mappings_for_source(created["run"], source_id) == mappings


def test_예약_역할매핑은_검증후_기본설정에_고정된다(collection_case):
    case = collection_case
    actor = case["ids"]["author"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        _add_role_to_seed_template(u, case["ids"]["template"])
        mappings = [
            {
                "role_id": "ledger",
                "source_ids": [case["drive_source"]["id"]],
                "title_query": "ledger",
            }
        ]
        values = workflow.schedule_values(
            u,
            actor,
            {
                "frequency": "daily",
                "timezone": "Asia/Seoul",
                "period_rule": "last_7_days",
                "enabled": True,
                "local_time": "09:00",
                "defaults": {
                    "template_id": case["ids"]["template"],
                    "input_modes": ["automatic"],
                    "input_source_ids": [case["drive_source"]["id"]],
                    "role_mappings": mappings,
                },
            },
        )

        assert values["settings_ref"]["role_mappings"] == mappings


@pytest.mark.parametrize(
    "mapping_update",
    [
        {"role_id": "unknown"},
        {"source_ids": ["not-selected"]},
        {"title_query": "x" * 201},
    ],
    ids=["역할없음", "선택하지않은출처", "검색어길이초과"],
)
def test_잘못된_자동수집_역할매핑은_실행을_만들지_않는다(
    collection_case, mapping_update
):
    case = collection_case
    actor = case["ids"]["author"]
    app = case["runtime"]
    app.command_key = f"q5-invalid-role-mapping-{uuid4()}"

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        workflow.end_run(u, actor, {}, {"run_id": case["run"]["id"]}, {}, app)
        template = _add_role_to_seed_template(u, case["ids"]["template"])
        mapping = {
            "role_id": "ledger",
            "source_ids": [case["drive_source"]["id"]],
            "title_query": "ledger",
            **mapping_update,
        }
        existing_workflows = len(u.rows("workflows"))

        with pytest.raises(AppError) as error:
            workflow.start(
                u,
                actor,
                {
                    "template_id": template["id"],
                    "input_modes": ["automatic", "direct"],
                    "source_ids": [case["drive_source"]["id"]],
                    "role_mappings": [mapping],
                },
                {},
                {},
                app,
            )

        assert error.value.status == 422
        assert len(u.rows("workflows")) == existing_workflows
