"""공용·개인 양식의 소유 범위와 자산 관계를 검증한다."""

import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy.exc import IntegrityError

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.auth import begin_withdrawal
from app.modules.lifecycle.deletion import impact
from app.modules.lifecycle.purge import withdraw
from app.modules.settings import service as settings
from app.modules.settings.service import (
    initialize,
)
from app.modules.settings.template_assets import TEMPLATE_ASSETS
from app.modules.settings.templates import read_template_asset, register_template
from app.modules.workflow import service as workflow
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage, create_ref
from tests.fixtures.template_assets import mapped_schema, template_docx


def _add_user(u: UnitOfWork) -> str:
    user_id = str(uuid4())
    u.add(
        "users",
        id=user_id,
        google_sub=f"template-user-{user_id}",
        email=f"{user_id}@example.test",
        display_name="양식 사용자",
        status="active",
        state_version=1,
    )
    initialize(u, user_id)
    return user_id


def _add_template(
    u: UnitOfWork, key: str, *, owner_id: str | None = None, enabled: bool = True
) -> dict:
    return u.add(
        "report_templates",
        owner_id=owner_id,
        template_key=key,
        version=1,
        schema={"title": key, "sections": ["summary"]},
        enabled=enabled,
    )


def test_양식목록_상세조회와_즉시실행은_공용또는_소유자양식만허용한다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    storage = LocalStorage(tmp_path)
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner = _add_user(u)
            other = _add_user(u)
            public = _add_template(u, "weekly_report")
            private = _add_template(u, "weekly_report", owner_id=owner)
            other_private = _add_template(u, "weekly_report", owner_id=other)
            for role, content in (("markdown", b"guide"), ("docx", template_docx())):
                filename, media_type = TEMPLATE_ASSETS[role]
                ref = create_ref(
                    u,
                    storage,
                    owner,
                    "report_template",
                    private["id"],
                    filename,
                    media_type,
                    content,
                )
                u.add(
                    "report_template_assets",
                    template_id=private["id"],
                    asset_role=role,
                    file_ref_id=ref["id"],
                    filename=filename,
                    media_type=media_type,
                    sha256=hashlib.sha256(content).hexdigest(),
                    size_bytes=len(content),
                )

            mapping = {"layout": "private-template-layout"}
            u.change(
                "report_templates",
                {"id": private["id"]},
                schema={**private["schema"], "x-docx-mapping": mapping},
            )

            available = {row["id"]: row for row in settings.enabled_templates(u, owner)}
            assert set(available) == {public["id"], private["id"]}
            assert available[private["id"]]["schema"] == private["schema"]
            detail = settings.get_template(
                u, owner, {}, {"template_id": private["id"]}, {}, None
            )
            assert detail["id"] == private["id"]
            assert detail["schema"] == private["schema"]
            stored = settings.template_by_id(u, private["id"], owner)
            assert stored["schema"]["x-docx-mapping"] == mapping
            with pytest.raises(AppError) as denied:
                settings.get_template(
                    u, owner, {}, {"template_id": other_private["id"]}, {}, None
                )
            assert denied.value.info["code"] == "RESOURCE_NOT_FOUND"
            assert settings.template_if_enabled(u, other_private["id"], owner) is None
            assert settings.template_if_enabled(u, public["id"], owner) == public
            app = SimpleNamespace(config=Config(_env_file=None))
            updated = settings.update_settings(
                u,
                owner,
                {
                    "expected_settings_version": 1,
                    "defaults": {"template_id": private["id"]},
                },
                {},
                {},
                app,
            )
            assert updated["defaults"]["template_id"] == private["id"]
            with pytest.raises(AppError) as denied:
                settings.update_settings(
                    u,
                    owner,
                    {
                        "expected_settings_version": 2,
                        "defaults": {"template_id": other_private["id"]},
                    },
                    {},
                    {},
                    app,
                )
            assert denied.value.info["code"] == "RESOURCE_NOT_FOUND"
            schedule = workflow.schedule_values(
                u,
                owner,
                {
                    "timezone": "Asia/Seoul",
                    "frequency": "daily",
                    "period_rule": {},
                    "enabled": True,
                    "defaults": {"template_id": private["id"]},
                    "local_time": "09:00",
                },
            )
            assert schedule["settings_ref"]["template_id"] == private["id"]
            with pytest.raises(AppError) as denied:
                workflow.schedule_values(
                    u,
                    owner,
                    {
                        "timezone": "Asia/Seoul",
                        "frequency": "daily",
                        "period_rule": {},
                        "enabled": True,
                        "defaults": {"template_id": other_private["id"]},
                        "local_time": "09:00",
                    },
                )
            assert denied.value.info["code"] == "RESOURCE_NOT_FOUND"

            runtime = type("Runtime", (), {"command_key": "template-owner-test"})()
            with pytest.raises(AppError) as denied:
                workflow.start(
                    u,
                    owner,
                    {
                        "template_id": other_private["id"],
                        "input_modes": ["direct"],
                        "source_ids": [],
                    },
                    {},
                    {},
                    runtime,
                )
            assert denied.value.info["code"] == "RESOURCE_NOT_FOUND"
            run = workflow.start(
                u,
                owner,
                {
                    "template_id": private["id"],
                    "input_modes": ["direct"],
                    "source_ids": [],
                },
                {},
                {},
                runtime,
            )["run"]
            assert run["template_id"] == private["id"]
    finally:
        engine.dispose()


