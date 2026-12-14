"""생명주기 조율과 소유 모듈의 트랜잭션 경계를 검증한다."""

import ast
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
from zipfile import ZipFile

import pytest
import sqlalchemy as sa

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.lifecycle import deletion
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork

MODULE_ROOT = Path(__file__).resolve().parents[1] / "app" / "modules" / "lifecycle"


@pytest.fixture
def database(postgres_database_url):
    engine = sa.create_engine(postgres_database_url, hide_parameters=True)
    metadata.create_all(engine)
    yield engine
    engine.dispose()


def test_팀_삭제는_소유_모듈을_정해진_순서와_같은_트랜잭션에서_호출한다(
    database, monkeypatch
):
    from app.modules import auth, service_ops, transcription
    from app.modules.lifecycle import team_purge

    calls = []
    expire_audit_events = service_ops.expire_audit_events

    def trace_expired_audit(u):
        calls.append(
            (
                "expire_audit_events",
                u.connection,
                u.connection.get_transaction(),
            )
        )
        return expire_audit_events(u)

    monkeypatch.setattr(service_ops, "expire_audit_events", trace_expired_audit)
    operations = (
        (auth, "lock_team_for_purge"),
        (transcription, "purge_team_dictionaries"),
        (auth, "purge_team_memberships"),
        (service_ops, "anonymize_team_audit"),
        (auth, "finish_team_purge"),
    )
    for module, name in operations:
        operation = getattr(module, name)

        def trace(u, org_id, *, _name=name, _operation=operation):
            calls.append((_name, u.connection, u.connection.get_transaction()))
            return _operation(u, org_id)

        monkeypatch.setattr(module, name, trace)

    with database.begin() as connection:
        u = UnitOfWork(connection)
        org = u.add(
            "organizations",
            name="삭제 대기 팀",
            retired_at=u.timestamp,
            purge_due_at=u.timestamp,
        )
        task = u.add(
            "team_purge_tasks",
            org_id=org["id"],
            status="pending",
            purge_due_at=u.timestamp,
            lease_owner=None,
            lease_until=None,
            lease_epoch=0,
            attempt_count=0,
            last_error_code=None,
            completed_at=None,
            expires_at=None,
        )

    team_purge.process_due(SimpleNamespace(engine=database))

    assert [call[0] for call in calls] == [
        "expire_audit_events",
        *(name for _, name in operations),
    ]
    assert all(call[1] is calls[1][1] for call in calls[1:])
    assert all(call[2] is calls[1][2] for call in calls[1:])
    assert calls[1][2] is not None
    assert calls[0][2] is not calls[1][2]
    with database.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("organizations", id=org["id"]) is None
        assert u.one("team_purge_tasks", id=task["id"], live=False)["status"] == (
            "succeeded"
        )


def test_서비스_운영_감사_기록은_service_ops가_보존_책임을_가진다():
    from app.modules.lifecycle.ownership import retention_owners

    assert retention_owners()["service_operator_audit_events"].owner == "service_ops"


def test_팀_삭제예약은_기존_기한과_대기상태_초기값을_보존한다(database):
    from datetime import timedelta

    from app.modules.lifecycle import schedule_team_purge

    with database.begin() as connection:
        u = UnitOfWork(connection)
        purge_due_at = u.timestamp + timedelta(days=90)
        team = u.add(
            "organizations",
            name="삭제 대기 팀",
            retired_at=u.timestamp,
            purge_due_at=purge_due_at,
        )

        schedule_team_purge(u, team["id"], purge_due_at)

        task = u.one("team_purge_tasks", org_id=team["id"], live=False)
        assert task["org_id"] == team["id"]
        assert task["status"] == "pending"
        assert task["purge_due_at"] == purge_due_at
        assert task["lease_owner"] is None
        assert task["lease_until"] is None
        assert task["lease_epoch"] == 0
        assert task["attempt_count"] == 0
        assert task["last_error_code"] is None
        assert task["expires_at"] is None
        assert task["completed_at"] is None
        assert task["created_at"] is not None
        assert task["updated_at"] is not None


