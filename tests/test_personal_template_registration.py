"""개인 양식 등록에서 업로드 소유권과 확정 경계를 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.settings.template_assets import (
    template_asset_snapshot,
    verify_template_assets,
)
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import LocalStorage, reserve, stage
from tests.fixtures.template_assets import mapped_schema, template_docx
from tests.test_template_ownership import _add_user

SCHEMA = mapped_schema({"title": "개인 양식", "sections": ["summary"]})
ORIGINALS = ("작성 기준".encode(), template_docx())


def _stage_uploads(u, storage, owner, originals=ORIGINALS):
    uploads = []
    for filename, media_type, data in zip(
        ("template.md", "template.docx"),
        (
            "text/markdown",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        originals,
        strict=True,
    ):
        upload = reserve(
            u,
            owner,
            {
                "purpose": "template",
                "size_bytes": len(data),
                "filename": filename,
                "media_type": media_type,
            },
            str(uuid4()),
        )
        stage(u, owner, upload["id"], data, storage)
        uploads.append(upload["id"])
    return {"markdown_upload_id": uploads[0], "docx_upload_id": uploads[1]}


def test_등록은_검증된개인원본을_한트랜잭션에서_양식과저장량에확정한다(
    postgres_database_url, tmp_path
):
    from app.modules.settings.personal_templates import (
        personal_template_uploads,
        register_personal_template,
        verify_personal_template_uploads,
    )

    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner = _add_user(u)
            body = _stage_uploads(u, storage, owner)
            context = personal_template_uploads(u, owner, body)
        verified = verify_personal_template_uploads(storage, context, SCHEMA)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            template = register_personal_template(
                u, owner, "personal_report", 1, SCHEMA, body, storage, verified=verified
            )
            assert template["version"] == 1
            assert u.get("report_templates", template["id"])["owner_id"] == owner
            assert verify_template_assets(
                storage, template_asset_snapshot(u, template["id"], owner)
            ) == dict(zip(("markdown", "docx"), ORIGINALS))
            usage = u.one("storage_usage", owner_id=owner)
            assert usage["reserved_bytes"] == 0
            assert usage["used_bytes"] == sum(map(len, ORIGINALS))
            assert all(
                u.get("upload_reservations", upload_id)["status"] == "committed"
                for upload_id in body.values()
            )
    finally:
        engine.dispose()


def test_타인업로드_중복업로드와_검증후변경된업로드는_등록할수없다(
    postgres_database_url, tmp_path
):
    from app.modules.settings.personal_templates import (
        personal_template_uploads,
        register_personal_template,
        verify_personal_template_uploads,
    )

    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner, stranger = _add_user(u), _add_user(u)
            body = _stage_uploads(u, storage, owner)
            with pytest.raises(AppError):
                personal_template_uploads(u, stranger, body)
            with pytest.raises(AppError):
                personal_template_uploads(
                    u, owner, {**body, "docx_upload_id": body["markdown_upload_id"]}
                )
            context = personal_template_uploads(u, owner, body)
        verified = verify_personal_template_uploads(storage, context, SCHEMA)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            stage(u, owner, body["markdown_upload_id"], ORIGINALS[0], storage)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            with pytest.raises(AppError) as changed:
                register_personal_template(
                    u,
                    owner,
                    "personal_report",
                    1,
                    SCHEMA,
                    body,
                    storage,
                    verified=verified,
                )
            assert changed.value.info["code"] == "INVALID_STATE"
            assert u.rows("report_templates", owner_id=owner) == []
    finally:
        engine.dispose()


def test_같은버전을동시에등록하면_하나만확정되고_나머지업로드는보존된다(
    postgres_database_url, tmp_path
):
    from app.modules.settings.personal_templates import (
        personal_template_uploads,
        register_personal_template,
        verify_personal_template_uploads,
    )

    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner = _add_user(u)
            bodies = [_stage_uploads(u, storage, owner) for _ in range(2)]
            contexts = [personal_template_uploads(u, owner, body) for body in bodies]
        verified = [
            verify_personal_template_uploads(storage, context, SCHEMA)
            for context in contexts
        ]
        barrier = Barrier(2)

        def register(index):
            barrier.wait(timeout=10)
            try:
                with engine.begin() as connection:
                    return register_personal_template(
                        UnitOfWork(connection),
                        owner,
                        "personal_report",
                        1,
                        SCHEMA,
                        bodies[index],
                        storage,
                        verified=verified[index],
                    )["id"]
            except AppError as error:
                return error.info["code"]

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(register, range(2)))
        assert results.count("INVALID_STATE") == 1
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            assert len(u.rows("report_templates", owner_id=owner)) == 1
            assert sorted(
                row["status"] for row in u.rows("upload_reservations", owner_id=owner)
            ) == ["committed", "committed", "staged", "staged"]
    finally:
        engine.dispose()


def test_원본이변조되거나_작성기준이올바르지않으면_양식을등록하지않는다(
    postgres_database_url, tmp_path
):
    from app.modules.settings.personal_templates import (
        personal_template_uploads,
        verify_personal_template_uploads,
    )

    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner = _add_user(u)
            invalid_body = _stage_uploads(u, storage, owner, (b"\xff", ORIGINALS[1]))
            invalid = personal_template_uploads(u, owner, invalid_body)
            valid_body = _stage_uploads(u, storage, owner)
            changed = personal_template_uploads(u, owner, valid_body)
        with pytest.raises(AppError) as invalid_guide:
            verify_personal_template_uploads(storage, invalid, SCHEMA)
        assert invalid_guide.value.info["code"] == "INVALID_CONTENT"
        storage.put(changed[0]["staged_object_key"], b"tampered")
        with pytest.raises(AppError) as tampered:
            verify_personal_template_uploads(storage, changed, SCHEMA)
        assert tampered.value.info["code"] == "INVALID_CONTENT"
        with engine.begin() as connection:
            assert UnitOfWork(connection).rows("report_templates", owner_id=owner) == []
    finally:
        engine.dispose()
