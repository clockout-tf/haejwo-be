"""격리된 개인 보고서 확정 회귀 테스트의 최소 API 도우미."""

from pathlib import Path
from uuid import uuid4

from app.bootstrap import COMMAND_KEY
from app.modules.document.service import attach_input, select_input
from app.platform.database.store import UnitOfWork
from app.use_cases.default_catalog import ensure_default_catalog
from app.workers.engine import execute
from tests.test_registered_calculation import _call, _upload

SOURCE_DOCUMENT = Path(__file__).parent / "fixtures" / "reports" / "blank-weekly.pdf"
NATIVE_TEMPLATES = {
    key: (stem, version)
    for key, stem, version in (
        ("weekly_report", "01_weekly_report", 3),
        ("periodic_report", "02_periodic_report", 2),
        ("meeting_minutes", "03_meeting_minutes", 2),
        ("expense_approval", "04_expense_approval", 2),
    )
}


def seed_catalog(runtime) -> None:
    runtime.config = runtime.config.model_copy(
        update={"install_default_catalog_in_test": True}
    )
    ensure_default_catalog(runtime)


def create_personal_report(request, runtime, template_id, actor_id):
    workflow = _call(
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
    run_id = workflow["run"]["id"]
    token = COMMAND_KEY.set(str(uuid4()))
    try:
        with runtime.engine.begin() as connection:
            input_item = select_input(
                UnitOfWork(connection),
                actor_id,
                {"source_kind": "direct", "client_filename": "personal.pdf"},
                {"run_id": run_id},
                {},
                runtime,
            )
    finally:
        COMMAND_KEY.reset(token)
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
    token = COMMAND_KEY.set(str(uuid4()))
    try:
        with runtime.engine.begin() as connection:
            # The blank synthetic fixture is explicitly classified L1 for this flow.
            attach_input(
                UnitOfWork(connection),
                actor_id,
                {"upload_id": upload_id, "initial_classification": "L1"},
                {"input_id": input_item["id"]},
                {},
                runtime,
            )
    finally:
        COMMAND_KEY.reset(token)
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
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        report = u.one("reports", workflow_id=workflow["workflow"]["id"])
        revision = u.get("report_revisions", report["latest_revision_id"])
    return workflow, report["id"], revision


def write_direct_content(request, runtime, report_id, revision, template_key):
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
        expense_section["tables"][0]["rows"] = [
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
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        report = u.get("reports", report_id)
        return u.get("report_revisions", report["latest_revision_id"])
