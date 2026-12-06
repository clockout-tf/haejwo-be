"""알림 설정 재전송 시 검토자 배정 권한을 다시 확인한다."""

from datetime import timedelta
from uuid import uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.bootstrap import Runtime
from app.core.config import Config
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.settings.service import initialize
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error


def test_검토자_알림설정_재전송은_현재_배정권한을_다시_확인한다(
    postgres_database_url, tmp_path
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    owner_id, reviewer_id, workflow_id = (str(uuid4()) for _ in range(3))
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        owner = u.add(
            "users",
            id=owner_id,
            google_sub=f"preference-owner-{owner_id}",
            email=f"{owner_id}@example.test",
            display_name="업무 소유자",
            status="active",
            state_version=0,
        )
        reviewer = u.add(
            "users",
            id=reviewer_id,
            google_sub=f"preference-reviewer-{reviewer_id}",
            email=f"{reviewer_id}@example.test",
            display_name="배정 검토자",
            status="active",
            state_version=0,
        )
        initialize(u, owner["id"])
        initialize(u, reviewer["id"])
        u.add(
            "workflows",
            id=workflow_id,
            owner_id=owner["id"],
            start_key=f"preference-{workflow_id}",
        )
        u.add(
            "review_assignments",
            workflow_id=workflow_id,
            reviewer_id=reviewer["id"],
            assigned_by=owner["id"],
            assigned_at=u.timestamp,
        )
        assert not u.rows(
            "requests", workflow_id=workflow_id, target_user_id=reviewer_id
        )
        session = issue_session(u, reviewer["id"])

    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
        document_index_backend="memory",
        storage_dir=tmp_path / "storage",
        session_secret="preference-replay-test-secret",
        origin="http://testserver",
    )
    runtime = Runtime(config)
    app = create_app(config)
    app.state.runtime = runtime
    path = f"/api/v1/workflows/{workflow_id}/notification-preferences"
    headers = {
        "Origin": config.origin,
        "X-CSRF-Token": csrf(config.session_secret, session),
        "Idempotency-Key": str(uuid4()),
    }
    body = {"interval_min": 15}

    try:
        with TestClient(app) as client:
            client.cookies.set("haejwo_session", session)
            first = client.patch(path, json=body, headers=headers)
            assert first.status_code == 200
            assert first.json()["data"]["interval_min"] == 15

            replay_while_assigned = client.patch(path, json=body, headers=headers)
            assert replay_while_assigned.status_code == 200
            assert replay_while_assigned.json()["data"] == first.json()["data"]

            reset_headers = {**headers, "Idempotency-Key": str(uuid4())}
            reset = client.patch(
                path, json={"interval_min": None}, headers=reset_headers
            )
            assert reset.status_code == 200
            assert reset.json()["data"]["interval_min"] is None
            assert (
                reset.json()["data"]["effective_interval_min"]
                == reset.json()["data"]["default_interval_min"]
            )

            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                u.change(
                    "command_keys",
                    {
                        "user_id": reviewer_id,
                        "scope": "updateWorkflowNotificationPreference",
                        "key": headers["Idempotency-Key"],
                    },
                    expires_at=u.timestamp - timedelta(seconds=1),
                )
            body = {"interval_min": 25}
            renewed = client.patch(path, json=body, headers=headers)
            assert renewed.status_code == 200
            assert renewed.json()["data"]["interval_min"] == 25

            with runtime.engine.begin() as connection:
                UnitOfWork(connection).remove(
                    "review_assignments",
                    workflow_id=workflow_id,
                    reviewer_id=reviewer_id,
                )

            replay_after_revocation = client.patch(path, json=body, headers=headers)
            assert_error(replay_after_revocation, 404, "RESOURCE_NOT_FOUND")
    finally:
        runtime.engine.dispose()
        engine.dispose()
