from datetime import datetime
from unittest.mock import Mock

import pytest

from app.core.exceptions import AppError
from app.use_cases import company_flow

START = "2026-11-30T15:00:00Z"
END = "2026-12-01T15:00:00Z"


@pytest.fixture
def list_work(monkeypatch):
    store = Mock()
    authorize = Mock(return_value=({"id": "company"}, None))
    check_team = Mock()
    monkeypatch.setattr(company_flow.companies, "authorize", authorize)
    monkeypatch.setattr(company_flow.companies, "team_for_company", check_team)
    monkeypatch.setattr(
        company_flow, "_work_item", lambda _, row: {"workflow_id": row["id"]}
    )
    store.rows.return_value = [
        {
            "id": identifier,
            "work_context": {"org_id": team},
            "created_at": datetime.fromisoformat(instant),
        }
        for identifier, team, instant in [
            ("1", "a", "2026-11-30T14:59:59Z"),
            ("2", "a", START),
            ("3", "b", START),
            ("4", "a", "2026-12-01T14:59:59Z"),
            ("5", "a", END),
        ]
    ]

    def fetch(**query):
        result = company_flow.list_workflows(
            store, "admin", {}, {"company_id": "company"}, query, None
        )
        authorize.assert_called_with(store, "company", "admin", admin=True)
        store.rows.assert_called_with("workflows", owner_company_id="company")
        if "org_id" in query:
            check_team.assert_called_with(store, "company", query["org_id"])
        return [item["workflow_id"] for item in result["items"]], result["next_cursor"]

    return fetch


def test_period_applies_before_cursor_and_includes_last_seoul_second(list_work):
    query = dict(start_at=START, end_at=END, org_id="a", limit=1)
    assert list_work(**query) == (["2"], "2")
    assert list_work(**query, cursor="2") == (["4"], None)
    assert list_work(start_at=START, end_at=END) == (["2", "3", "4"], None)


def test_omitting_period_preserves_all_dates(list_work):
    assert list_work() == (["1", "2", "3", "4", "5"], None)


@pytest.mark.parametrize(
    "query", [{"start_at": START}, {"end_at": END}, {"start_at": END, "end_at": START}]
)
def test_invalid_period_is_rejected(list_work, query):
    with pytest.raises(AppError, match="VALIDATION_ERROR") as error:
        list_work(**query)
    assert error.value.status == 422