def test_양식버전은_공용과_사용자별로유일하고_자산은_버전별역할과_키가유일하다(
    postgres_database_url,
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner = _add_user(u)
            another = _add_user(u)
            public = _add_template(u, "meeting_minutes")
            private = _add_template(u, "meeting_minutes", owner_id=owner)
            other_private = _add_template(u, "meeting_minutes", owner_id=another)
            asset = u.add(
                "report_template_assets",
                template_id=private["id"],
                asset_role="markdown",
                object_key="system/templates/private/v1/template.md",
                filename="template.md",
                media_type="text/markdown",
                sha256="a" * 64,
                size_bytes=1,
            )
            assert asset["template_id"] == private["id"]
            assert public["owner_id"] is None
            assert other_private["owner_id"] == another

            with pytest.raises(IntegrityError):
                with connection.begin_nested():
                    _add_template(u, "meeting_minutes")
            with pytest.raises(IntegrityError):
                with connection.begin_nested():
                    _add_template(u, "meeting_minutes", owner_id=owner)
            with pytest.raises(IntegrityError):
                with connection.begin_nested():
                    u.add(
                        "report_template_assets",
                        template_id=private["id"],
                        asset_role="markdown",
                        object_key="another-key.md",
                        filename="another.md",
                        media_type="text/markdown",
                        sha256="b" * 64,
                        size_bytes=2,
                    )
            with pytest.raises(IntegrityError):
                with connection.begin_nested():
                    u.add(
                        "report_template_assets",
                        template_id=other_private["id"],
                        asset_role="markdown",
                        object_key="system/templates/private/v1/template.md",
                        filename="template.md",
                        media_type="text/markdown",
                        sha256="c" * 64,
                        size_bytes=3,
                    )
    finally:
        engine.dispose()


def test_0014는_기존공용양식의_ID와버전을_유지하고_자산행은_소급생성하지않는다(
    postgres_database_url, monkeypatch
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        _add_user(u)
        legacy = _add_template(u, "legacy_weekly")
        connection.execute(
            sa.text(
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO alembic_version (version_num) "
                "VALUES ('0013_service_operator_grants')"
            )
        )
        connection.execute(sa.text("DROP TABLE report_template_assets"))
        connection.execute(sa.text("DROP INDEX uq_report_templates_public_version"))
        connection.execute(sa.text("DROP INDEX uq_report_templates_owner_version"))
        connection.execute(sa.text("DROP INDEX ix_report_templates_owner_id"))
        connection.execute(
            sa.text(
                "ALTER TABLE report_templates "
                "DROP CONSTRAINT fk_report_templates_owner_id"
            )
        )
        connection.execute(sa.text("ALTER TABLE report_templates DROP COLUMN owner_id"))
        connection.execute(
            sa.text(
                "ALTER TABLE report_templates ADD CONSTRAINT "
                "uq_report_templates_legacy_version UNIQUE (template_key, version)"
            )
        )

    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    command.upgrade(AlembicConfig("alembic.ini"), "0014_report_template_ownership")

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        migrated = u.get("report_templates", legacy["id"])
        assert migrated["owner_id"] is None
        assert migrated["version"] == legacy["version"]
        assert (
            connection.execute(
                sa.text(
                    "SELECT count(*) FROM report_template_assets WHERE template_id = :id"
                ),
                {"id": legacy["id"]},
            ).scalar_one()
            == 0
        )
        indexes = {
            index["name"]
            for index in sa.inspect(connection).get_indexes("report_templates")
        }
        assert "uq_report_templates_public_version" in indexes
        assert "uq_report_templates_owner_version" in indexes
        version = connection.execute(sa.text("SELECT version_num FROM alembic_version"))
        assert version.scalar_one() == "0014_report_template_ownership"
    engine.dispose()


def test_개인양식과_원본자산은_계정영향에포함되고_탈퇴시_소유자FK와_객체삭제가정리된다(
    postgres_database_url,
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    object_key = "private-template-original.docx"
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner = _add_user(u)
            template = _add_template(u, "personal_report", owner_id=owner)
            asset = u.add(
                "report_template_assets",
                template_id=template["id"],
                asset_role="docx",
                object_key=object_key,
                filename="template.docx",
                media_type=(
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                ),
                sha256="d" * 64,
                size_bytes=1,
            )
            affected = impact(u, owner, "account", owner, "account")
            assert ("report_template", template["id"]) in {
                (item["kind"], item["id"]) for item in affected
            }
            assert ("report_template_asset", asset["id"]) in {
                (item["kind"], item["id"]) for item in affected
            }

            begin_withdrawal(u, owner)
            withdraw(u, None, owner)

            assert u.one("users", id=owner, live=False) is None
            assert u.one("report_templates", id=template["id"], live=False) is None
            assert u.one("report_template_assets", id=asset["id"], live=False) is None
            assert u.one("pending_object_deletions", object_key=object_key) is not None
    finally:
        engine.dispose()


def test_신규양식등록은_두원본을_검증하고_부분업로드를_덮어쓰지않고_재개한다(
    postgres_database_url, tmp_path
):
    class CountingStorage(LocalStorage):
        def __init__(self, root):
            super().__init__(root)
            self.put_keys = []

        def put_if_absent(self, key, data):
            self.put_keys.append(key)
            return super().put_if_absent(key, data)

    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = CountingStorage(tmp_path / "template-assets")
    schema = mapped_schema({"title": "Operator report", "sections": ["summary"]})
    markdown_data = b"# Synthetic approved guide\n"
    docx_data = template_docx()
    markdown_key = "system/templates/operator_report/v1/template.md"
    docx_key = "system/templates/operator_report/v1/template.docx"
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            storage.put_if_absent(markdown_key, markdown_data)
            result = register_template(
                u,
                "operator_report",
                1,
                schema,
                markdown_data=markdown_data,
                docx_data=docx_data,
                storage=storage,
            )
            template_id = result["id"]
            assets = {
                row["asset_role"]: row
                for row in u.rows("report_template_assets", template_id=template_id)
            }
            assert set(assets) == {"markdown", "docx"}
            assert assets["markdown"]["object_key"] == markdown_key
            assert assets["docx"]["object_key"] == docx_key
            assert assets["markdown"]["size_bytes"] == len(markdown_data)
            assert storage.read(markdown_key) == markdown_data
            assert storage.read(docx_key) == docx_data
            assert (
                register_template(
                    u,
                    "operator_report",
                    1,
                    schema,
                    markdown_data=markdown_data,
                    docx_data=docx_data,
                    storage=storage,
                )["id"]
                == template_id
            )
            assert register_template(u, "operator_report", 1, schema)["id"] == (
                template_id
            )
            assert storage.put_keys.count(markdown_key) == 2
            assert storage.put_keys.count(docx_key) == 1
            with pytest.raises(AppError) as denied:
                register_template(u, "operator_report", 2, schema)
            assert denied.value.info["code"] == "VALIDATION_ERROR"

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner = _add_user(u)
            assert (
                read_template_asset(u, template_id, owner, "markdown", storage)
                == markdown_data
            )
            storage.put(markdown_key, b"tampered guide")
            with pytest.raises(AppError) as invalid:
                read_template_asset(u, template_id, owner, "markdown", storage)
            assert invalid.value.info["code"] == "INVALID_STATE"
    finally:
        engine.dispose()


def test_원본키충돌은_기존바이트를_유지하고_소유자외_읽기를_거부한다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "template-assets")
    schema = mapped_schema({"title": "Private report", "sections": ["summary"]})
    markdown_data = b"# Private guide\n"
    docx_data = template_docx()
    markdown_key = "system/templates/private_report/v1/template.md"
    conflict_bytes = b"someone else's bytes"
    storage.put_if_absent(markdown_key, conflict_bytes)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            with pytest.raises(AppError) as conflict:
                register_template(
                    u,
                    "private_report",
                    1,
                    schema,
                    markdown_data=markdown_data,
                    docx_data=docx_data,
                    storage=storage,
                )
            assert conflict.value.info["code"] == "IDEMPOTENCY_CONFLICT"
            assert storage.read(markdown_key) == conflict_bytes
            assert (
                u.one("report_templates", template_key="private_report", owner_id=None)
                is None
            )

            owner = _add_user(u)
            other = _add_user(u)
            private = _add_template(u, "user_private_report", owner_id=owner)
            data = b"owner only"
            ref = create_ref(
                u,
                storage,
                owner,
                "report_template",
                private["id"],
                "template.md",
                "text/markdown",
                data,
            )
            u.add(
                "report_template_assets",
                template_id=private["id"],
                asset_role="markdown",
                file_ref_id=ref["id"],
                filename="template.md",
                media_type="text/markdown",
                sha256=hashlib.sha256(data).hexdigest(),
                size_bytes=len(data),
            )
            assert (
                read_template_asset(u, private["id"], owner, "markdown", storage)
                == data
            )
            with pytest.raises(AppError) as denied:
                read_template_asset(u, private["id"], other, "markdown", storage)
            assert denied.value.info["code"] == "RESOURCE_NOT_FOUND"
    finally:
        engine.dispose()


def test_로컬저장은_공용양식자산경로와_기존단일키만_허용한다(tmp_path):
    storage = LocalStorage(tmp_path / "template-assets")
    template_key = "system/templates/operator_report/v2/template.md"
    storage.put_if_absent(template_key, b"synthetic")
    storage.put("existing-flat-key", b"legacy")

    assert storage.read(template_key) == b"synthetic"
    assert storage.read("existing-flat-key") == b"legacy"
    with pytest.raises(AppError):
        storage.put("users/owner/private.docx", b"private")
    with pytest.raises(AppError):
        storage.put("system/templates/../escape/v2/template.md", b"escape")
