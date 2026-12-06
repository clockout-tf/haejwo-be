import importlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.core.config import Config
from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.lifecycle import deletion
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, run_db_transaction
from app.platform.observability import Telemetry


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


def test_마지막_관리자_탈퇴_미리보기에_팀과_revision이_표시된다(database):
    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, org = add_user(u, admin=True)
        result = deletion.preview(
            u,
            user["id"],
            {"target_kind": "account", "target_id": user["id"], "scope": "account"},
            {},
            {},
            None,
        )

        assert result["last_admin_teams"] == [
            {"org_id": org["id"], "name": "테스트 팀", "revision": 1}
        ]
        validate(SCHEMAS["DeleteImpact"], result)


def test_팀_관리자가_아닌_탈퇴_미리보기에는_빈_팀_목록을_반환한다(database):
    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, _ = add_user(u, admin=False)
        result = deletion.preview(
            u,
            user["id"],
            {"target_kind": "account", "target_id": user["id"], "scope": "account"},
            {},
            {},
            None,
        )

        assert result["last_admin_teams"] == []
        validate(SCHEMAS["DeleteImpact"], result)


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


def test_마지막_관리자_탈퇴는_팀을_차단하고_독립_삭제_작업을_등록한다(database):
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
                        "retention": "retain_90d",
                    }
                ],
            },
            {"deletion_id": preview["id"]},
            {},
            None,
        )
        team = u.get("organizations", org["id"])
        task = u.one("team_purge_tasks", org_id=org["id"], live=False)
        assert team["retired_at"] == u.timestamp
        assert team["purge_due_at"] == u.timestamp + timedelta(days=90)
        assert task["status"] == "pending"
        assert task["purge_due_at"] == team["purge_due_at"]
        assert not u.one("org_memberships", org_id=org["id"], active=True)
        assert u.get("users", user["id"])["status"] == "withdrawing"
    process_due(SimpleNamespace(engine=database))
    with database.begin() as conn:
        u = UnitOfWork(conn)
        assert u.get("organizations", org["id"])["retired_at"] is not None
        assert (
            u.one("team_purge_tasks", org_id=org["id"], live=False)["status"]
            == "pending"
        )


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


def test_팀_삭제_작업은_탈퇴한_계정이_삭제된_뒤에도_실행된다(database):
    from app.modules.lifecycle.purge import withdraw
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
        withdraw(u, None, user["id"])
        assert u.one("users", id=user["id"], live=False) is None
        assert (
            u.one("team_purge_tasks", org_id=org["id"], live=False)["status"]
            == "pending"
        )
    process_due(SimpleNamespace(engine=database))
    with database.begin() as conn:
        u = UnitOfWork(conn)
        assert (
            u.one("team_purge_tasks", org_id=org["id"], live=False)["status"]
            == "succeeded"
        )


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


