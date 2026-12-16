import importlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.exceptions import AppError
from app.modules.lifecycle import deletion
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, run_db_transaction


@pytest.fixture
def database(postgres_database_url):
    engine = sa.create_engine(postgres_database_url, hide_parameters=True)
    metadata.create_all(engine)
    yield engine
    engine.dispose()


def add_user(u, *, admin):
    user = u.add(
        "users",
        google_sub=str(uuid4()),
        email=f"{uuid4()}@example.test",
        display_name="테스트 사용자",
        status="active",
        state_version=1,
    )
    org = u.add("organizations", name="테스트 팀")
    u.add(
        "org_memberships",
        org_id=org["id"],
        user_id=user["id"],
        is_admin=admin,
        active=True,
    )
    return user, org


def test_마지막_관리자_탈퇴는_팀별_선택이_필요하다(database):
    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, org = add_user(u, admin=True)
        body = {"target_kind": "account", "target_id": user["id"], "scope": "account"}
        preview = deletion.preview(u, user["id"], body, {}, {}, None)
        with pytest.raises(AppError) as error:
            deletion.confirm(
                u,
                user["id"],
                {
                    "confirmed": True,
                    "remember_scope": False,
                    "impact_digest": preview["impact_digest"],
                },
                {"deletion_id": preview["id"]},
                {},
                None,
            )
        assert error.value.status == 409
        assert u.get("users", user["id"])["status"] == "active"
        assert u.get("organizations", org["id"])["retired_at"] is None


def test_기한이_된_팀_삭제는_다른_구성원_계정을_보존한다(database):
    from app.modules.lifecycle.team_purge import process_due

    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, org = add_user(u, admin=True)
        other, _ = add_user(u, admin=False)
        u.add(
            "org_memberships",
            org_id=org["id"],
            user_id=other["id"],
            active=True,
            is_admin=False,
        )
        private_document = u.add(
            "documents",
            owner_id=other["id"],
            source_id=None,
            external_id=None,
            title="독립 소유 문서",
            latest_version_id=None,
            tracked=False,
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )
        dictionary = u.add("dictionaries", org_id=org["id"], scope="team")
        version = u.add(
            "dictionary_versions",
            dictionary_id=dictionary["id"],
            version_no=1,
            entries=["용어"],
            created_by=other["id"],
            active=True,
        )
        u.change(
            "dictionaries", {"id": dictionary["id"]}, active_version_id=version["id"]
        )
        workflow = u.add("workflows", owner_id=other["id"], start_key=str(uuid4()))
        run = u.add(
            "workflow_runs",
            workflow_id=workflow["id"],
            owner_id=other["id"],
            kind="initial",
            status="active",
            settings_snapshot={},
            period_start=u.timestamp,
            period_end=u.timestamp + timedelta(days=1),
            state_version=1,
        )
        recording = u.add(
            "recordings",
            run_id=run["id"],
            owner_id=other["id"],
            mode="live",
            codec="wav",
            container="wav",
            status="done",
            duration_ms=1,
            missing_ranges=[],
        )
        transcript = u.add(
            "transcripts",
            recording_id=recording["id"],
            dictionary_version_id=version["id"],
            status="completed",
            model_id="test",
            raw_text="보존할 개인 전사",
            corrected_text="보존할 개인 전사",
            codec_info={},
        )
        preview = deletion.preview(
            u,
            user["id"],
            {"target_kind": "account", "target_id": user["id"], "scope": "account"},
            {},
            {},
            None,
        )
        deletion.confirm(
            u,
            user["id"],
            {
                "confirmed": True,
                "remember_scope": False,
                "impact_digest": preview["impact_digest"],
                "team_dispositions": [
                    {
                        "org_id": org["id"],
                        "expected_revision": 1,
                        "backup_choice": "skip",
                        "retention": "delete_now",
                    }
                ],
            },
            {"deletion_id": preview["id"]},
            {},
            None,
        )

    process_due(SimpleNamespace(engine=database))

    with database.begin() as conn:
        u = UnitOfWork(conn)
        assert u.one("organizations", id=org["id"]) is None
        assert u.get("users", other["id"])["status"] == "active"
        assert u.get("documents", private_document["id"])["title"] == "독립 소유 문서"
        retained = u.get("transcripts", transcript["id"])
        assert retained["raw_text"] == "보존할 개인 전사"
        assert retained["dictionary_version_id"] is None
        assert u.one("dictionaries", id=dictionary["id"]) is None
        task = u.one("team_purge_tasks", org_id=org["id"], live=False)
        assert task["status"] == "succeeded"
        assert task["expires_at"] == task["completed_at"] + timedelta(days=180)