def test_팀_운영삭제가_같은_트랜잭션에_수명주기_예약을_생성한다(database):
    from datetime import timedelta

    from app.modules.auth import service_retire_team
    from app.modules.lifecycle import schedule_team_purge

    with database.begin() as connection:
        u = UnitOfWork(connection)
        actor = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="팀 관리자",
            status="active",
            state_version=1,
        )
        team = u.add(
            "organizations",
            name="운영 삭제 대상",
            retired_at=None,
            purge_due_at=None,
            revision=1,
        )
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=actor["id"],
            is_admin=True,
            active=True,
        )
        retired_at = u.timestamp

        service_retire_team(
            u,
            team["id"],
            1,
            {actor["id"]},
            schedule_purge=schedule_team_purge,
        )

        updated = u.get("organizations", team["id"])
        membership = u.one("org_memberships", org_id=team["id"], live=False)
        task = u.one("team_purge_tasks", org_id=team["id"], live=False)
        assert updated["retired_at"] == retired_at
        assert updated["purge_due_at"] == retired_at + timedelta(days=90)
        assert updated["revision"] == 2
        assert membership["active"] is False
        assert membership["is_admin"] is False
        assert task["purge_due_at"] == updated["purge_due_at"]
        assert task["status"] == "pending"
        assert task["lease_epoch"] == 0
        assert task["attempt_count"] == 0


