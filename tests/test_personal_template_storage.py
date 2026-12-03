"""개인 양식 원본의 소유권과 파일 보존을 검증한다."""

import importlib.util
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.core.exceptions import AppError
from app.modules.auth import begin_withdrawal
from app.modules.lifecycle.purge import expire_due, withdraw
from app.modules.settings.template_assets import (
    TEMPLATE_ASSETS,
    template_asset_snapshot,
    verify_template_assets,
)
from app.platform.database import store
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import (
    LocalStorage,
    create_ref,
    purge_pending_blobs,
    sha,
)
from tests.fixtures.template_assets import template_docx
from tests.test_report_edit_conflicts import review_http_case as review_http_case
from tests.test_service_operator_migration import (
    _assert_postgres_constraints_and_indexes,
)
from tests.test_template_ownership import _add_template, _add_user


def _attach_originals(u, storage, owner, template, originals):
    refs = {}
    for role, data in originals.items():
        filename, media_type = TEMPLATE_ASSETS[role]
        ref = create_ref(
            u,
            storage,
            owner,
            "report_template",
            template["id"],
            filename,
            media_type,
            data,
        )
        u.add(
            "report_template_assets",
            template_id=template["id"],
            asset_role=role,
            file_ref_id=ref["id"],
            filename=filename,
            media_type=media_type,
            sha256=sha(data),
            size_bytes=len(data),
        )
        refs[role] = ref
    return refs


def test_개인양식원본은_소유자파일참조와_저장량에연결된다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    originals = {"markdown": b"guide", "docx": b"document"}
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner = _add_user(u)
            stranger = _add_user(u)
            template = _add_template(u, "personal_report", owner_id=owner)
            _attach_originals(u, storage, owner, template, originals)

            assets = template_asset_snapshot(u, template["id"], owner)
            assert verify_template_assets(storage, assets) == originals
            assert u.one("storage_usage", owner_id=owner)["used_bytes"] == sum(
                len(value) for value in originals.values()
            )
            with pytest.raises(AppError) as denied:
                template_asset_snapshot(u, template["id"], stranger)
            assert denied.value.info["code"] == "RESOURCE_NOT_FOUND"
    finally:
        engine.dispose()


def test_공유바이트를사용하는다른소유자의양식은_계정탈퇴후에도보존된다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    originals = {"markdown": b"guide", "docx": b"document"}
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            first, second = _add_user(u), _add_user(u)
            first_template = _add_template(u, "personal_report", owner_id=first)
            second_template = _add_template(u, "personal_report", owner_id=second)
            first_refs = _attach_originals(u, storage, first, first_template, originals)
            second_refs = _attach_originals(
                u, storage, second, second_template, originals
            )
            assert first_refs["docx"]["blob_id"] == second_refs["docx"]["blob_id"]

            begin_withdrawal(u, first)
            withdraw(u, None, first)

            assert u.one("users", id=first, live=False) is None
            assert u.one("file_refs", id=first_refs["docx"]["id"], live=False) is None
            assert (
                u.get("file_blobs", second_refs["docx"]["blob_id"])["state"]
                == "available"
            )
            assert (
                verify_template_assets(
                    storage, template_asset_snapshot(u, second_template["id"], second)
                )
                == originals
            )
    finally:
        engine.dispose()


def test_개인양식원본의_90일만료는_용량을회수하고_다른소유자원본을보존한다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    runtime = SimpleNamespace(engine=engine, storage=storage)
    originals = {"markdown": b"shared guide", "docx": b"shared document"}
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            first, second = _add_user(u), _add_user(u)
            now = u.timestamp
            u.timestamp = now - timedelta(days=91)
            first_template = _add_template(u, "personal_report", owner_id=first)
            first_refs = _attach_originals(u, storage, first, first_template, originals)
            u.timestamp = now
            second_template = _add_template(u, "personal_report", owner_id=second)
            second_refs = _attach_originals(
                u, storage, second, second_template, originals
            )
            assert all(
                first_refs[role]["blob_id"] == second_refs[role]["blob_id"]
                for role in originals
            )
            assert u.one("storage_usage", owner_id=first)["used_bytes"] == sum(
                len(data) for data in originals.values()
            )

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            expire_due(u, runtime)

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            assert not u.rows(
                "report_template_assets", template_id=first_template["id"]
            )
            assert all(
                u.one("file_refs", id=ref["id"], live=False) is None
                for ref in first_refs.values()
            )
            assert u.one("storage_usage", owner_id=first)["used_bytes"] == 0
            assert u.one("storage_usage", owner_id=second)["used_bytes"] == sum(
                len(data) for data in originals.values()
            )
            assert (
                verify_template_assets(
                    storage, template_asset_snapshot(u, second_template["id"], second)
                )
                == originals
            )
            with pytest.raises(AppError):
                verify_template_assets(
                    storage, template_asset_snapshot(u, first_template["id"], first)
                )
        assert purge_pending_blobs(runtime)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            assert all(
                u.get("file_blobs", ref["blob_id"])["state"] == "available"
                for ref in second_refs.values()
            )
            assert (
                verify_template_assets(
                    storage, template_asset_snapshot(u, second_template["id"], second)
                )
                == originals
            )
    finally:
        engine.dispose()


