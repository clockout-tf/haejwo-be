"""운영자 양식 등록과 중단 자산 복구를 검증한다."""

import hashlib

import pytest
from botocore.exceptions import ClientError

from app.core.exceptions import AppError
from app.modules.settings.templates import (
    cleanup_unlinked_template_asset,
    register_template,
)
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage
from tests.fixtures.template_assets import (
    mapped_schema,
    s3_with_failed_reads,
    template_docx,
)

SCHEMA = {"title": "Operator report", "sections": ["summary"]}
MARKDOWN = b"# Synthetic operator guide\n"
DOCX = template_docx()
MAPPED_SCHEMA = mapped_schema(SCHEMA)


def _version(
    u: UnitOfWork,
    key: str,
    version: int,
    *,
    enabled: bool = False,
    schema: dict | None = None,
):
    return u.add(
        "report_templates",
        template_key=key,
        owner_id=None,
        version=version,
        schema=schema or SCHEMA,
        enabled=enabled,
    )


def test_assetless공용버전은_동일정의의_원본쌍을_기존행에_연결한다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "objects")
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            legacy = _version(u, "legacy_report", 3, schema=MAPPED_SCHEMA)
            template_id = legacy["id"]
            created_at = legacy["created_at"]

            result = register_template(
                u,
                "legacy_report",
                3,
                MAPPED_SCHEMA,
                markdown_data=MARKDOWN,
                docx_data=DOCX,
                storage=storage,
            )

            current = u.get("report_templates", template_id)
            assets = {
                row["asset_role"]: row
                for row in u.rows("report_template_assets", template_id=template_id)
            }
            assert result["id"] == template_id
            assert current["version"] == 3
            assert current["created_at"] == created_at
            assert current["schema"] == MAPPED_SCHEMA
            assert current["enabled"] is False
            assert set(assets) == {"markdown", "docx"}
            assert assets["markdown"]["object_key"] == (
                "system/templates/legacy_report/v3/template.md"
            )
            assert assets["markdown"]["sha256"] == hashlib.sha256(MARKDOWN).hexdigest()
            assert assets["markdown"]["size_bytes"] == len(MARKDOWN)
            assert assets["docx"]["sha256"] == hashlib.sha256(DOCX).hexdigest()
            assert assets["docx"]["size_bytes"] == len(DOCX)

            retry = register_template(
                u,
                "legacy_report",
                3,
                MAPPED_SCHEMA,
                markdown_data=MARKDOWN,
                docx_data=DOCX,
                storage=storage,
            )
            assert retry["id"] == template_id
            assert len(u.rows("report_template_assets", template_id=template_id)) == 2
    finally:
        engine.dispose()


def test_요청보다_높은_버전이_있으면_명시적_등록을_실패시킨다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "objects")
    try:
        with engine.begin() as connection:
            higher = register_template(
                UnitOfWork(connection),
                "versioned_report",
                3,
                MAPPED_SCHEMA,
                markdown_data=MARKDOWN,
                docx_data=DOCX,
                storage=storage,
            )

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            with pytest.raises(AppError) as conflict:
                register_template(
                    u,
                    "versioned_report",
                    2,
                    MAPPED_SCHEMA,
                    markdown_data=MARKDOWN,
                    docx_data=DOCX,
                    storage=storage,
                )

            assert conflict.value.info["code"] == "INVALID_STATE"
            versions = u.rows(
                "report_templates", template_key="versioned_report", owner_id=None
            )
            assert [(row["version"], row["id"]) for row in versions] == [
                (3, higher["id"])
            ]
    finally:
        engine.dispose()


def test_기존자산없는버전은_정의가다르면_원본을_연결하지않는다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "objects")
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            legacy = _version(u, "changed_report", 1)
            changed_schema = {"title": "Changed title", "sections": ["summary"]}

            with pytest.raises(AppError) as conflict:
                register_template(
                    u,
                    "changed_report",
                    1,
                    mapped_schema(changed_schema),
                    markdown_data=MARKDOWN,
                    docx_data=DOCX,
                    storage=storage,
                )

            assert conflict.value.info["code"] == "IDEMPOTENCY_CONFLICT"
            assert u.get("report_templates", legacy["id"])["schema"] == SCHEMA
            assert u.rows("report_template_assets", template_id=legacy["id"]) == []
            assert (
                storage.read_if_exists("system/templates/changed_report/v1/template.md")
                is None
            )
    finally:
        engine.dispose()


