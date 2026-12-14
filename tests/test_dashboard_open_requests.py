"""PostgreSQL과 FastAPI에서 대시보드 요청 조회를 검증한다."""

from datetime import timedelta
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


def test_대시보드와_동기화는_본인의_현재_업무와_열린_요청을_반환한다(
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
    other_user_id = str(uuid4())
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
        workflow_id, run_id = str(uuid4()), str(uuid4())
        u.add("workflows", id=workflow_id, owner_id=user_id, start_key=str(uuid4()))
        u.add(
            "workflow_runs",
            id=run_id,
            workflow_id=workflow_id,
            owner_id=user_id,
            kind="initial",
            status="editing",
            settings_snapshot={},
            period_start=u.timestamp,
            period_end=u.timestamp + timedelta(days=1),
            state_version=1,
        )
        u.add("active_slots", owner_id=user_id, run_id=run_id, acquired_at=u.timestamp)
        u.add(
            "report_templates",
            template_key="named",
            version=1,
            schema={"title": "사용할 양식"},
            enabled=True,
        )
        u.add(
            "report_templates",
            template_key="fallback",
            version=1,
            schema={},
            enabled=True,
        )
        u.add(
            "report_templates",
            template_key="disabled",
            version=1,
            schema={"title": "사용 중지"},
            enabled=False,
        )
        request = create_request(u, user_id, None, "input_recovery", subject_id)
        closed = create_request(u, user_id, None, "input_recovery", str(uuid4()))
        u.change("requests", {"id": closed["id"]}, status="closed")
        u.add(
            "users",
            id=other_user_id,
            google_sub=f"dashboard-other-{other_user_id}",
            email=f"{other_user_id}@example.test",
            display_name="다른 사용자",
            status="active",
            state_version=1,
        )
        initialize(u, other_user_id)
        other_request = create_request(
            u, other_user_id, None, "input_recovery", str(uuid4())
        )
        session = issue_session(u, user_id)

    runtime = Runtime(config)
    app = create_app(config)
    app.state.runtime = runtime

    try:
        with TestClient(app) as client:
            client.cookies.set("haejwo_session", session)
            response = client.get("/api/v1/dashboard")
            sync_response = client.get("/api/v1/sync")
    finally:
        runtime.engine.dispose()
        engine.dispose()

    assert response.status_code == 200
    checklist = response.json()["data"]["checklist"]
    assert any(item["id"] == request["id"] for item in checklist)
    item = next(item for item in checklist if item["id"] == request["id"])
    assert item["status"] == "open"
    assert {item["id"] for item in checklist} == {request["id"]}
    assert closed["id"] not in {item["id"] for item in checklist}
    assert other_request["id"] not in {item["id"] for item in checklist}
    assert sync_response.status_code == 200
    sync_data = sync_response.json()["data"]
    dashboard_data = response.json()["data"]
    assert sync_data["requests"] == checklist
    assert dashboard_data["active_run"]["id"] == run_id
    assert sync_data["active_run"] == dashboard_data["active_run"]
    assert dashboard_data["active_run"]["input_modes"] == ["direct"]
    assert {
        row["template_key"]: row["title"] for row in dashboard_data["templates"]
    } == {
        "named": "사용할 양식",
        "fallback": "fallback",
    }
