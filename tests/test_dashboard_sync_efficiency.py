"""Sync retains its work state without constructing unused template responses."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.use_cases import dashboard_flow


@pytest.mark.parametrize("active", [False, True])
def test_sync_matches_dashboard_work_state_without_loading_templates(
    monkeypatch, active
):
    actor = "actor-1"
    uow = SimpleNamespace(timestamp=datetime(2025, 1, 1, tzinfo=UTC))
    calls = []

    def active_slot(u, user):
        assert u is uow and user == actor
        return {"run_id": "run-1"} if active else None

    def get_run(u, run_id):
        assert u is uow and run_id == "run-1"
        return {"id": run_id}

    def run_dto(u, run, *, actor):
        assert u is uow and actor == "actor-1"
        return {"id": run["id"], "visible_to": actor}

    def reminders(u, user):
        assert u is uow and user == actor
        return [{"id": "request-1"}]

    def reviews(u, user):
        assert u is uow and user == actor
        return [{"id": "review-1"}]

    def settings(u, user):
        assert u is uow and user == actor
        calls.append("settings")
        return {"defaults": {"template_id": None}}

    def templates(*args, **kwargs):
        calls.append("templates")
        return [{"id": "template-1"}]

    def commands(u, user):
        assert u is uow and user == actor
        return [{"id": "command-1"}]

    monkeypatch.setattr(dashboard_flow.workflow, "active_slot_for_owner", active_slot)
    monkeypatch.setattr(dashboard_flow.workflow, "run_if_exists", get_run)
    monkeypatch.setattr(dashboard_flow, "run_dto", run_dto)
    monkeypatch.setattr(dashboard_flow.reminder, "open_requests_for_user", reminders)
    monkeypatch.setattr(dashboard_flow.review, "pending_reviews_for_user", reviews)
    monkeypatch.setattr(dashboard_flow.settings, "settings", settings)
    monkeypatch.setattr(dashboard_flow.settings, "enabled_templates", templates)
    monkeypatch.setattr(dashboard_flow.workflow, "pending_commands", commands)
    monkeypatch.setattr(
        dashboard_flow.auth,
        "user_by_id",
        lambda u, user: (
            {"state_version": 7}
            if u is uow and user == actor
            else pytest.fail("wrong actor")
        ),
    )

    dashboard = dashboard_flow.dashboard(uow, actor)
    assert calls == ["settings", "templates"]
    calls.clear()
    result = dashboard_flow.sync(uow, actor)
    assert calls == ["settings"]
    assert result == {
        "state_version": 7,
        "server_time": uow.timestamp,
        "active_run": dashboard["active_run"],
        "requests": dashboard["checklist"],
        "review_pending": dashboard["review_pending"],
        "pending_pc_commands": [{"id": "command-1"}],
    }