def test_등록의_원본읽기권한오류는_제공자원문없이_매핑된다(
    postgres_database_url, tmp_path
):
    class DeniedReadStorage(LocalStorage):
        def read_if_exists(self, key: str) -> bytes | None:
            storage = s3_with_failed_reads(
                ClientError(
                    {
                        "Error": {"Code": "AccessDenied", "Message": "hidden detail"},
                        "ResponseMetadata": {"HTTPStatusCode": 403},
                    },
                    "GetObject",
                )
            )
            return storage.read_if_exists(key)

    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = DeniedReadStorage(tmp_path / "objects")
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            with pytest.raises(AppError) as denied:
                register_template(
                    u,
                    "denied_read_report",
                    1,
                    MAPPED_SCHEMA,
                    markdown_data=MARKDOWN,
                    docx_data=DOCX,
                    storage=storage,
                )

            assert denied.value.info["code"] == "INTEGRATION_UNAVAILABLE"
            assert denied.value.info["retryable"] is False
            assert denied.value.info["resolution_owner"] == "backend"
            assert "hidden detail" not in denied.value.info["message"]
            assert u.one("report_templates", template_key="denied_read_report") is None
    finally:
        engine.dispose()


def test_자산행쌍추가가_실패하면_기존행을_활성화하지않고_재시도할수있다(
    postgres_database_url, tmp_path
):
    class FailSecondAssetWrite(UnitOfWork):
        asset_writes = 0

        def add(self, name, **values):
            if name == "report_template_assets":
                self.asset_writes += 1
                if self.asset_writes == 2:
                    raise OSError("synthetic database write failure")
            return super().add(name, **values)

    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "objects")
    markdown_key = "system/templates/atomic_report/v1/template.md"
    docx_key = "system/templates/atomic_report/v1/template.docx"
    try:
        with engine.begin() as connection:
            legacy = _version(
                UnitOfWork(connection), "atomic_report", 1, schema=MAPPED_SCHEMA
            )
            template_id = legacy["id"]
            created_at = legacy["created_at"]

        with pytest.raises(OSError):
            with engine.begin() as connection:
                register_template(
                    FailSecondAssetWrite(connection),
                    "atomic_report",
                    1,
                    MAPPED_SCHEMA,
                    markdown_data=MARKDOWN,
                    docx_data=DOCX,
                    storage=storage,
                )

        assert storage.read(markdown_key) == MARKDOWN
        assert storage.read(docx_key) == DOCX
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            current = u.get("report_templates", template_id)
            assert current["id"] == template_id
            assert current["created_at"] == created_at
            assert current["enabled"] is False
            assert u.rows("report_template_assets", template_id=template_id) == []

            result = register_template(
                u,
                "atomic_report",
                1,
                MAPPED_SCHEMA,
                markdown_data=MARKDOWN,
                docx_data=DOCX,
                storage=storage,
            )
            assert result["id"] == template_id
            assert len(u.rows("report_template_assets", template_id=template_id)) == 2
            assert u.get("report_templates", template_id)["enabled"] is False
    finally:
        engine.dispose()