def test_백업_공개계약은_소유와_live_조회_잠금_조건을_보존한다(database):
    from datetime import timedelta

    from app.core.exceptions import AppError
    from app.modules.lifecycle import (
        backup_package_for_revision,
        backup_retention_state,
        owned_backup_check,
        owned_backup_package,
        pdf_only_preservation_choice,
    )

    with database.begin() as connection:
        u = UnitOfWork(connection)
        owner = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="백업 소유자",
            status="active",
            state_version=1,
        )
        outsider = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="다른 사용자",
            status="active",
            state_version=1,
        )
        workflow = u.add(
            "workflows",
            owner_id=owner["id"],
            start_key=str(uuid4()),
        )
        report = u.add(
            "reports",
            workflow_id=workflow["id"],
            owner_id=owner["id"],
            known_max_version=1,
            state_version=1,
        )
        revision = u.add(
            "report_revisions",
            owner_id=owner["id"],
            workflow_id=workflow["id"],
            report_id=report["id"],
            version_no=1,
            title="백업 테스트",
            body={},
            source_refs=[],
            delivery_config={},
        )
        package = u.add(
            "backup_packages",
            revision_id=revision["id"],
            owner_id=owner["id"],
            schema_version="1",
            package_digest="digest",
        )
        check = u.add(
            "backup_checks",
            package_id=package["id"],
            owner_id=owner["id"],
            source_id=None,
            document_id=revision["id"],
            revision_id=revision["id"],
            pdf_presence="present",
            byte_match="match",
            json_presence="present",
            manifest_presence="present",
            integrity="verified",
            restorability="restorable",
            checked_at=u.timestamp,
        )
        expired_check = u.add(
            "backup_checks",
            package_id=package["id"],
            owner_id=owner["id"],
            source_id=None,
            document_id=revision["id"],
            revision_id=revision["id"],
            pdf_presence="missing",
            byte_match="mismatch",
            json_presence="missing",
            manifest_presence="missing",
            integrity="failed",
            restorability="unrestorable",
            checked_at=u.timestamp - timedelta(days=1),
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        choice = u.add(
            "backup_preservation_choices",
            owner_id=owner["id"],
            revision_id=revision["id"],
            choice="pdf_only",
            chosen_at=u.timestamp,
        )

        assert backup_package_for_revision(u, revision["id"], owner["id"]) == package
        assert owned_backup_package(u, package["id"], owner["id"]) == package
        assert owned_backup_check(u, check["id"], owner["id"], lock=True) == check
        rows, has_choice = backup_retention_state(u, revision["id"], owner["id"])
        assert [row["id"] for row in rows] == [check["id"]]
        assert expired_check["id"] not in {row["id"] for row in rows}
        assert has_choice is True
        assert pdf_only_preservation_choice(u, owner["id"], revision["id"]) == choice
        with pytest.raises(AppError) as error:
            owned_backup_package(u, package["id"], outsider["id"])
        assert error.value.info["code"] == "RESOURCE_NOT_FOUND"
        assert error.value.status == 404


def test_회사_백업확인은_운영환경에서도_전체_PDF를_요구한다(database):
    from app.modules.lifecycle.service import ensure_package

    test_config = Config(_env_file=None, app_env="test", use_test_adapters=True)
    runtime = SimpleNamespace(
        engine=database,
        storage=None,
        config=test_config.model_copy(update={"app_env": "production"}),
    )
    job = {
        "owner_id": None,
        "owner_company_id": str(uuid4()),
        "actor_user_id": str(uuid4()),
        "kind": "check_backup",
    }

    with pytest.raises(AppError) as error:
        ensure_package(runtime, job, str(uuid4()))

    assert error.value.info["code"] == "BACKUP_INVALID"
    assert error.value.status == 422


def test_만료되거나_삭제된_업무회차는_백업기간을_비워둔다(database):
    from datetime import timedelta

    from app.modules.report import backup_snapshot
    from app.modules.workflow import run_period

    with database.begin() as connection:
        u = UnitOfWork(connection)
        owner = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="업무 소유자",
            status="active",
            state_version=1,
        )
        workflow = u.add("workflows", owner_id=owner["id"], start_key=str(uuid4()))
        report = u.add(
            "reports",
            workflow_id=workflow["id"],
            owner_id=owner["id"],
            known_max_version=2,
            state_version=1,
        )
        expired_run = u.add(
            "workflow_runs",
            workflow_id=workflow["id"],
            owner_id=owner["id"],
            kind="report",
            status="completed",
            settings_snapshot={},
            period_start=u.timestamp - timedelta(days=2),
            period_end=u.timestamp - timedelta(days=1),
            state_version=1,
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        blob = u.add(
            "file_blobs",
            sha256="c" * 64,
            size_bytes=3,
            object_key=f"test/{uuid4()}.pdf",
            state="available",
        )
        ref = u.add(
            "file_refs",
            blob_id=blob["id"],
            owner_id=owner["id"],
            kind="report_output",
            resource_id=report["id"],
            filename="report.pdf",
            media_type="application/pdf",
            access_state="active",
        )

        revision_ids = []
        for version_no, run_id in ((1, expired_run["id"]), (2, None)):
            revision = u.add(
                "report_revisions",
                owner_id=owner["id"],
                workflow_id=workflow["id"],
                report_id=report["id"],
                run_id=run_id,
                version_no=version_no,
                title=f"기한 {version_no}",
                body={},
                source_refs=[],
                delivery_config={},
            )
            revision_ids.append(revision["id"])
            u.add(
                "report_outputs",
                revision_id=revision["id"],
                audience_key="full",
                file_ref_id=ref["id"],
                config_digest="digest",
                output_format="pdf",
                author_name="테스트 작성자",
            )

        assert run_period(u, expired_run["id"]) is None
        assert run_period(u, str(uuid4())) is None
        for revision_id in revision_ids:
            _, serialized, _ = backup_snapshot(u, revision_id, owner["id"])
            backup = json.loads(serialized)
            assert backup["period_start"] is None
            assert backup["period_end"] is None


def test_동일_보고서_백업을_동시에_준비해도_패키지는_한번만_생성한다(
    database, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from threading import Barrier, Lock, get_ident

    from app.modules import workflow
    from app.modules.lifecycle import service as lifecycle_service

    start_signing = Barrier(2)
    event_lock = Lock()
    events = []

    class Signer:
        def __init__(self, _config):
            pass

        def sign(self, facts):
            start_signing.wait(timeout=10)
            return {**facts, "schema_version": "2"}, "test-signature"

    monkeypatch.setattr(lifecycle_service, "ManifestSigner", Signer)
    monkeypatch.setattr(lifecycle_service, "read_snapshot", lambda *_: b"pdf")
    monkeypatch.setattr(lifecycle_service, "prepare_object", lambda *_: None)
    monkeypatch.setattr(workflow, "live_job", lambda _u, job: job)
    monkeypatch.setattr(workflow, "renewal", lambda *_: nullcontext())

    with database.begin() as connection:
        u = UnitOfWork(connection)
        owner = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="동시 백업 사용자",
            status="active",
            state_version=1,
        )
        workflow_row = u.add("workflows", owner_id=owner["id"], start_key=str(uuid4()))
        report_row = u.add(
            "reports",
            workflow_id=workflow_row["id"],
            owner_id=owner["id"],
            known_max_version=1,
            state_version=1,
        )
        revision = u.add(
            "report_revisions",
            owner_id=owner["id"],
            workflow_id=workflow_row["id"],
            report_id=report_row["id"],
            version_no=1,
            title="동시 백업 대상",
            body={},
            source_refs=[],
            delivery_config={},
        )
        blob = u.add(
            "file_blobs",
            sha256="b" * 64,
            size_bytes=3,
            object_key=f"test/{uuid4()}.pdf",
            state="available",
        )
        pdf_ref = u.add(
            "file_refs",
            blob_id=blob["id"],
            owner_id=owner["id"],
            kind="report_output",
            resource_id=revision["id"],
            filename="output.pdf",
            media_type="application/pdf",
            access_state="active",
        )
        revision_id = revision["id"]
        owner_id = owner["id"]
        pdf_snapshot = (
            pdf_ref["id"],
            owner_id,
            blob["id"],
            blob["object_key"],
            blob["sha256"],
            blob["size_bytes"],
        )

    snapshot = (
        pdf_snapshot,
        b'{"revision_id":"test"}',
        {"owner_id": owner_id, "revision_id": revision_id, "pdf_sha256": "b" * 64},
    )
    monkeypatch.setattr(
        lifecycle_service, "backup_snapshot", lambda *_args, **_kwargs: snapshot
    )
    original_owned_revision = lifecycle_service.owned_revision

    def trace_owned_revision(u, rid, actor, *, lock=False):
        if lock:
            with event_lock:
                events.append((get_ident(), "revision_lock"))
        return original_owned_revision(u, rid, actor, lock=lock)

    monkeypatch.setattr(lifecycle_service, "owned_revision", trace_owned_revision)
    original_one = UnitOfWork.one

    def trace_one(u, name, **kwargs):
        if name == "backup_packages" and kwargs.get("revision_id") == revision_id:
            with event_lock:
                events.append((get_ident(), "package_lookup"))
        return original_one(u, name, **kwargs)

    monkeypatch.setattr(UnitOfWork, "one", trace_one)
    monkeypatch.setattr(
        lifecycle_service,
        "create_ref",
        lambda _u, _storage, _owner, _kind, _resource, _name, _media, _data, **_kw: (
            pdf_ref
        ),
    )
    runtime = SimpleNamespace(
        engine=database,
        storage=None,
        config=Config(_env_file=None, app_env="test", use_test_adapters=True),
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: lifecycle_service.ensure_package(
                    runtime,
                    {"owner_id": owner_id, "id": str(uuid4())},
                    revision_id,
                ),
                range(2),
            )
        )

    assert results[0] == results[1]
    by_thread = {}
    for thread_id, event in events:
        by_thread.setdefault(thread_id, []).append(event)
    assert len(by_thread) == 2
    for thread_events in by_thread.values():
        assert thread_events == ["package_lookup", "revision_lock", "package_lookup"]
    with database.begin() as connection:
        u = UnitOfWork(connection)
        packages = u.rows("backup_packages", revision_id=revision_id, owner_id=owner_id)
        assert len(packages) == 1


