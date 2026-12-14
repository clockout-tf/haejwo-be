"""Run registered assertions against role-specific example data."""

from datetime import datetime
from uuid import UUID

from app.core.exceptions import AppError, require
from app.modules.report.calculations import CalculatedFacts, PreparedInput, calculate
from app.modules.report.flow_body import validate_inline


def check_examples(definition: dict) -> tuple[CalculatedFacts, list[str]]:
    plan = definition["calculation_plan"]
    require(plan["mode"] == "declarative", "INVALID_CONTENT", 422)
    facts_fields = {
        field["field_id"]
        for field in definition["fields"]
        if field["origin"] == "facts"
    }
    require(
        plan["outputs"] and plan["outputs"].keys() == facts_fields,
        "INVALID_CONTENT",
        422,
    )
    preview = None
    names = []
    for case in plan["tests"]:
        require(case["case_id"] not in names, "INVALID_CONTENT", 422)
        data = case["inputs"]
        try:
            start = datetime.fromisoformat(data["period_start"])
            end = datetime.fromisoformat(data["period_end"])
            sources = [
                PreparedInput(
                    role, str(UUID(int=index)), raw["format"], raw["content"].encode()
                )
                for index, (role, raw) in enumerate(sorted(data["sources"].items()), 1)
            ]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise AppError(
                "INVALID_CONTENT",
                422,
                "계산 시험에 기간과 역할별 CSV, JSON 또는 JSONL 원자료를 제공하세요.",
            ) from error
        result = calculate(plan, sources, start, end)
        validate_inline(definition["facts_schema"], result.facts)
        require(case["expected"], "INVALID_CONTENT", 422)
        for field, expected in case["expected"].items():
            actual = result.facts.get(field)
            require(
                isinstance(expected, dict)
                and expected
                and actual
                and expected.keys() <= actual.keys()
                and all(actual[name] == value for name, value in expected.items()),
                "INVALID_CONTENT",
                422,
                f"계산 시험 {case['case_id']}의 {field} 값과 기대 결과가 다릅니다.",
            )
        names.append(case["case_id"])
        if preview is None:
            preview = result
    require(preview is not None, "INVALID_CONTENT", 422)
    return preview, names