def test_팀_삭제가_실패하면_차단을_유지하고_다시_처리한다(database):
    from app.modules.lifecycle.team_purge import process_due

    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, org = add_user(u, admin=True)
        preview = deletion.preview(
            u,
            user["id"],
            {"target_kind": "account", "target_id": user["id"], "scope": "account"},
            {},
            {},
            None,
        )
        deletion.confirm(
            u,
            user["id"],
            {
                "confirmed": True,
                "remember_scope": False,
                "impact_digest": preview["impact_digest"],
                "team_dispositions": [
                    {
                        "org_id": org["id"],
                        "expected_revision": 1,
                        "backup_choice": "skip",
                        "retention": "delete_now",
                    }
                ],
            },
            {"deletion_id": preview["id"]},
            {},
            None,
        )
        u.change(
            "organizations",
            {"id": org["id"]},
            purge_due_at=u.timestamp + timedelta(days=1),
        )
    process_due(SimpleNamespace(engine=database))
    with database.begin() as conn:
        u = UnitOfWork(conn)
        task = u.one("team_purge_tasks", org_id=org["id"], live=False)
        assert task["status"] == "failed"
        assert u.get("organizations", org["id"])["retired_at"] is not None
        assert not u.rows("org_memberships", org_id=org["id"], active=True)
        events = u.rows("minimum_audit_events", live=False)
        assert len(events) == 1
        assert events[0]["event_type"] == "team_purge"
        assert events[0]["outcome"] == "failed"
        assert events[0]["expires_at"] == events[0]["occurred_at"] + timedelta(days=180)
        assert set(events[0]) == {
            "id",
            "event_type",
            "outcome",
            "occurred_at",
            "expires_at",
        }
        u.change("organizations", {"id": org["id"]}, purge_due_at=task["purge_due_at"])
    process_due(SimpleNamespace(engine=database))
    with database.begin() as conn:
        u = UnitOfWork(conn)
        task = u.one("team_purge_tasks", org_id=org["id"], live=False)
        assert task["status"] == "succeeded"
        assert task["attempt_count"] == 2
        events = sorted(
            u.rows("minimum_audit_events", live=False),
            key=lambda event: event["outcome"],
        )
        assert [event["outcome"] for event in events] == ["failed", "succeeded"]
        assert all(event["event_type"] == "team_purge" for event in events)
        assert all(
            event["expires_at"] == event["occurred_at"] + timedelta(days=180)
            for event in events
        )
        for event in events:
            u.change(
                "minimum_audit_events",
                {"id": event["id"]},
                expires_at=u.timestamp - timedelta(seconds=1),
            )
        from app.platform.database.maintenance import expire_command_keys_and_audit

        expire_command_keys_and_audit(u)
        assert not u.rows("minimum_audit_events", live=False)


