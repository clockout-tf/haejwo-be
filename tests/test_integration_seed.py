"""공식 가상 seed의 양식 원본이 재실행에도 안전한지 검증한다."""

from app.modules.settings.template_assets import (
    template_asset_snapshot,
    verify_template_assets,
)
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.docx_output import DOCX_MAPPING
from app.platform.storage.files import LocalStorage
from scripts.seed import seed


def test_seed는_기존_가상양식에_검증가능한_원본두개를_멱등하게_적재한다(
    postgres_database_url, tmp_path
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path / "storage")
    try:
        seeded = seed(engine, storage)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            template = u.get("report_templates", seeded["template"])
            assert DOCX_MAPPING in template["schema"]
            snapshot = template_asset_snapshot(u, seeded["template"], seeded["author"])
            originals = verify_template_assets(storage, snapshot)
            assert set(originals) == {"markdown", "docx"}
            assert originals["markdown"]
            assert originals["docx"].startswith(b"PK")
            original_rows = u.rows(
                "report_template_assets", template_id=seeded["template"]
            )
            original_keys = {
                row["asset_role"]: row["object_key"] for row in original_rows
            }

        assert seed(engine, storage) == seeded
        # 기존 호출 형태도 계속 허용하고 원본 행을 중복 생성하지 않는다.
        assert seed(engine) == seeded
        with engine.begin() as connection:
            rows = UnitOfWork(connection).rows(
                "report_template_assets", template_id=seeded["template"]
            )
        assert len(rows) == 2
        assert {row["asset_role"]: row["object_key"] for row in rows} == original_keys
    finally:
        engine.dispose()
