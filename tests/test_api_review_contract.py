"""보고서 검토 요청·반려의 HTTP 계약을 검증한다."""

from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.report import service as report_service
from app.platform.database.store import UnitOfWork
from app.use_cases import report_flow, review_flow
from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ("tests.test_report_edit_conflicts",)


def test_닉네임검색결과로_독립검토자를_지정하고_검토를_완료한다(
    review_http_case, isolated_redis_url
):
    runtime, seeded, outputs, _, post = review_http_case
    runtime.config.redis_url = isolated_redis_url
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        for user_id, nickname in (
            (seeded["owner_id"], "보고서작성자"),
            (seeded["reviewer_id"], "독립검토자"),
        ):
            unit_of_work.change(
                "users",
                {"id": user_id},
                nickname=nickname,
                nickname_key=nickname,
            )
        unit_of_work.remove("review_assignments", workflow_id=seeded["workflow_id"])
        assert (
            unit_of_work.one("review_assignments", workflow_id=seeded["workflow_id"])
            is None
        )
        sessions = {
            role: issue_session(unit_of_work, seeded[f"{role}_id"])
            for role in ("owner", "reviewer")
        }
        outsider_id = str(uuid4())
        unit_of_work.add(
            "users",
            id=outsider_id,
            google_sub=f"review-contract-{outsider_id}",
            email=f"{outsider_id}@example.test",
            display_name="다른 사용자",
            status="active",
            state_version=0,
        )
        sessions["outsider"] = issue_session(unit_of_work, outsider_id)
    app = create_app(runtime.config)
    app.state.runtime = runtime

    def headers(session):
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, session),
            "Idempotency-Key": str(uuid4()),
        }

    with TestClient(app) as client:
        owner = sessions["owner"]
        client.cookies.set("haejwo_session", owner)
        lookup = client.get(
            "/api/v1/reviewers/lookup", params={"nickname": "독립검토자"}
        )
        assert lookup.status_code == 200, lookup.json()
        reviewer_id = lookup.json()["data"]["user_id"]
        assert reviewer_id == seeded["reviewer_id"]

        reviewer = sessions["reviewer"]
        client.cookies.set("haejwo_session", reviewer)
        assignment_body = {
            "reviewer_id": reviewer_id,
            "expected_revision_id": seeded["revision_id"],
        }
        assert_error(
            client.put(
                f"/api/v1/reports/{seeded['report_id']}/reviewer",
                json=assignment_body,
                headers=headers(reviewer),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        assert_error(
            client.post(
                f"/api/v1/report-revisions/{seeded['revision_id']}/outputs",
                json={"expected_revision_id": seeded["revision_id"]},
                headers=headers(reviewer),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", sessions["owner"])
        assert_error(
            client.put(
                f"/api/v1/reports/{seeded['report_id']}/reviewer",
                json={**assignment_body, "expected_revision_id": str(uuid4())},
                headers=headers(sessions["owner"]),
            ),
            409,
            "REVISION_CONFLICT",
        )
        assert_error(
            client.put(
                f"/api/v1/reports/{seeded['report_id']}/reviewer",
                json={**assignment_body, "reviewer_id": seeded["owner_id"]},
                headers=headers(sessions["owner"]),
            ),
            403,
            "SELF_APPROVAL",
        )
        assignment = client.put(
            f"/api/v1/reports/{seeded['report_id']}/reviewer",
            json=assignment_body,
            headers=headers(sessions["owner"]),
        )
        assert_success("/reports/{report_id}/reviewer", "put", assignment)
        with runtime.engine.begin() as connection:
            assignment_row = UnitOfWork(connection).one(
                "review_assignments",
                workflow_id=seeded["workflow_id"],
                reviewer_id=reviewer_id,
            )
        assert assignment_row is not None
        assert assignment_row["assigned_by"] == seeded["owner_id"]
        assert_error(
            client.post(
                f"/api/v1/report-revisions/{seeded['revision_id']}/outputs",
                json={"expected_revision_id": str(uuid4())},
                headers=headers(sessions["owner"]),
            ),
            409,
            "REVISION_CONFLICT",
        )
        prepared = client.post(
            f"/api/v1/report-revisions/{seeded['revision_id']}/outputs",
            json={"expected_revision_id": seeded["revision_id"]},
            headers=headers(sessions["owner"]),
        )
        assert (
            assert_success(
                "/report-revisions/{revision_id}/outputs", "post", prepared, 202
            )["status"]
            == "pending"
        )
        created = post(
            "owner",
            f"/api/v1/reports/{seeded['report_id']}/review-requests",
            {
                "expected_revision_id": seeded["revision_id"],
                "output_ids": [output["id"] for output in outputs],
            },
            "review-contract-request",
        )
        review = assert_success(
            "/reports/{report_id}/review-requests", "post", created, 201
        )
        owner_reviews = assert_success(
            "/review-requests", "get", client.get("/api/v1/review-requests")
        )
        assert review["id"] not in {item["id"] for item in owner_reviews["items"]}
        path = f"/api/v1/review-requests/{review['id']}"
        client.cookies.set("haejwo_session", sessions["outsider"])
        assert_error(client.get(path), 404, "RESOURCE_NOT_FOUND")
        client.cookies.set("haejwo_session", sessions["reviewer"])
        reviewer_reviews = assert_success(
            "/review-requests", "get", client.get("/api/v1/review-requests")
        )
        assert review["id"] in {item["id"] for item in reviewer_reviews["items"]}
        assert (
            assert_success("/review-requests/{review_id}", "get", client.get(path))[
                "review"
            ]["id"]
            == review["id"]
        )
        rejection = {
            "expected_revision_id": seeded["revision_id"],
            "reason": "내용 확인 필요",
            "section_ids": ["summary"],
        }
        rejected = client.post(
            path + "/reject", json=rejection, headers=headers(sessions["reviewer"])
        )
        assert (
            assert_success("/review-requests/{review_id}/reject", "post", rejected)[
                "status"
            ]
            == "rejected"
        )
        again = client.post(
            path + "/reject", json=rejection, headers=headers(sessions["reviewer"])
        )
        assert_error(again, 409, "APPROVAL_ALREADY_DECIDED")
        assert_error(
            client.post(
                f"/api/v1/reports/{seeded['report_id']}/rechecks",
                json={"revision_id": seeded["revision_id"], "section_ids": ["summary"]},
                headers=headers(reviewer),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", sessions["owner"])
        assert_error(
            client.post(
                f"/api/v1/reports/{seeded['report_id']}/rechecks",
                json={"revision_id": str(uuid4()), "section_ids": ["summary"]},
                headers=headers(sessions["owner"]),
            ),
            409,
            "REVISION_CONFLICT",
        )
        recheck = client.post(
            f"/api/v1/reports/{seeded['report_id']}/rechecks",
            json={"revision_id": seeded["revision_id"], "section_ids": ["summary"]},
            headers=headers(sessions["owner"]),
        )
        assert (
            assert_success("/reports/{report_id}/rechecks", "post", recheck, 202)[
                "status"
            ]
            == "pending"
        )


def test_승인이_먼저_완료되면_작성자가_계속_작성을_선택한다(review_http_case):
    runtime, seeded, outputs, _, post = review_http_case
    created = post(
        "owner",
        f"/api/v1/reports/{seeded['report_id']}/review-requests",
        {
            "expected_revision_id": seeded["revision_id"],
            "output_ids": [output["id"] for output in outputs],
        },
        "choice-review-request",
    )
    review = assert_success(
        "/reports/{report_id}/review-requests", "post", created, 201
    )
    approved = post(
        "reviewer",
        f"/api/v1/review-requests/{review['id']}/approve",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_config_digest": review["config_digest"],
        },
        "choice-approval",
    )
    assert_success("/review-requests/{review_id}/approve", "post", approved, 201)
    with runtime.engine.begin() as connection:
        owner = issue_session(UnitOfWork(connection), seeded["owner_id"])
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", owner)
        choice = client.post(
            f"/api/v1/edits/{seeded['edit_id']}/choice",
            json={"expected_draft_version": 0, "choice": "continue"},
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
                "Idempotency-Key": str(uuid4()),
            },
        )
        assert (
            assert_success("/edits/{edit_id}/choice", "post", choice)["status"]
            == "editing"
        )
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        edit = unit_of_work.get("edit_sessions", seeded["edit_id"])
        assert edit["run_id"] != seeded["run_id"]
        assert (
            unit_of_work.one("active_slots", owner_id=seeded["owner_id"])["run_id"]
            == edit["run_id"]
        )


def test_수정확정후_AI_재검수없이도_검토상세에_안전경고가_표시된다(
    review_http_case,
):
    runtime, seeded, _, _, _ = review_http_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        original = u.get("report_revisions", seeded["revision_id"])
        edit = report_flow.start_edit(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": original["id"],
                "observed_review_id": None,
            },
            {"report_id": seeded["report_id"]},
            {},
            runtime,
        )
        draft = {
            "title": original["title"],
            "body": {
                **original["body"],
                "sections": [
                    {
                        **original["body"]["sections"][0],
                        "text": "확인 자료 https://rt-phish.example.net/login",
                    }
                ],
            },
            "delivery_config": original["delivery_config"],
        }
        saved = report_service.save_draft(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": original["id"],
                "expected_draft_version": edit["draft_version"],
                "draft": draft,
            },
            {"edit_id": edit["id"]},
            {},
            runtime,
        )
        revision = review_flow.commit_edit(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": original["id"],
                "expected_draft_version": saved["draft_version"],
            },
            {"edit_id": edit["id"]},
            {},
            runtime,
        )
        report_service.prepare_job(u, {"target_id": revision["id"]}, runtime)
        outputs = u.rows("report_outputs", revision_id=revision["id"])
        sessions = {
            role: issue_session(u, seeded[f"{role}_id"])
            for role in ("owner", "reviewer")
        }
        assert u.rows("report_checks", revision_id=revision["id"]) == []

    app = create_app(runtime.config)
    app.state.runtime = runtime
    with TestClient(app) as client:
        owner_session = sessions["owner"]
        client.cookies.set("haejwo_session", owner_session)
        created = client.post(
            f"/api/v1/reports/{seeded['report_id']}/review-requests",
            json={
                "expected_revision_id": revision["id"],
                "output_ids": [output["id"] for output in outputs],
            },
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, owner_session),
                "Idempotency-Key": str(uuid4()),
            },
        )
        review = assert_success(
            "/reports/{report_id}/review-requests", "post", created, 201
        )
        client.cookies.set("haejwo_session", sessions["reviewer"])
        detail = assert_success(
            "/review-requests/{review_id}",
            "get",
            client.get(f"/api/v1/review-requests/{review['id']}"),
        )

    assert [finding["kind"] for finding in detail["findings"]] == ["link_warning"]
    assert detail["findings"][0]["section_id"] == "summary"