def test_회원_탈퇴_확정과_자료_만료_경합은_다른_사용자_자료를_보존한다(database):
    from app.modules.lifecycle.purge import expire_due

    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, _ = add_user(u, admin=False)
        other, _ = add_user(u, admin=False)
        expiring = u.add(
            "documents",
            owner_id=user["id"],
            source_id=None,
            external_id=None,
            title="탈퇴 중 만료될 문서",
            latest_version_id=None,
            tracked=False,
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )
        unrelated = u.add(
            "documents",
            owner_id=other["id"],
            source_id=None,
            external_id=None,
            title="다른 사용자의 독립 문서",
            latest_version_id=None,
            tracked=False,
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )
        preview = deletion.preview(
            u,
            user["id"],
            {"target_kind": "account", "target_id": user["id"], "scope": "account"},
            {},
            {},
            None,
        )
        u.change(
            "documents",
            {"id": expiring["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )

    barrier = Barrier(2)

    def expire_account_document():
        barrier.wait()
        with database.begin() as conn:
            expire_due(UnitOfWork(conn), None)
        return "expired"

    def confirm_withdrawal():
        barrier.wait()
        try:
            run_db_transaction(
                database,
                lambda conn: deletion.confirm(
                    UnitOfWork(conn),
                    user["id"],
                    {
                        "confirmed": True,
                        "remember_scope": False,
                        "impact_digest": preview["impact_digest"],
                    },
                    {"deletion_id": preview["id"]},
                    {},
                    None,
                ),
            )
            return "confirmed"
        except AppError as error:
            return error.info["code"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(lambda fn: fn(), [expire_account_document, confirm_withdrawal])
        )

    assert "expired" in outcomes
    assert set(outcomes) <= {"expired", "confirmed", "DELETE_IMPACT_CHANGED"}
    with database.begin() as conn:
        u = UnitOfWork(conn)
        assert u.one("documents", id=expiring["id"], live=False) is None
        assert u.get("documents", unrelated["id"])["title"] == "다른 사용자의 독립 문서"
        task = u.get("deletion_tasks", preview["id"])
        if "confirmed" in outcomes:
            assert task["confirmed_at"] is not None
            assert u.get("users", user["id"])["status"] == "withdrawing"
        else:
            assert task["confirmed_at"] is None
            assert u.get("users", user["id"])["status"] == "active"


def test_두_관리자의_동시_탈퇴는_마지막_관리자_선택을_우회하지_못한다(database):
    with database.begin() as conn:
        u = UnitOfWork(conn)
        first, org = add_user(u, admin=True)
        second = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="다른 관리자",
            status="active",
            state_version=1,
        )
        u.add(
            "org_memberships",
            org_id=org["id"],
            user_id=second["id"],
            active=True,
            is_admin=True,
        )
        previews = {
            user["id"]: deletion.preview(
                u,
                user["id"],
                {"target_kind": "account", "target_id": user["id"], "scope": "account"},
                {},
                {},
                None,
            )
            for user in (first, second)
        }
    barrier = Barrier(2)

    def withdraw(user_id):
        barrier.wait()
        preview = previews[user_id]
        try:
            run_db_transaction(
                database,
                lambda conn: deletion.confirm(
                    UnitOfWork(conn),
                    user_id,
                    {
                        "confirmed": True,
                        "remember_scope": False,
                        "impact_digest": preview["impact_digest"],
                    },
                    {"deletion_id": preview["id"]},
                    {},
                    None,
                ),
            )
            return "completed"
        except AppError as exc:
            return exc.info["code"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(withdraw, [first["id"], second["id"]]))
    assert sorted(outcomes) == ["DELETE_IMPACT_CHANGED", "completed"]
    with database.begin() as conn:
        u = UnitOfWork(conn)
        assert (
            len(u.rows("org_memberships", org_id=org["id"], active=True, is_admin=True))
            == 1
        )
        assert u.get("organizations", org["id"])["retired_at"] is None


def test_기존_postgresql_팀_데이터를_보존하며_마이그레이션한다(database):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module("migrations.versions.0011_team_withdrawal")
    with database.begin() as conn:
        u = UnitOfWork(conn)
        org = u.add("organizations", name="기존 팀")
        conn.execute(sa.text("DROP TABLE team_purge_tasks"))
        conn.execute(sa.text("DROP TABLE service_operator_audit_events"))
        conn.execute(sa.text("ALTER TABLE organizations DROP COLUMN retired_at"))
        conn.execute(sa.text("ALTER TABLE organizations DROP COLUMN purge_due_at"))
        conn.execute(sa.text("ALTER TABLE organizations DROP COLUMN revision"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        row = conn.execute(
            sa.text("SELECT name, revision FROM organizations WHERE id = :id"),
            {"id": org["id"]},
        ).one()
        assert tuple(row) == ("기존 팀", 1)
        assert sa.inspect(conn).has_table("team_purge_tasks")
        assert sa.inspect(conn).has_table("service_operator_audit_events")
