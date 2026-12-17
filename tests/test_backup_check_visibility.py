"""백업 확인 결과를 보고서 소유자에게만 노출한다."""

from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import issue_session
from app.platform.database.store import UnitOfWork

pytest_plugins = ("tests.test_report_edit_conflicts",)


def test_백업확인_결과는_수신자와_관계없는_사용자에게_노출하지_않는다(
    review_http_case,
):
    runtime, seeded, *_ = review_http_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        recipient = unit_of_work.add(
            "users",
            google_sub=f"backup-recipient-{uuid4()}",
            email=seeded["config"]["recipients"][0]["email"],
            display_name="백업 확인 수신자",
            status="active",
            state_version=0,
        )
        unrelated = unit_of_work.add(
            "users",
            google_sub=f"backup-outsider-{uuid4()}",
            email=f"backup-outsider-{uuid4()}@example.test",
            display_name="관계없는 사용자",
            status="active",
            state_version=0,
        )
        sessions = {
            "owner": issue_session(unit_of_work, seeded["owner_id"]),
            "recipient": issue_session(unit_of_work, recipient["id"]),
            "unrelated": issue_session(unit_of_work, unrelated["id"]),
        }
        unit_of_work.add(
            "backup_checks",
            package_id=None,
            owner_id=seeded["owner_id"],
            owner_company_id=None,
            source_id=None,
            document_id=seeded["report_id"],
            revision_id=seeded["revision_id"],
            pdf_presence="unverified",
            byte_match="unverified",
            json_presence="unverified",
            manifest_presence="unverified",
            integrity="unverified",
            restorability="unverified",
            checked_at=unit_of_work.timestamp,
        )

    app = create_app(runtime.config)
    app.state.runtime = runtime
    path = f"/api/v1/report-revisions/{seeded['revision_id']}/backup-checks"
    with TestClient(app) as client:
        for role, expected_status in (
            ("owner", 200),
            ("recipient", 404),
            ("unrelated", 404),
        ):
            client.cookies.set("haejwo_session", sessions[role])
            response = client.get(path)
            assert response.status_code == expected_status, response.text
            if role == "owner":
                assert response.json()["data"]["items"][0]["pdf_presence"] == (
                    "unverified"
                )
