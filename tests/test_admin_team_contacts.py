"""관리하는 독립 팀의 활성 계정에 한해서만 이메일을 전달한다."""

from unittest.mock import Mock

import pytest

from app.core.exceptions import AppError
from app.modules.settings.service import admin_list_team_members


def test_admin_contacts_are_limited_to_active_team_members():
    store = Mock()
    store.rows.return_value = [{"user_id": "active"}, {"user_id": "deleted"}]

    def lookup(table, **where):
        if table == "users":
            assert where["status"] == "active"
            if where["id"] == "active":
                return {"display_name": "테스트", "email": "member@example.test"}
            return None
        return (
            {"id": "team"}
            if table == "organizations"
            else {"all_alerts_excluded": False}
        )

    store.one.side_effect = lookup
    result = admin_list_team_members(store, "admin", {}, {"org_id": "team"}, {}, None)
    store.rows.assert_called_once_with("org_memberships", org_id="team", active=True)
    assert [item["email"] for item in result["items"]] == ["member@example.test"]


def test_non_admin_cannot_read_team_contacts():
    store = Mock()
    store.one.side_effect = [{"id": "team"}, None]
    with pytest.raises(AppError):
        admin_list_team_members(store, "other", {}, {"org_id": "team"}, {}, None)
    store.rows.assert_not_called()
