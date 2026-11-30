"""PostgreSQL race coverage for Drive disconnect during account withdrawal."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import sqlalchemy as sa

from app.core.exceptions import AppError
from app.modules.auth import service as auth_service
from app.modules.lifecycle import deletion
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork


def test_drive_연동해제와_탈퇴확정_경합에서_연동차단_폐기예약_삭제범위를_유지한다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url, hide_parameters=True)
    metadata.create_all(engine)
    # These deletion operations use only database-backed paths; no adapter or
    # PDF renderer is needed for this lifecycle race.
    runtime = object()
    try:
        credentials = {"access_token": "synthetic-test-token"}
        with engine.begin() as conn:
            u = UnitOfWork(conn)
            user = u.add(
                "users",
                google_sub=str(uuid4()),
                email="drive-race@example.test",
                display_name="Drive 경합 사용자",
                status="active",
                state_version=1,
            )
            integration = u.add(
                "integrations",
                user_id=user["id"],
                provider="google",
                account_ref="drive-race-account",
                granted_scopes=["https://www.googleapis.com/auth/drive.readonly"],
                encrypted_credentials=credentials,
                status="active",
                expires_at=None,
            )
            source = u.add(
                "sources",
                user_id=user["id"],
                kind="drive",
                purpose="input",
                integration_id=integration["id"],
                device_id=None,
                locator="drive-folder-race",
                status="active",
            )
            document = u.add(
                "documents",
                owner_id=user["id"],
                source_id=source["id"],
                external_id="drive-document-race",
                title="연동 해제 후에도 남길 문서",
                latest_version_id=None,
                tracked=True,
            )
            preview = deletion.preview(
                u,
                user["id"],
                {
                    "target_kind": "account",
                    "target_id": user["id"],
                    "scope": "account",
                },
                {},
                {},
                runtime,
            )

        # Start both independent transactions together; PostgreSQL arbitrates
        # the user, deletion-task and integration row locks.
        start = Barrier(2)

        def confirm_account():
            try:
                with engine.begin() as conn:
                    pid = conn.execute(sa.text("SELECT pg_backend_pid()")).scalar_one()
                    start.wait(timeout=10)
                    deletion.confirm(
                        UnitOfWork(conn),
                        user["id"],
                        {
                            "confirmed": True,
                            "remember_scope": False,
                            "impact_digest": preview["impact_digest"],
                        },
                        {"deletion_id": preview["id"]},
                        {},
                        runtime,
                    )
                    return pid, "confirmed"
            except AppError as error:
                return pid, error.info["code"]

        def disconnect_drive():
            try:
                with engine.begin() as conn:
                    pid = conn.execute(sa.text("SELECT pg_backend_pid()")).scalar_one()
                    start.wait(timeout=10)
                    deletion.disconnect(
                        UnitOfWork(conn),
                        user["id"],
                        {"delete_collected_data": False},
                        {"integration_id": integration["id"]},
                        {},
                        runtime,
                    )
                    return pid, "disconnected"
            except AppError as error:
                return pid, error.info["code"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            account_future = pool.submit(confirm_account)
            disconnect_future = pool.submit(disconnect_drive)
            account_result = account_future.result(timeout=20)
            disconnect_result = disconnect_future.result(timeout=20)

        assert account_result[0] != disconnect_result[0]
        assert account_result[1] in {"confirmed", "DELETE_IMPACT_CHANGED"}
        assert disconnect_result[1] in {
            "disconnected",
            "DELETE_IMPACT_CHANGED",
            "RESOURCE_NOT_FOUND",
        }

        # AppError escapes engine.begin(), so failed confirmations must leave
        # no partial account withdrawal or connection-only task committed.
        with engine.begin() as conn:
            u = UnitOfWork(conn)
            if account_result[1] != "confirmed":
                assert u.get("users", user["id"])["status"] == "active"
                assert u.get("deletion_tasks", preview["id"])["confirmed_at"] is None
            if disconnect_result[1] != "disconnected":
                assert not [
                    task
                    for task in u.rows(
                        "deletion_tasks", requested_by=user["id"], live=False
                    )
                    if task["scope"] == "connection_only"
                ]

        # A stale account confirmation must be reviewed against a fresh plan;
        # connection-only confirmation must never widen into document deletion.
        if account_result[1] != "confirmed":
            with engine.begin() as conn:
                fresh = deletion.preview(
                    UnitOfWork(conn),
                    user["id"],
                    {
                        "target_kind": "account",
                        "target_id": user["id"],
                        "scope": "account",
                    },
                    {},
                    {},
                    runtime,
                )
            with engine.begin() as conn:
                deletion.confirm(
                    UnitOfWork(conn),
                    user["id"],
                    {
                        "confirmed": True,
                        "remember_scope": False,
                        "impact_digest": fresh["impact_digest"],
                    },
                    {"deletion_id": fresh["id"]},
                    {},
                    runtime,
                )

        with engine.begin() as conn:
            u = UnitOfWork(conn)
            current_user = u.one("users", id=user["id"], live=False)
            assert current_user["status"] == "withdrawing"
            current_integration = u.one(
                "integrations", id=integration["id"], live=False
            )
            assert current_integration["status"] == "disconnected"
            assert current_integration["encrypted_credentials"] == {}
            assert current_integration["granted_scopes"] == []
            current_source = u.one("sources", id=source["id"], live=False)
            assert current_source["status"] == "disconnected"
            try:
                auth_service.integration(u, user["id"], "drive_read")
            except AppError as error:
                assert error.info["code"] == "OAUTH_SCOPE_REQUIRED"
                assert error.status == 403
            else:
                raise AssertionError("해제된 Drive 연동이 다시 조회되었습니다.")

            revocations = u.rows(
                "credential_revocations",
                provider="google",
                status="pending",
                live=False,
            )
            assert len(revocations) == 1
            assert revocations[0]["encrypted_credentials"] == credentials

            connection_tasks = [
                task
                for task in u.rows(
                    "deletion_tasks", requested_by=user["id"], live=False
                )
                if task["scope"] == "connection_only"
            ]
            assert len(connection_tasks) == 1
            connection_items = u.rows(
                "deletion_items", deletion_task_id=connection_tasks[0]["id"]
            )
            assert {
                (item["target_kind"], item["target_id"]) for item in connection_items
            } == {
                ("integration", integration["id"]),
                ("source", source["id"]),
            }
            assert all(item["target_kind"] != "document" for item in connection_items)
            assert u.one("documents", id=document["id"], live=False) is not None
    finally:
        engine.dispose()
