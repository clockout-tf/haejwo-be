"""입력 중복키 재조회도 현재 기밀 정책과 기존 실행 권한을 적용한다."""

import pytest

from app.core.command_replay import replay
from app.core.exceptions import AppError
from app.modules.classification import request_policy_change
from app.platform.database.store import UnitOfWork
from tests.test_input_readiness import _add_valid_input

pytest_plugins = ["tests.test_input_readiness"]


def test_입력_중복키_재조회는_과거결과가아닌_현재_분류를_반환한다(input_case):
    case = input_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        item = _add_valid_input(u, case, case["run"]["id"], "replayed-input")
        actor = case["ids"]["author"]
        version = u.get("document_versions", item["document_version_id"])
        request_policy_change(
            u,
            actor,
            "document",
            version["document_id"],
            {
                "target_classification": "L3",
                "expected_policy_version": 1,
                "reason": "가상 입력 제한 강화",
            },
        )
        result = replay(
            u, actor, "selectInput", {"result_ref": item["id"]}, {}, {}, {}, case["app"]
        )
        assert result["id"] == item["id"]
        assert result["classification"]["effective_classification"] == "L3"
        assert result["classification"]["confirmation_state"] == "confirmed"
        assert not u.rows("resource_grants")
        with pytest.raises(AppError) as error:
            replay(
                u,
                case["ids"]["reviewer"],
                "selectInput",
                {"result_ref": item["id"]},
                {},
                {},
                {},
                case["app"],
            )
        assert error.value.status in {403, 404}