def test_개인양식원본만료후에도_승인본과_고정버전을보존한다(review_http_case):
    runtime, seeded, outputs, _, post = review_http_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = _add_template(u, "personal_approved", owner_id=seeded["owner_id"])
        refs = _attach_originals(
            u,
            runtime.storage,
            seeded["owner_id"],
            template,
            {"markdown": b"writing guide", "docx": template_docx()},
        )
        u.change("workflow_runs", {"id": seeded["run_id"]}, template_id=template["id"])
        u.change(
            "report_revisions",
            {"id": seeded["revision_id"]},
            template_id=template["id"],
        )
    review = post(
        "owner",
        f"/api/v1/reports/{seeded['report_id']}/review-requests",
        {
            "expected_revision_id": seeded["revision_id"],
            "output_ids": [output["id"] for output in outputs],
        },
        "personal-template-review",
    )
    assert review.status_code == 201, review.json()
    review_data = review.json()["data"]
    approved = post(
        "reviewer",
        f"/api/v1/review-requests/{review_data['id']}/approve",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_config_digest": review_data["config_digest"],
        },
        "personal-template-approval",
    )
    assert approved.status_code == 201, approved.json()
    approval_id = approved.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        frozen = u.one("approval_files", approval_id=approval_id, audience_key="full")
        pdf_ref = u.get("file_refs", frozen["file_ref_id"])
        pdf_blob = u.get("file_blobs", pdf_ref["blob_id"])
        pdf_bytes = runtime.storage.read(pdf_blob["object_key"])
        u.change(
            "file_refs",
            {"id": refs["markdown"]["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        expire_due(u, runtime)
        assert u.get("report_templates", template["id"])["enabled"] is False
        assert u.get("workflow_runs", seeded["run_id"])["template_id"] == template["id"]
        assert (
            u.get("report_revisions", seeded["revision_id"])["template_id"]
            == template["id"]
        )
        assert u.get("approvals", approval_id)["revision_id"] == seeded["revision_id"]
        remaining = u.get("approval_files", frozen["id"])
        assert remaining["file_ref_id"] == pdf_ref["id"]
        assert remaining["frozen_sha256"] == frozen["frozen_sha256"] == sha(pdf_bytes)
        assert remaining["frozen_size"] == len(pdf_bytes)
        assert runtime.storage.read(pdf_blob["object_key"]) == pdf_bytes


def test_타인의파일참조와_만료된원본은_개인양식에서읽지못한다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    originals = {"markdown": b"guide", "docx": b"document"}
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner, stranger = _add_user(u), _add_user(u)
            template = _add_template(u, "personal_report", owner_id=owner)
            refs = _attach_originals(u, storage, owner, template, originals)
            foreign_ref = create_ref(
                u,
                storage,
                stranger,
                "report_template",
                template["id"],
                "template.md",
                "text/markdown",
                originals["markdown"],
            )
            u.change(
                "report_template_assets",
                {"template_id": template["id"], "asset_role": "markdown"},
                file_ref_id=foreign_ref["id"],
            )
            with pytest.raises(AppError) as denied:
                template_asset_snapshot(u, template["id"], owner)
            assert denied.value.info["code"] == "RESOURCE_NOT_FOUND"
            u.change(
                "report_template_assets",
                {"template_id": template["id"], "asset_role": "markdown"},
                file_ref_id=refs["markdown"]["id"],
            )
            u.change(
                "file_refs",
                {"id": refs["docx"]["id"]},
                expires_at=u.timestamp - timedelta(seconds=1),
            )
            with pytest.raises(AppError) as expired:
                template_asset_snapshot(u, template["id"], owner)
            assert expired.value.info["code"] == "RESOURCE_NOT_FOUND"
    finally:
        engine.dispose()


@pytest.mark.parametrize("object_key", [None, "system/templates/incorrect/template.md"])
def test_참조없는개인양식이력은_객체키로원본을읽지못한다(
    postgres_database_url, tmp_path, object_key
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner = _add_user(u)
            template = _add_template(u, "personal_report", owner_id=owner)
            _attach_originals(
                u,
                LocalStorage(tmp_path),
                owner,
                template,
                {"markdown": b"guide", "docx": b"document"},
            )
            u.change(
                "report_template_assets",
                {"template_id": template["id"], "asset_role": "markdown"},
                file_ref_id=None,
                object_key=object_key,
            )
            with pytest.raises(AppError) as denied:
                template_asset_snapshot(u, template["id"], owner)
            assert denied.value.info["code"] == "INVALID_STATE"
    finally:
        engine.dispose()


def test_기존양식마이그레이션은_공용원본을유지하고_개인파일참조를추가한다(
    postgres_database_url, monkeypatch
):
    engine = create_engine(postgres_database_url)
    snapshot = Path(__file__).parent / "fixtures/migration_0012/schema.py"
    spec = importlib.util.spec_from_file_location("historical_schema_0012", snapshot)
    historical_schema = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(historical_schema)
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    template_id, asset_id = str(uuid4()), str(uuid4())
    try:
        with monkeypatch.context() as previous:
            previous.setitem(
                sys.modules, "app.platform.database.schema", historical_schema
            )
            previous.setattr(store, "metadata", historical_schema.metadata)
            command.upgrade(
                AlembicConfig("alembic.ini"), "0012_document_tracking_success"
            )
        command.upgrade(AlembicConfig("alembic.ini"), "0014_report_template_ownership")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO report_templates "
                    "(id, template_key, owner_id, version, schema, enabled, created_at) "
                    "VALUES (:id, 'legacy', NULL, 1, '{}'::jsonb, true, now())"
                ),
                {"id": template_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO report_template_assets "
                    "(id, template_id, asset_role, object_key, filename, media_type, "
                    "sha256, size_bytes, created_at) VALUES "
                    "(:id, :template_id, 'markdown', 'system/templates/legacy/v1/template.md', "
                    "'template.md', 'text/markdown', :digest, 1, now())"
                ),
                {"id": asset_id, "template_id": template_id, "digest": "a" * 64},
            )
        command.upgrade(AlembicConfig("alembic.ini"), "0016_personal_template_files")
        user_id, schedule_id, occurrence_id = str(uuid4()), str(uuid4()), str(uuid4())
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO users (id, google_sub, email, display_name, status, state_version, created_at) "
                    "VALUES (:id, 'legacy-google', 'legacy@example.test', 'legacy', 'active', 1, now())"
                ),
                {"id": user_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO schedules (id, owner_id, enabled, schedule_version, frequency, local_rule, "
                    "timezone, period_rule, settings_ref, created_at, updated_at) VALUES "
                    "(:id, :owner_id, true, 1, 'daily', '{}'::jsonb, 'UTC', '{}'::jsonb, "
                    "jsonb_build_object('template_id', CAST(:template_id AS text)), now(), now())"
                ),
                {"id": schedule_id, "owner_id": user_id, "template_id": template_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO schedule_occurrences (id, schedule_id, scheduled_at, timezone, period_start, "
                    "period_end, registration_order, status, schedule_version, created_at, expires_at, access_state) "
                    "VALUES (:id, :schedule_id, now(), 'UTC', now() - interval '1 day', now(), 1, "
                    "'queued', 1, now(), now() + interval '90 days', 'active')"
                ),
                {"id": occurrence_id, "schedule_id": schedule_id},
            )
        command.upgrade(AlembicConfig("alembic.ini"), "head")
        _assert_postgres_constraints_and_indexes(engine)
        inspector = sa.inspect(engine)
        columns = {
            item["name"]: item
            for item in inspector.get_columns("report_template_assets")
        }
        assert columns["object_key"]["nullable"] is True
        assert columns["file_ref_id"]["nullable"] is True
        assert any(
            item["constrained_columns"] == ["file_ref_id"]
            and item["referred_table"] == "file_refs"
            and item["options"].get("ondelete") == "RESTRICT"
            for item in inspector.get_foreign_keys("report_template_assets")
        )
        with engine.begin() as connection:
            original = connection.execute(
                sa.text(
                    "SELECT object_key, file_ref_id FROM report_template_assets WHERE id=:id"
                ),
                {"id": asset_id},
            ).one()
            assert original == ("system/templates/legacy/v1/template.md", None)
            occurrence = connection.execute(
                sa.text(
                    "SELECT schedule_id, status, schedule_version, template_override_id, "
                    "template_override_missing FROM schedule_occurrences WHERE id=:id"
                ),
                {"id": occurrence_id},
            ).one()
            assert str(occurrence.schedule_id) == schedule_id
            assert tuple(occurrence[1:]) == ("queued", 1, None, False)
    finally:
        engine.dispose()
