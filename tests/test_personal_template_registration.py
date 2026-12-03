"""개인 양식 원본·버전·용량 확정 경계를 검증한다."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.core.exceptions import AppError
from app.modules.settings.personal_templates import (
    register_personal_template,
    verify_personal_template,
)
from app.modules.settings.template_assets import (
    template_asset_snapshot,
    verify_template_assets,
)
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.storage.files import MAX_QUOTA, LocalStorage
from tests.fixtures.template_assets import mapped_schema, template_docx
from tests.test_template_ownership import _add_user

SCHEMA = mapped_schema({"title": "개인 양식", "sections": ["summary"]})
ORIGINALS = ("작성 기준".encode(), template_docx())


def _verify(storage):
    return verify_personal_template(storage, json.dumps(SCHEMA), *ORIGINALS)


def test_검증한두원본은_양식과소유자저장량에_같은트랜잭션으로확정된다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            owner = _add_user(UnitOfWork(connection))
        verified = _verify(storage)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            template = register_personal_template(u, owner, storage, verified)
            assert u.get("report_templates", template["id"])["owner_id"] == owner
            assert verify_template_assets(
                storage, template_asset_snapshot(u, template["id"], owner)
            ) == dict(zip(("markdown", "docx"), ORIGINALS))
            assert u.one("storage_usage", owner_id=owner)["used_bytes"] == sum(
                map(len, ORIGINALS)
            )
    finally:
        engine.dispose()


def test_동시버전등록은_서로다른버전으로확정되고_기존원본을보존한다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            owner = _add_user(UnitOfWork(connection))
        initial = _verify(storage)
        with engine.begin() as connection:
            old = register_personal_template(
                UnitOfWork(connection), owner, storage, initial
            )
        verified = [_verify(storage), _verify(storage)]
        barrier = Barrier(2)

        def register(index):
            barrier.wait(timeout=10)
            with engine.begin() as connection:
                return register_personal_template(
                    UnitOfWork(connection),
                    owner,
                    storage,
                    verified[index],
                    previous_id=old["id"],
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(register, range(2)))
        assert {result["version"] for result in results} == {2, 3}
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            assert verify_template_assets(
                storage, template_asset_snapshot(u, old["id"], owner)
            ) == dict(zip(("markdown", "docx"), ORIGINALS))
    finally:
        engine.dispose()


def test_타인양식에_새버전을추가할수없다(postgres_database_url, tmp_path):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner, stranger = _add_user(u), _add_user(u)
        first, second = _verify(storage), _verify(storage)
        with engine.begin() as connection:
            old = register_personal_template(
                UnitOfWork(connection), owner, storage, first
            )
        with pytest.raises(AppError) as denied:
            with engine.begin() as connection:
                register_personal_template(
                    UnitOfWork(connection),
                    stranger,
                    storage,
                    second,
                    previous_id=old["id"],
                )
        assert denied.value.info["code"] == "RESOURCE_NOT_FOUND"
        with engine.begin() as connection:
            assert (
                UnitOfWork(connection).rows("report_templates", owner_id=stranger) == []
            )
    finally:
        engine.dispose()


def test_원본이유효하지않거나_저장량을넘으면_양식을확정하지않는다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            owner = _add_user(u)
            u.add(
                "storage_usage",
                owner_id=owner,
                used_bytes=MAX_QUOTA - len(ORIGINALS[0]),
                reserved_bytes=0,
            )
        with pytest.raises(AppError) as invalid:
            verify_personal_template(storage, json.dumps(SCHEMA), b"\xff", ORIGINALS[1])
        assert invalid.value.info["code"] == "INVALID_CONTENT"
        verified = _verify(storage)
        with pytest.raises(AppError) as quota:
            with engine.begin() as connection:
                register_personal_template(
                    UnitOfWork(connection), owner, storage, verified
                )
        assert quota.value.info["code"] == "STORAGE_QUOTA_EXCEEDED"
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.rows("report_templates", owner_id=owner) == []
            assert u.one("storage_usage", owner_id=owner)[
                "used_bytes"
            ] == MAX_QUOTA - len(ORIGINALS[0])
    finally:
        engine.dispose()
