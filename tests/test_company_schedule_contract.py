"""예약은 명시된 계산 모드와 유효한 역할별 자동 출처만 고정한다."""

from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.settings.service import _template_response
from app.modules.workflow.service import (
    _company_schedule_input_is_valid,
    _role_mappings_for_run,
    _validate_flow_schedule_scope,
)
from app.use_cases import input_flow


def _template(mode: str | None) -> dict:
    plan = {} if mode is None else {"mode": mode}
    return {
        "schema": {
            "definition_format": "flow_v2",
            "calculation_plan": plan,
        }
    }


def _mapping(role_id: str, source_ids: list[str]) -> dict:
    return {"role_id": role_id, "source_ids": source_ids, "title_query": ""}


def test_template_response_omits_unknown_calculation_mode():
    schema = {
        "title": "모드 계약 테스트",
        "definition_format": "flow_v2",
        "catalog_visibility": "official",
        "owner": {},
        "authored_schema": {},
        "fields": [],
        "document_spec": {},
        "scope_schema": {"type": "object", "properties": {}},
    }
    row = {
        "id": str(uuid4()),
        "template_key": "mode-contract",
        "version": 1,
        "schema": schema,
    }

    unknown = _template_response(row)
    known = _template_response(
        {**row, "schema": {**schema, "calculation_plan": {"mode": "none"}}}
    )

    assert "calculation_mode" not in unknown
    assert known["calculation_mode"] == "none"


def test_unknown_mode_run_never_reports_input_ready(monkeypatch):
    run = {
        "id": "run",
        "owner_id": "actor",
        "assignee_user_id": "actor",
        "template_id": "template",
        "settings_snapshot": {"input_modes": ["direct"]},
    }
    monkeypatch.setattr(input_flow, "_plan", lambda _u, _run: {"mode": None})
    monkeypatch.setattr(input_flow.document, "inputs_for_run", lambda _u, _id: [])
    monkeypatch.setattr(
        input_flow.workflow,
        "run_dto",
        lambda _u, _run, **kwargs: kwargs,
    )

    result = input_flow.run_dto(object(), run, actor="actor")

    assert result["input_ready"] is False


def test_개인_flow_v2_기존양식은_계산계획누락시_none_호환을_유지한다():
    schema = {"definition_format": "flow_v2"}

    assert input_flow._plan_from_schema(schema) == {"mode": "none"}
    assert input_flow._plan_from_schema(schema, fail_closed=True) == {"mode": None}


@pytest.mark.parametrize("mode", [None, "none", "declarative"])
def test_direct_company_schedule_requires_explicit_supported_mode(mode: str | None):
    template = _template(mode)
    defaults = {
        "input_modes": ["direct"],
        "input_source_ids": [],
        "role_mappings": [],
    }

    result = _company_schedule_input_is_valid(None, "actor", defaults, template)

    assert result is (mode in {"none", "declarative"})


@pytest.mark.parametrize("plan", [None, {}, {"mode": "future"}])
def test_scope_validation_rejects_missing_or_unknown_mode(plan):
    template = {
        "schema": {
            "scope_schema": {"type": "object", "properties": {}},
            **({} if plan is None else {"calculation_plan": plan}),
        }
    }

    with pytest.raises(AppError) as error:
        _validate_flow_schedule_scope(template, {}, None, None)

    assert error.value.status == 422
    assert error.value.info["code"] == "INVALID_CONTENT"


def test_schedule_role_mapping_accepts_one_valid_mapping():
    template = {
        "schema": {
            "calculation_plan": {
                "mode": "declarative",
                "input_roles": [{"id": "ledger"}],
            }
        }
    }
    body = {
        "input_modes": ["automatic"],
        "source_ids": ["source-a", "source-b"],
        "role_mappings": [_mapping("ledger", ["source-a", "source-b"])],
    }

    assert _role_mappings_for_run(template, body) == body["role_mappings"]


@pytest.mark.parametrize(
    ("roles", "body"),
    [
        (
            [{"id": "ledger"}],
            {
                "input_modes": ["automatic"],
                "source_ids": ["a", "b"],
                "role_mappings": [_mapping("ledger", ["a"]), _mapping("ledger", ["b"])],
            },
        ),
        (
            [{"id": f"role-{index}"} for index in range(17)],
            {
                "input_modes": ["automatic"],
                "source_ids": [f"source-{index}" for index in range(17)],
                "role_mappings": [
                    _mapping(f"role-{index}", [f"source-{index}"])
                    for index in range(17)
                ],
            },
        ),
        (
            [{"id": "ledger"}],
            {
                "input_modes": ["automatic"],
                "source_ids": [f"source-{index}" for index in range(21)],
                "role_mappings": [
                    _mapping("ledger", [f"source-{index}" for index in range(21)])
                ],
            },
        ),
        (
            [{"id": "ledger"}],
            {
                "input_modes": ["automatic"],
                "source_ids": ["source-a"],
                "role_mappings": [_mapping("ledger", ["source-a", "source-a"])],
            },
        ),
    ],
    ids=["duplicate-role", "mapping-limit", "source-limit", "duplicate-source"],
)
def test_schedule_role_mapping_rejects_duplicate_or_out_of_contract_values(
    roles: list[dict], body: dict
):
    template = {"schema": {"calculation_plan": {"input_roles": roles}}}

    with pytest.raises(AppError) as error:
        _role_mappings_for_run(template, body)

    assert error.value.status == 422
    assert error.value.info["code"] == "INVALID_CONTENT"