def test_만료가_삭제_미리보기와_확정_사이에_발생하면_기존_삭제를_확정하지_않는다(
    database,
):
    from app.modules.lifecycle.purge import expire_due

    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, _ = add_user(u, admin=False)
        document = u.add(
            "documents",
            owner_id=user["id"],
            source_id=None,
            external_id=None,
            title="곧 만료될 문서",
            latest_version_id=None,
            tracked=False,
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(seconds=1),
            access_state="active",
        )
        body = {
            "target_kind": "document",
            "target_id": document["id"],
            "scope": "source_only",
        }
        preview = deletion.preview(u, user["id"], body, {}, {}, None)
        u.change(
            "documents",
            {"id": document["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )

    with database.begin() as conn:
        expire_due(UnitOfWork(conn), None)

    with database.begin() as conn:
        u = UnitOfWork(conn)
        with pytest.raises(AppError):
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
        assert u.one("documents", id=document["id"], live=False) is None
        task = u.get("deletion_tasks", preview["id"])
        assert task["confirmed_at"] is None
        assert task["status"] == "pending"


def test_삭제_확정_뒤_새_문서_버전이_추가되면_삭제_작업이_범위를_확장하지_않는다(
    database,
):
    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, _ = add_user(u, admin=False)
        document = u.add(
            "documents",
            owner_id=user["id"],
            source_id=None,
            external_id=None,
            title="확정 뒤 버전이 추가될 문서",
            latest_version_id=None,
            tracked=False,
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )
        preview = deletion.preview(
            u,
            user["id"],
            {
                "target_kind": "document",
                "target_id": document["id"],
                "scope": "source_only",
            },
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
            },
            {"deletion_id": preview["id"]},
            {},
            None,
        )
        added_version = u.add(
            "document_versions",
            owner_id=user["id"],
            document_id=document["id"],
            version_no=1,
            parent_version_id=None,
            file_ref_id=None,
            extraction_version="test",
            extracted_text="확정 뒤 추가된 자료",
            extraction_metadata={},
            source_modified_at=None,
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )

        with pytest.raises(AppError) as error:
            deletion.purge_job(u, {"target_id": preview["id"], "input_ref": {}}, None)

        assert error.value.info["code"] == "DELETE_IMPACT_CHANGED"
        assert u.get("document_versions", added_version["id"])


def test_문서_만료와_명시_삭제가_동시에_발생해도_다른_문서는_보존한다(database):
    from app.modules.lifecycle.purge import expire_due

    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, _ = add_user(u, admin=False)
        expiring = u.add(
            "documents",
            owner_id=user["id"],
            source_id=None,
            external_id=None,
            title="만료 대상 문서",
            latest_version_id=None,
            tracked=False,
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )
        unrelated = u.add(
            "documents",
            owner_id=user["id"],
            source_id=None,
            external_id="independent-document",
            title="삭제 범위 밖 문서",
            latest_version_id=None,
            tracked=False,
            created_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=90),
            access_state="active",
        )
        preview = deletion.preview(
            u,
            user["id"],
            {
                "target_kind": "document",
                "target_id": expiring["id"],
                "scope": "source_only",
            },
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

    def expire_document():
        barrier.wait()
        with database.begin() as conn:
            expire_due(UnitOfWork(conn), None)
        return "expired"

    def confirm_explicit_delete():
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
            pool.map(lambda fn: fn(), [expire_document, confirm_explicit_delete])
        )

    assert "expired" in outcomes
    assert set(outcomes) <= {"expired", "confirmed", "RESOURCE_NOT_FOUND"}
    with database.begin() as conn:
        u = UnitOfWork(conn)
        assert u.one("documents", id=expiring["id"], live=False) is None
        assert u.get("documents", unrelated["id"])["title"] == "삭제 범위 밖 문서"
        task = u.get("deletion_tasks", preview["id"])
        if "confirmed" in outcomes:
            assert task["confirmed_at"] is not None
        else:
            assert task["confirmed_at"] is None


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


def test_개인_탈퇴_정리_실패가_팀_삭제를_막지_않는다(database, monkeypatch):
    from app.modules.lifecycle import purge
    from app.workers.engine import recover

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

    def fail_withdraw(*args):
        raise RuntimeError("simulated account purge failure")

    monkeypatch.setattr(purge, "withdraw", fail_withdraw)
    runtime = SimpleNamespace(
        engine=database, config=SimpleNamespace(use_test_adapters=True)
    )
    with pytest.raises(RuntimeError, match="simulated account purge failure"):
        recover(runtime)
    with database.begin() as conn:
        u = UnitOfWork(conn)
        assert (
            u.one("team_purge_tasks", org_id=org["id"], live=False)["status"]
            == "succeeded"
        )


def test_팀_백업은_팀_정보만_담고_감사_기록을_남긴다(database):
    from app.modules.transcription.service import create_dict

    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, org = add_user(u, admin=True)
        other_user, other_org = add_user(u, admin=True)
        u.add(
            "org_memberships",
            org_id=org["id"],
            user_id=other_user["id"],
            is_admin=False,
            active=True,
        )
        private_document = u.add(
            "documents", owner_id=other_user["id"], title="개인 문서", tracked=False
        )
        for owner, team, scope in (
            (user, org, "백업 대상 단어집"),
            (other_user, other_org, "다른 팀 단어집"),
        ):
            create_dict(
                u,
                owner["id"],
                {"expected_version_id": None, "scope": scope, "entries": []},
                {"org_id": team["id"]},
                {},
                None,
            )
        preview = deletion.preview(
            u,
            user["id"],
            {"target_kind": "account", "target_id": user["id"], "scope": "account"},
            {},
            {},
            None,
        )
        response = deletion.export_team_backup(
            u,
            user["id"],
            {"impact_digest": preview["impact_digest"], "expected_revision": 2},
            {"deletion_id": preview["id"], "org_id": org["id"]},
            {},
            None,
        )
        with ZipFile(BytesIO(response.body)) as archive:
            assert archive.namelist() == ["team.json"]
            team_json = archive.read("team.json").decode()
            team = json.loads(team_json)
            assert team["id"] == org["id"]
            assert team["active_member_count"] == 2
            assert team["active_admin_count"] == 1
            assert [item["scope"] for item in team["dictionaries"]] == [
                "백업 대상 단어집"
            ]
            for private_value in (
                user["email"],
                other_user["email"],
                other_user["id"],
                private_document["id"],
                private_document["title"],
                "다른 팀 단어집",
            ):
                assert private_value not in team_json
        assert response.headers["cache-control"] == "no-store"
        audit = u.one(
            "service_operator_audit_events",
            actor_id=user["id"],
            action="team_backup_export",
        )
        assert audit["outcome"] == "succeeded"


def test_미리보기_후_revision이_바뀌면_탈퇴와_백업을_거절한다(database):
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
        u.change("organizations", {"id": org["id"]}, revision=2)
        with pytest.raises(AppError) as error:
            deletion.export_team_backup(
                u,
                user["id"],
                {"impact_digest": preview["impact_digest"], "expected_revision": 1},
                {"deletion_id": preview["id"], "org_id": org["id"]},
                {},
                None,
            )
        assert error.value.info["code"] == "DELETE_IMPACT_CHANGED"
        with pytest.raises(AppError) as error:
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
        assert error.value.info["code"] == "DELETE_IMPACT_CHANGED"
        assert u.get("users", user["id"])["status"] == "active"
        assert not u.rows("team_purge_tasks", live=False)


def test_팀_단어집이_바뀌면_이전_탈퇴_미리보기는_무효가_된다(database):
    from app.modules.transcription.service import create_dict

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
        create_dict(
            u,
            user["id"],
            {"expected_version_id": None, "scope": "team", "entries": []},
            {"org_id": org["id"]},
            {},
            None,
        )
        with pytest.raises(AppError) as error:
            deletion.export_team_backup(
                u,
                user["id"],
                {"impact_digest": preview["impact_digest"], "expected_revision": 1},
                {"deletion_id": preview["id"], "org_id": org["id"]},
                {},
                None,
            )
        assert error.value.info["code"] == "DELETE_IMPACT_CHANGED"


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


def test_http_탈퇴_미리보기와_팀_백업이_실제_계약을_따른다(database):
    config = Config(
        _env_file=None,
        app_env="test",
        origin="http://testserver",
        session_secret="test-secret",
    )
    app = create_app(config)
    app.state.runtime = SimpleNamespace(
        engine=database, config=config, telemetry=Telemetry(config)
    )
    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, org = add_user(u, admin=True)
        token = issue_session(u, user["id"])
    client = TestClient(app)
    client.cookies.set("haejwo_session", token)
    headers = {
        "Origin": "http://testserver",
        "X-CSRF-Token": csrf(config.session_secret, token),
        "Idempotency-Key": "preview-1",
    }
    forbidden = client.post(
        "/api/v1/deletions/preview",
        headers={"Origin": "http://testserver"},
        json={"target_kind": "account", "target_id": user["id"], "scope": "account"},
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "CSRF_INVALID"
    validate(SCHEMAS["ErrorResponse"], forbidden.json())
    missing_key = client.post(
        "/api/v1/deletions/preview",
        headers={
            "Origin": "http://testserver",
            "X-CSRF-Token": csrf(config.session_secret, token),
        },
        json={"target_kind": "account", "target_id": user["id"], "scope": "account"},
    )
    assert missing_key.status_code == 422
    assert missing_key.json()["error"]["code"] == "VALIDATION_ERROR"
    validate(SCHEMAS["ErrorResponse"], missing_key.json())
    preview = client.post(
        "/api/v1/deletions/preview",
        headers=headers,
        json={"target_kind": "account", "target_id": user["id"], "scope": "account"},
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["last_admin_teams"][0]["org_id"] == org["id"]
    too_large = client.post(
        f"/api/v1/deletions/{data['id']}/teams/{org['id']}/backup",
        headers=headers,
        json={
            "impact_digest": data["impact_digest"],
            "expected_revision": 1,
            "extra": "x" * 17000,
        },
    )
    assert too_large.status_code == 413
    assert too_large.json()["error"]["code"] == "FILE_SIZE_LIMIT"

    def reject_audit(_conn, _cursor, statement, _params, _context, _many):
        if (
            statement.lstrip()
            .upper()
            .startswith("INSERT INTO SERVICE_OPERATOR_AUDIT_EVENTS")
        ):
            raise RuntimeError("simulated audit failure")

    sa.event.listen(database, "before_cursor_execute", reject_audit)
    try:
        denied = client.post(
            f"/api/v1/deletions/{data['id']}/teams/{org['id']}/backup",
            headers=headers,
            json={"impact_digest": data["impact_digest"], "expected_revision": 1},
        )
        assert denied.status_code == 500
        assert denied.json()["error"]["code"] == "INTERNAL_ERROR"
        validate(SCHEMAS["ErrorResponse"], denied.json())
    finally:
        sa.event.remove(database, "before_cursor_execute", reject_audit)
    stale_backup = client.post(
        f"/api/v1/deletions/{data['id']}/teams/{org['id']}/backup",
        headers=headers,
        json={"impact_digest": data["impact_digest"], "expected_revision": 2},
    )
    assert stale_backup.status_code == 409
    assert stale_backup.json()["error"]["code"] == "DELETE_IMPACT_CHANGED"
    validate(SCHEMAS["ErrorResponse"], stale_backup.json())
    backup = client.post(
        f"/api/v1/deletions/{data['id']}/teams/{org['id']}/backup",
        headers=headers,
        json={"impact_digest": data["impact_digest"], "expected_revision": 1},
    )
    assert backup.status_code == 200, backup.text
    assert backup.headers["content-type"] == "application/zip"
    with ZipFile(BytesIO(backup.content)) as archive:
        assert json.loads(archive.read("team.json"))["id"] == org["id"]
    conflict = client.post(
        f"/api/v1/deletions/{data['id']}/confirm",
        headers=headers,
        json={
            "confirmed": True,
            "remember_scope": False,
            "impact_digest": data["impact_digest"],
            "team_dispositions": [
                {
                    "org_id": org["id"],
                    "expected_revision": 2,
                    "backup_choice": "skip",
                    "retention": "delete_now",
                }
            ],
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "DELETE_IMPACT_CHANGED"
    assert conflict.json()["error"]["request_id"] == conflict.headers["X-Request-ID"]
    assert conflict.headers["Cache-Control"] == "no-store"
    validate(SCHEMAS["ErrorResponse"], conflict.json())
    confirmed = client.post(
        f"/api/v1/deletions/{data['id']}/confirm",
        headers=headers,
        json={
            "confirmed": True,
            "remember_scope": False,
            "impact_digest": data["impact_digest"],
            "team_dispositions": [
                {
                    "org_id": org["id"],
                    "expected_revision": 1,
                    "backup_choice": "acknowledged",
                    "retention": "delete_now",
                }
            ],
        },
    )
    assert confirmed.status_code == 202, confirmed.text
    with database.begin() as conn:
        u = UnitOfWork(conn)
        assert u.get("users", user["id"])["status"] == "withdrawing"
        assert (
            u.one("team_purge_tasks", org_id=org["id"], live=False)["status"]
            == "pending"
        )


def test_http_계정_전환_기대값_불일치는_공통_401_응답을_반환한다(database):
    config = Config(
        _env_file=None,
        app_env="test",
        origin="http://testserver",
        session_secret="test-secret",
    )
    app = create_app(config)
    app.state.runtime = SimpleNamespace(
        engine=database, config=config, telemetry=Telemetry(config)
    )
    with database.begin() as connection:
        u = UnitOfWork(connection)
        user, _ = add_user(u, admin=True)
        token = issue_session(u, user["id"])

    client = TestClient(app)
    client.cookies.set("haejwo_session", token)
    response = client.get("/api/v1/me", headers={"X-Haejwo-User": str(uuid4())})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "SESSION_EXPIRED"
    assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
    assert response.headers["Cache-Control"] == "no-store"
    validate(SCHEMAS["ErrorResponse"], response.json())


def test_http_일반_회원_탈퇴_미리보기는_빈_팀_목록을_반환한다(database):
    config = Config(
        _env_file=None,
        app_env="test",
        origin="http://testserver",
        session_secret="test-secret",
    )
    app = create_app(config)
    app.state.runtime = SimpleNamespace(
        engine=database, config=config, telemetry=Telemetry(config)
    )
    with database.begin() as conn:
        u = UnitOfWork(conn)
        user, _ = add_user(u, admin=False)
        token = issue_session(u, user["id"])
    client = TestClient(app)
    client.cookies.set("haejwo_session", token)
    response = client.post(
        "/api/v1/deletions/preview",
        headers={
            "Origin": "http://testserver",
            "X-CSRF-Token": csrf(config.session_secret, token),
            "Idempotency-Key": "member-preview",
        },
        json={"target_kind": "account", "target_id": user["id"], "scope": "account"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["last_admin_teams"] == []
    validate(SCHEMAS["DeleteImpact"], response.json()["data"])


def test_인증되지_않은_팀_백업_요청은_차단하고_감사한다(database):
    config = Config(_env_file=None, app_env="test")
    app = create_app(config)
    app.state.runtime = SimpleNamespace(
        engine=database, config=config, telemetry=Telemetry(config)
    )
    org_id = str(uuid4())
    response = TestClient(app).post(
        f"/api/v1/deletions/{uuid4()}/teams/{org_id}/backup", json={}
    )
    assert response.status_code == 401
    with database.begin() as conn:
        u = UnitOfWork(conn)
        audit = u.one(
            "service_operator_audit_events",
            action="team_backup_export",
        )
        assert audit["outcome"] == "denied"
        assert audit["actor_kind"] == "unauthenticated"
        assert audit["target_kind"] is None
        assert audit["target_id"] is None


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
