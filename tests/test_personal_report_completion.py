"""개인 완료 정책이 기본 고정 양식과 실제 API에서 동작하는지 검증한다."""

from pathlib import Path

import pytest

from app.modules.classification import policy_summary
from app.modules.settings.service import initialize
from app.platform.database.store import UnitOfWork
from app.use_cases.default_catalog import ensure_default_catalog
from app.workers.engine import execute
from tests.test_company_workflows import company_case
from tests.test_registered_calculation import _call, _upload

__all__ = ["company_case"]

TEMPLATE_DIRECTORY = (
    Path(__file__).resolve().parents[1] / "docs" / "approved_report_templates"
)
SOURCE_DOCUMENT = (
    Path(__file__).resolve().parent / "fixtures" / "reports" / "blank-weekly.pdf"
)
NATIVE_TEMPLATES = {
    key: (stem, version)
    for key, stem, version in (
        ("weekly_report", "01_weekly_report", 3),
        ("periodic_report", "02_periodic_report", 2),
        ("meeting_minutes", "03_meeting_minutes", 2),
        ("expense_approval", "04_expense_approval", 2),
    )
}


def _seed_catalog(runtime):
    runtime.config = runtime.config.model_copy(
        update={"install_default_catalog_in_test": True}
    )
    ensure_default_catalog(runtime)


def _create_personal_report(request, runtime, template_id, *, actor="alice"):
    work = _call(
        request,
        "POST",
        "/workflows",
        201,
        json={
            "template_id": template_id,
            "input_modes": ["direct"],
            "source_ids": [],
            "work_context": {"kind": "personal"},
            "completion_policy": "private_finalize",
        },
    )
    run_id = work["run"]["id"]
    input_item = _call(
        request,
        "POST",
        f"/runs/{run_id}/inputs",
        201,
        json={"source_kind": "direct", "client_filename": "personal.pdf"},
    )
    upload_id = _upload(
        request,
        {
            "purpose": "input",
            "run_id": run_id,
            "input_id": input_item["id"],
            "filename": "personal.pdf",
            "media_type": "application/pdf",
        },
        SOURCE_DOCUMENT.read_bytes(),
    )
    _call(
        request,
        "POST",
        f"/inputs/{input_item['id']}/upload",
        202,
        json={"upload_id": upload_id, "initial_classification": "L1"},
    )
    _call(
        request,
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        200,
        json={"input_modes": ["direct"]},
    )
    for kind in ("extract_document", "generate_report", "check_report"):
        with runtime.engine.begin() as connection:
            job = UnitOfWork(connection).one("jobs", kind=kind, run_id=run_id)
        assert execute(runtime, job["id"]), kind
    report_id = _call(request, "GET", f"/workflows/{work['workflow']['id']}", 200)[
        "latest_report_id"
    ]
    report = _call(request, "GET", f"/reports/{report_id}", 200)
    return work, report_id, report["current_revision"]


def _write_direct_content(request, report_id, revision, template_key):
    edit = _call(
        request,
        "POST",
        f"/reports/{report_id}/edits",
        201,
        json={
            "expected_revision_id": revision["id"],
            "observed_review_id": None,
            "observed_approval_id": None,
        },
    )
    body = edit["draft"]["body"]
    body["sections"][0]["text"] = "작성자가 직접 입력하고 내용을 확인했습니다."
    if template_key == "expense_approval":
        expense_section = next(
            section for section in body["sections"] if section["id"] == "expense_items"
        )
        table = expense_section["tables"][0]
        table["rows"] = [
            [
                "2026-12-17",
                "가상 거래처",
                "업무 비용",
                "운영비",
                "가상 내역",
                "10000",
                "1000",
                "11000",
            ]
        ]
    saved = _call(
        request,
        "PUT",
        f"/edits/{edit['id']}/draft",
        200,
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": edit["draft_version"],
            "draft": {
                "title": revision["title"],
                "body": body,
                "delivery_config": revision["delivery_config"],
            },
        },
    )
    _call(
        request,
        "POST",
        f"/edits/{edit['id']}/commit",
        201,
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": saved["draft_version"],
        },
    )
    return _call(request, "GET", f"/reports/{report_id}", 200)["current_revision"]


