"""PostgreSQL과 FastAPI에서 대시보드 요청 조회를 검증한다."""

from uuid import uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.bootstrap import Runtime
from app.core.config import Config
from app.main import create_app
from app.modules.auth.service import issue_session
from app.modules.reminder import create_request
from app.modules.settings.service import initialize
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork


def test_로그인한_사용자의_열린_요청이_대시보드에_포함된다(
    postgres_database_url, tmp_path, validate_pdf_test_fonts
):
    regular, bold = validate_pdf_test_fonts
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
        document_index_backend="memory",
        storage_dir=tmp_path / "storage",
        session_secret="dashboard-open-request-test-secret",
        origin="http://testserver",
        pdf_font_regular=regular,
        pdf_font_bold=bold,
    )
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    user_id = str(uuid4())
    subject_id = str(uuid4())

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "users",
            id=user_id,
            google_sub=f"dashboard-user-{user_id}",
            email=f"{user_id}@example.test",
            display_name="대시보드 사용자",
            status="active",
            state_version=1,
        )
        initialize(u, user_id)
        request = create_request(u, user_id, None, "input_recovery", subject_id)
        session = issue_session(u, user_id)

    runtime = Runtime(config)
    app = create_app(config)
    app.state.runtime = runtime

    try:
        with TestClient(app) as client:
            client.cookies.set("haejwo_session", session)
            response = client.get("/api/v1/dashboard")
    finally:
        runtime.engine.dispose()
        engine.dispose()

    assert response.status_code == 200
    checklist = response.json()["data"]["checklist"]
    assert any(item["id"] == request["id"] for item in checklist)
    item = next(item for item in checklist if item["id"] == request["id"])
    assert item["status"] == "open"