def test_부분업로드는_동일바이트재시도로_마무리한다(postgres_database_url, tmp_path):
    class FailDocxOnce(LocalStorage):
        fail = True

        def put_if_absent(self, key, data):
            if self.fail and key.endswith("template.docx"):
                self.fail = False
                raise OSError("synthetic transient storage failure")
            return super().put_if_absent(key, data)

    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = FailDocxOnce(tmp_path / "objects")
    markdown_key = "system/templates/resume_report/v1/template.md"
    docx_key = "system/templates/resume_report/v1/template.docx"
    try:
        with engine.begin() as connection:
            legacy = _version(
                UnitOfWork(connection), "resume_report", 1, schema=MAPPED_SCHEMA
            )
            template_id = legacy["id"]
            created_at = legacy["created_at"]
        with pytest.raises(OSError):
            with engine.begin() as connection:
                register_template(
                    UnitOfWork(connection),
                    "resume_report",
                    1,
                    MAPPED_SCHEMA,
                    markdown_data=MARKDOWN,
                    docx_data=DOCX,
                    storage=storage,
                )

        assert storage.read(markdown_key) == MARKDOWN
        assert storage.read_if_exists(docx_key) is None
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            current = u.get("report_templates", template_id)
            assert current["created_at"] == created_at
            assert current["enabled"] is False
            assert u.rows("report_template_assets", template_id=template_id) == []
            result = register_template(
                u,
                "resume_report",
                1,
                MAPPED_SCHEMA,
                markdown_data=MARKDOWN,
                docx_data=DOCX,
                storage=storage,
            )
            assert result["id"] == template_id
            assert u.get("report_templates", template_id)["enabled"] is False
            assert len(u.rows("report_template_assets", template_id=template_id)) == 2
        assert storage.read(markdown_key) == MARKDOWN
        assert storage.read(docx_key) == DOCX
    finally:
        engine.dispose()


def test_미연결자산정리는_확인한바이트만_삭제하고_등록자산은_보존한다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "objects")
    markdown_key = "system/templates/cleanup_report/v1/template.md"
    docx_key = "system/templates/cleanup_report/v1/template.docx"
    try:
        storage.put_if_absent(markdown_key, MARKDOWN)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            with pytest.raises(AppError) as unconfirmed:
                cleanup_unlinked_template_asset(
                    u,
                    "cleanup_report",
                    1,
                    SCHEMA,
                    "markdown",
                    MARKDOWN,
                    storage,
                    confirmed=False,
                )
            assert unconfirmed.value.info["code"] == "VALIDATION_ERROR"
            assert storage.read(markdown_key) == MARKDOWN
            with pytest.raises(AppError) as mismatch:
                cleanup_unlinked_template_asset(
                    u,
                    "cleanup_report",
                    1,
                    SCHEMA,
                    "markdown",
                    b"different expected bytes",
                    storage,
                    confirmed=True,
                )
            assert mismatch.value.info["code"] == "IDEMPOTENCY_CONFLICT"
            assert storage.read(markdown_key) == MARKDOWN
            assert (
                cleanup_unlinked_template_asset(
                    u,
                    "cleanup_report",
                    1,
                    SCHEMA,
                    "markdown",
                    MARKDOWN,
                    storage,
                    confirmed=True,
                )
                is True
            )
            assert storage.read_if_exists(markdown_key) is None
            assert (
                cleanup_unlinked_template_asset(
                    u,
                    "cleanup_report",
                    1,
                    SCHEMA,
                    "markdown",
                    MARKDOWN,
                    storage,
                    confirmed=True,
                )
                is False
            )

            template = _version(u, "cleanup_report", 1)
            storage.put_if_absent(docx_key, DOCX)
            u.add(
                "report_template_assets",
                template_id=template["id"],
                asset_role="docx",
                object_key=docx_key,
                filename="template.docx",
                media_type=(
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                ),
                sha256=hashlib.sha256(DOCX).hexdigest(),
                size_bytes=len(DOCX),
            )
            storage.put_if_absent(markdown_key, MARKDOWN)
            with pytest.raises(AppError) as linked:
                cleanup_unlinked_template_asset(
                    u,
                    "cleanup_report",
                    1,
                    SCHEMA,
                    "markdown",
                    MARKDOWN,
                    storage,
                    confirmed=True,
                )
            assert linked.value.info["code"] == "IDEMPOTENCY_CONFLICT"
            assert storage.read(markdown_key) == MARKDOWN
            assert storage.read(docx_key) == DOCX
    finally:
        engine.dispose()