def test_생명주기는_소유_모듈의_패키지_공개_API만_가져온다():
    violations = []
    cross_owned_tables = {
        "documents",
        "reports",
        "report_outputs",
        "schedule_occurrences",
        "requests",
        "file_refs",
        "resource_grants",
        "upload_reservations",
    }
    for path in MODULE_ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                parts = node.module.split(".")
                if (
                    len(parts) > 3
                    and parts[:2] == ["app", "modules"]
                    and parts[2] != "lifecycle"
                    and parts[3] != "retention"
                ):
                    violations.append(f"{path.relative_to(MODULE_ROOT)}:{node.lineno}")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"one", "rows", "owner"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value in cross_owned_tables
            ):
                violations.append(f"{path.relative_to(MODULE_ROOT)}:{node.lineno}")

    assert violations == []


def test_팀_백업은_소유_모듈의_요약_단어집_및_감사_계약을_사용한다(
    database, monkeypatch
):
    from app.modules import auth, service_ops, transcription

    names = (
        (auth, "last_admin_teams"),
        (auth, "team_backup_summary"),
        (transcription, "team_backup_dictionaries"),
        (service_ops, "record_team_backup_export"),
    )
    spies = {}
    for module, name in names:
        spy = Mock(wraps=getattr(module, name))
        monkeypatch.setattr(module, name, spy)
        spies[name] = spy

    with database.begin() as connection:
        u = UnitOfWork(connection)
        actor = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="테스트 사용자",
            status="active",
            state_version=1,
        )
        team = u.add(
            "organizations",
            name="테스트 팀",
            retired_at=None,
            purge_due_at=None,
            revision=1,
        )
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=actor["id"],
            is_admin=True,
            active=True,
        )
        dictionary = u.add("dictionaries", org_id=team["id"], scope="team")
        version = u.add(
            "dictionary_versions",
            dictionary_id=dictionary["id"],
            version_no=1,
            entries=["용어"],
            created_by=actor["id"],
            active=True,
        )
        u.change(
            "dictionaries", {"id": dictionary["id"]}, active_version_id=version["id"]
        )
        preview = deletion.preview(
            u,
            actor["id"],
            {
                "target_kind": "account",
                "target_id": actor["id"],
                "scope": "account",
            },
            {},
            {},
            None,
        )
        response = deletion.export_team_backup(
            u,
            actor["id"],
            {
                "impact_digest": preview["impact_digest"],
                "expected_revision": 1,
            },
            {"deletion_id": preview["id"], "org_id": team["id"]},
            {},
            None,
        )

    with ZipFile(BytesIO(response.body)) as archive:
        backup = json.loads(archive.read("team.json"))
    assert backup["id"] == team["id"]
    assert backup["active_member_count"] == 1
    assert backup["active_admin_count"] == 1
    assert backup["dictionaries"] == [
        {
            "id": dictionary["id"],
            "scope": "team",
            "active_version_id": version["id"],
            "versions": [
                {
                    "id": version["id"],
                    "version_no": 1,
                    "entries": ["용어"],
                    "active": True,
                }
            ],
        }
    ]
    assert spies["last_admin_teams"].call_count == 2
    for name in (
        "team_backup_summary",
        "team_backup_dictionaries",
        "record_team_backup_export",
    ):
        spies[name].assert_called_once()