@pytest.mark.parametrize("template_key", tuple(NATIVE_TEMPLATES))
def test_기본_고정양식은_개인_확인후_승인과_전달없이_완료된다(
    company_case, template_key
):
    request, ids, runtime = company_case
    _seed_catalog(runtime)

    # The personal actor is also an active team member; membership does not
    # change the explicitly personal workflow context.
    from tests.test_company_workflows import _create, _set_company_team_member

    company = _create(request, ids["alice"], f"개인 완료 검증 {template_key}")
    team = request(
        "alice",
        "POST",
        f"/admin/companies/{company['id']}/teams",
        json={
            "expected_company_revision": 1,
            "initial_admin_id": ids["alice"],
            "name": f"개인 완료 팀 {template_key}",
        },
    )
    assert team.status_code == 201, team.text
    _set_company_team_member(
        request, runtime, company["id"], team.json()["data"]["id"], ids["alice"], True
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["alice"])
        template = u.one(
            "report_templates",
            template_key=template_key,
            version=NATIVE_TEMPLATES[template_key][1],
        )

    work, report_id, revision = _create_personal_report(
        request, runtime, template["id"]
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        input_item = u.one("input_items", run_id=work["run"]["id"])
        document_version = u.get("document_versions", input_item["document_version_id"])
        input_policy = policy_summary(u, "document", document_version["document_id"])
    assert input_policy["current_classification"] == "L1"
    assert input_policy["confirmation_state"] == "confirmed"
    if template_key == "expense_approval":
        run_before_confirmation = _call(
            request, "GET", f"/runs/{work['run']['id']}", 200
        )
        rejected = request(
            "alice",
            "POST",
            f"/reports/{report_id}/finalize",
            json={
                "run_id": work["run"]["id"],
                "expected_revision_id": revision["id"],
                "expected_state_version": run_before_confirmation["state_version"],
            },
        )
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["error"]["code"] == "REQUIRED_FIELDS_UNCONFIRMED"
    revision = _write_direct_content(request, report_id, revision, template_key)
    run = _call(request, "GET", f"/runs/{work['run']['id']}", 200)
    finalized = _call(
        request,
        "POST",
        f"/reports/{report_id}/finalize",
        201,
        json={
            "run_id": run["id"],
            "expected_revision_id": revision["id"],
            "expected_state_version": run["state_version"],
        },
    )
    assert finalized["revision_id"] == revision["id"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        saved_run = u.get("workflow_runs", run["id"])
        assert saved_run["status"] == "finalized"
        assert not u.one("active_slots", owner_id=ids["alice"])
        assert not u.rows("approvals", revision_id=revision["id"])
        assert not u.rows("delivery_messages")


@pytest.mark.parametrize("scope", ["team", "company"])
def test_팀과_회사_업무는_private_finalize을_거부한다(company_case, scope):
    request, ids, runtime = company_case
    _seed_catalog(runtime)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["alice"])
        template = u.one("report_templates", template_key="weekly_report", version=3)

    company = request(
        "operator",
        "POST",
        "/ops/companies",
        json={
            "initial_admin_id": ids["alice"],
            "name": f"완료 거부 {scope}",
            "quota_bytes": 1024,
        },
    )
    assert company.status_code == 201, company.text
    company_id = company.json()["data"]["id"]
    if scope == "team":
        from tests.test_company_workflows import _set_company_team_member

        team = request(
            "alice",
            "POST",
            f"/admin/companies/{company_id}/teams",
            json={
                "expected_company_revision": 1,
                "initial_admin_id": ids["alice"],
                "name": "완료 거부 팀",
            },
        )
        assert team.status_code == 201, team.text
        org_id = team.json()["data"]["id"]
        _set_company_team_member(
            request, runtime, company_id, org_id, ids["alice"], True
        )
        context = {"kind": "company", "company_id": company_id, "org_id": org_id}
    else:
        context = {"kind": "company", "company_id": company_id, "org_id": None}
    response = request(
        "alice",
        "POST",
        "/workflows",
        json={
            "template_id": template["id"],
            "input_modes": ["direct"],
            "source_ids": [],
            "work_context": context,
            "completion_policy": "private_finalize",
        },
    )
    assert response.status_code in {409, 422}, response.text
