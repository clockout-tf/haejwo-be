"""삭제된 운영 대상의 식별자가 감사에 다시 저장되지 않는지 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.modules.lifecycle.purge import withdraw
from app.modules.lifecycle.team_purge import process_due
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error
from tests.test_service_ops_api import _login

pytest_plugins = ["tests.test_service_ops_api"]


@pytest.mark.parametrize("kind", ["team", "user"])
def test_존재하지_않는_운영_대상은_거부_감사에_식별자를_남기지_않는다(ops_case, kind):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    deleted_id = str(uuid4())
    if kind == "team":
        response = client.get(f"/api/v1/ops/teams/{deleted_id}/members")
        action = "members_read"
    else:
        response = client.get(
            f"/api/v1/ops/users/{deleted_id}/ai-usage"
            "?period_start=2026-11-01T00:00:00Z&period_end=2026-11-02T00:00:00Z"
        )
        action = "usage_read"
    assert response.status_code == 404
    with runtime.engine.begin() as connection:
        events = UnitOfWork(connection).rows(
            "service_operator_audit_events", action=action, outcome="denied", live=False
        )
    assert len(events) == 1
    assert events[0]["target_kind"] is None
    assert events[0]["target_id"] is None


@pytest.mark.parametrize("kind", ["team", "user"])
@pytest.mark.parametrize("actor", ["operator", "outsider"])
def test_대상_삭제와_거부_감사가_경합해도_삭제된_식별자를_남기지_않는다(
    ops_case, kind, actor
):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions[actor])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        if kind == "team":
            team = u.add(
                "organizations",
                name="삭제 경합 대상",
                revision=1,
                retired_at=u.timestamp - timedelta(days=1),
                purge_due_at=u.timestamp - timedelta(seconds=1),
            )
            target_id = team["id"]
            u.add(
                "team_purge_tasks",
                org_id=target_id,
                status="pending",
                purge_due_at=team["purge_due_at"],
                lease_epoch=0,
                attempt_count=0,
                expires_at=None,
            )
        else:
            target_id = ids["one"]

    def delete_target():
        if kind == "team":
            process_due(SimpleNamespace(engine=runtime.engine))
        else:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                u.change("users", {"id": target_id}, status="withdrawing")
                withdraw(u, None, target_id)

    deletion_locked, audit_attempt = Event(), Event()
    table = "organizations" if kind == "team" else "users"

    def hold_team_lock(conn, cursor, statement, parameters, context, executemany):
        if (
            f"FROM {table}" in statement
            and "FOR UPDATE" in statement
            and target_id in str(parameters)
        ):
            deletion_locked.set()
            assert audit_attempt.wait(10), (
                "거부 감사가 대상 잠금을 요청하지 않았습니다."
            )

    def observe_audit_lock(conn, cursor, statement, parameters, context, executemany):
        if (
            f"FROM {table}" in statement
            and "FOR UPDATE" in statement
            and target_id in str(parameters)
        ):
            audit_attempt.set()

    sa.event.listen(runtime.engine, "after_cursor_execute", hold_team_lock)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            deletion = pool.submit(delete_target)
            assert deletion_locked.wait(10)
            sa.event.listen(runtime.engine, "before_cursor_execute", observe_audit_lock)
            path = (
                f"/api/v1/ops/teams/{target_id}/members"
                if kind == "team"
                else f"/api/v1/ops/users/{target_id}/ai-usage"
                "?period_start=2026-11-01T00:00:00Z&period_end=2026-11-02T00:00:00Z"
            )
            response = pool.submit(client.get, path)
            assert audit_attempt.wait(10)
            denied = response.result(timeout=20)
            if actor == "outsider":
                assert_error(denied, 403, "ACCESS_DENIED")
            else:
                assert_error(denied, 404, "RESOURCE_NOT_FOUND")
            deletion.result(timeout=20)
    finally:
        sa.event.remove(runtime.engine, "after_cursor_execute", hold_team_lock)
        if sa.event.contains(
            runtime.engine, "before_cursor_execute", observe_audit_lock
        ):
            sa.event.remove(runtime.engine, "before_cursor_execute", observe_audit_lock)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one(table, id=target_id, live=False) is None
        action = "members_read" if kind == "team" else "usage_read"
        events = u.rows("service_operator_audit_events", action=action, live=False)
        assert len(events) == 1
        assert events[0]["target_kind"] is None
        assert events[0]["target_id"] is None