def test_계정_탈퇴는_auth_settings_workflow_계약으로_팀과_접근을_정리한다(
    database, monkeypatch
):
    from app.modules import auth, settings, workflow

    names = (
        (auth, "last_admin_teams"),
        (auth, "lock_account_teams_for_withdrawal"),
        (auth, "retire_team_for_withdrawal"),
        (auth, "detach_account_membership"),
        (auth, "user_integration_ids"),
        (auth, "begin_withdrawal"),
        (settings, "user_source_ids"),
        (workflow, "invalidate_user_jobs"),
    )
    calls = []
    for module, name in names:
        operation = getattr(module, name)

        def trace(u, *args, _name=name, _operation=operation, **kwargs):
            calls.append((_name, id(u.connection), id(u.connection.get_transaction())))
            return _operation(u, *args, **kwargs)

        monkeypatch.setattr(module, name, trace)

    with database.begin() as connection:
        u = UnitOfWork(connection)
        actor = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="테스트 사용자",
            status="active",
            state_version=1,
        )
        sole_admin_team = u.add(
            "organizations",
            name="유일 관리자 팀",
            retired_at=None,
            purge_due_at=None,
            revision=1,
        )
        member_team = u.add(
            "organizations",
            name="일반 소속 팀",
            retired_at=None,
            purge_due_at=None,
            revision=1,
        )
        other_admin = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="다른 관리자",
            status="active",
            state_version=1,
        )
        for team, user, is_admin in (
            (sole_admin_team, actor, True),
            (member_team, actor, False),
            (member_team, other_admin, True),
        ):
            u.add(
                "org_memberships",
                org_id=team["id"],
                user_id=user["id"],
                is_admin=is_admin,
                active=True,
            )

        preview = deletion.preview(
            u,
            actor["id"],
            {
                "target_kind": "account",
                "target_id": actor["id"],
                "scope": "account",
            },
            {},
            {},
            None,
        )
        result = deletion.confirm(
            u,
            actor["id"],
            {
                "confirmed": True,
                "impact_digest": preview["impact_digest"],
                "remember_scope": False,
                "team_dispositions": [
                    {
                        "org_id": sole_admin_team["id"],
                        "expected_revision": 1,
                        "retention": "delete_now",
                        "backup_choice": "skip",
                    }
                ],
            },
            {"deletion_id": preview["id"]},
            {},
            None,
        )
        assert result["status"] == "pending"
        assert u.get("users", actor["id"])["status"] == "withdrawing"
        assert u.get("organizations", sole_admin_team["id"])["retired_at"] is not None
        assert u.get("organizations", member_team["id"])["revision"] == 2
        assert (
            u.one(
                "org_memberships",
                org_id=member_team["id"],
                user_id=actor["id"],
                active=True,
            )
            is None
        )
        assert (
            u.one("team_purge_tasks", org_id=sole_admin_team["id"], live=False)
            is not None
        )

    assert [call[0] for call in calls].count("last_admin_teams") == 2
    assert [call[0] for call in calls].count("lock_account_teams_for_withdrawal") == 1
    for name in (
        "retire_team_for_withdrawal",
        "detach_account_membership",
        "begin_withdrawal",
        "invalidate_user_jobs",
    ):
        assert [call[0] for call in calls].count(name) == 1
    assert any(call[0] == "user_integration_ids" for call in calls)
    assert any(call[0] == "user_source_ids" for call in calls)
    assert len({call[1] for call in calls}) == 1
    assert len({call[2] for call in calls}) == 1
    lock_call = next(
        call for call in calls if call[0] == "lock_account_teams_for_withdrawal"
    )
    retire_call = next(
        call for call in calls if call[0] == "retire_team_for_withdrawal"
    )
    assert calls.index(lock_call) < calls.index(retire_call)


