"""공식 템플릿 응답에는 확인된 계산 모드만 포함한다."""

import pytest

from app.core.contracts import SCHEMAS, validate
from app.modules.settings.service import _template_response


def _flow_v2_template_row(calculation_plan: object | None) -> dict:
    schema = {
        "definition_format": "flow_v2",
        "catalog_visibility": "official",
        "owner": None,
        "title": "계산 모드 계약",
        "authored_schema": {},
        "fields": [],
        "document_spec": {},
        "scope_schema": {},
    }
    if calculation_plan is not None:
        schema["calculation_plan"] = calculation_plan
    return {
        "id": "00000000-0000-4000-8000-000000000001",
        "template_key": "calculation-mode-contract",
        "version": 1,
        "schema": schema,
    }


@pytest.mark.parametrize("mode", ["none", "declarative", "domain"])
def test_flow_v2_템플릿_응답은_계산모드를_반환하고_계약을_충족한다(
    mode: str,
) -> None:
    response = _template_response(_flow_v2_template_row({"mode": mode}))

    assert response["calculation_mode"] == mode
    validate(
        SCHEMAS["Template"]["properties"]["calculation_mode"],
        response["calculation_mode"],
    )


@pytest.mark.parametrize(
    "calculation_plan",
    [None, {}, {"mode": "unsupported"}, []],
)
def test_미확정_계산모드는_템플릿_응답에서_추론하지_않는다(
    calculation_plan: object | None,
) -> None:
    response = _template_response(_flow_v2_template_row(calculation_plan))

    assert "calculation_mode" not in response