def test_탈퇴_미리보기는_연동과_출처를_계약을_통해_포함한다(database):
    with database.begin() as connection:
        u = UnitOfWork(connection)
        actor = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="연동 사용자",
            status="active",
            state_version=1,
        )
        integration = u.add(
            "integrations",
            user_id=actor["id"],
            provider="google",
            account_ref="drive-account",
            granted_scopes=["https://www.googleapis.com/auth/drive.readonly"],
            encrypted_credentials={"access_token": "synthetic"},
            status="active",
            expires_at=None,
        )
        source = u.add(
            "sources",
            user_id=actor["id"],
            kind="drive",
            purpose="input",
            integration_id=integration["id"],
            device_id=None,
            locator="drive-folder",
            status="active",
        )

        preview = deletion.preview(
            u,
            actor["id"],
            {
                "target_kind": "account",
                "target_id": actor["id"],
                "scope": "account",
            },
            {},
            {},
            None,
        )

    resources = {(item["kind"], item["id"]) for item in preview["affected_resources"]}
    assert ("integration", integration["id"]) in resources
    assert ("source", source["id"]) in resources


def test_파일_공유권한만_가진_사용자는_파일_삭제_범위를_만들지_못한다(database):
    from app.platform.storage.files import grant

    with database.begin() as connection:
        u = UnitOfWork(connection)
        owner = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="파일 소유자",
            status="active",
            state_version=1,
        )
        viewer = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="파일 공유 사용자",
            status="active",
            state_version=1,
        )
        blob = u.add(
            "file_blobs",
            sha256="a" * 64,
            size_bytes=1,
            object_key=f"test/{uuid4()}.pdf",
            state="available",
        )
        ref = u.add(
            "file_refs",
            blob_id=blob["id"],
            owner_id=owner["id"],
            kind="test",
            resource_id=str(uuid4()),
            filename="shared.pdf",
            media_type="application/pdf",
            access_state="active",
        )
        grant(u, ref, viewer["id"], "recipient:test")

        with pytest.raises(AppError) as error:
            deletion.impact(u, viewer["id"], "file_ref", ref["id"], "source_only")

    assert error.value.info["code"] == "RESOURCE_NOT_FOUND"
    assert error.value.status == 404
