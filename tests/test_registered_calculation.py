"""제품 등록, CSV 수집과 Worker 생성 사이의 실제 제한 계산."""

import json
from hashlib import sha256
from pathlib import Path

import pytest

from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from tests.test_company_workflows import company_case

__all__ = ["company_case"]

FIXTURES = Path(__file__).with_name("fixtures") / "reports"
START = "2025-01-01T00:00:00+09:00"
END = "2025-03-01T00:00:00+09:00"
EMPTY_CSV = "task_id,date,state\n"


def _call(request, method, url, status, **kwargs):
    response = request("alice", method, url, **kwargs)
    assert response.status_code == status, response.text
    return response.json()["data"]


def _upload(request, details, content):
    upload = _call(
        request, "POST", "/uploads", 201, json={"size_bytes": len(content), **details}
    )
    _call(request, "PUT", f"/uploads/{upload['id']}/content", 200, content=content)
    return upload["id"]


def _case(name, expected, content):
    return {
        "case_id": name,
        "inputs": {
            "period_start": START,
            "period_end": END,
            "sources": {"tasks": {"format": "csv", "content": content}},
        },
        "expected": {"completion_rate": expected},
    }


def _register(request, owner, runtime, *, separate_goals: bool = False):
    source = (FIXTURES / "blank-weekly.docx").read_bytes()
    upload_id = _upload(
        request,
        {
            "purpose": "template_registration",
            "filename": "blank-weekly.docx",
            "media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "owner": owner,
        },
        source,
    )
    registration = _call(
        request,
        "POST",
        "/template-registrations",
        201,
        json={
            "owner": owner,
            "title": "등록 계산 양식",
            "source_upload_id": upload_id,
            "previous_template_id": None,
            "example_upload_ids": [],
        },
    )
    assert execute(runtime, registration["job_id"])
    path = f"/template-registrations/{registration['id']}"
    draft = _call(request, "GET", path, 200)
    definition = json.loads((FIXTURES / "personal_fixture.json").read_bytes())
    definition.update(owner=owner, template_key=draft["candidate"]["template_key"])
    definition["authored_schema"]["required"] = ["analysis"]
    if separate_goals:
        definition["document_spec"]["groups"].append(
            {"id": "goals", "title": "다음 목표"}
        )
        for block in definition["document_spec"]["blocks"]:
            if block["id"] == "b_next_goal":
                block["visibility_group"] = "goals"
    definition["calculation_plan"]["tests"] = [
        _case(
            "normal",
            {"value": "80", "status": "available"},
            (FIXTURES / "personal_a.csv").read_text(),
        ),
        _case("zero", {"value": None, "status": "not_observed"}, EMPTY_CSV),
    ]
    updated = _call(
        request,
        "PATCH",
        path,
        200,
        json={
            "expected_revision": draft["revision"],
            "candidate": definition,
            "answers": {"confirm_structure": "구조 확인"},
        },
    )
    validation = _call(
        request,
        "POST",
        path + "/validate",
        202,
        json={
            "expected_revision": updated["revision"],
            "candidate_digest": updated["candidate_digest"],
        },
    )
    assert execute(runtime, validation["job_id"])
    ready = _call(request, "GET", path, 200)
    return _call(
        request,
        "POST",
        path + "/activate",
        201,
        json={
            "expected_revision": ready["revision"],
            "validated_digest": ready["validated_digest"],
        },
    )["id"]


def test_등록한_흐름_보고서의_독립_검토는_지정된_검토자에게_고정_PDF를_제공한다(
    company_case,
):
    request, ids, runtime = company_case
    template = _register(request, {"kind": "user", "user_id": ids["alice"]}, runtime)
    started = _call(
        request,
        "POST",
        "/workflows",
        201,
        json={
            "template_id": template,
            "input_modes": ["direct"],
            "source_ids": [],
            "work_context": {"kind": "personal"},
            "completion_policy": "independent_review",
        },
    )
    run_id = started["run"]["id"]
    workflow_id = started["workflow"]["id"]
    body = json.loads((FIXTURES / "personal_fixture_body.json").read_bytes())
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        store.change("workflow_runs", {"id": run_id}, status="editing")
        parent = store.add(
            "reports",
            owner_id=ids["alice"],
            workflow_id=workflow_id,
            known_max_version=1,
            state_version=1,
        )
        revised = store.add(
            "report_revisions",
            owner_id=ids["alice"],
            workflow_id=workflow_id,
            run_id=run_id,
            report_id=parent["id"],
            version_no=1,
            title="독립 검토 시험",
            body=body,
            template_id=template,
            source_refs=[],
            delivery_config={
                "recipients": [],
                "attachment_ref_ids": [],
                "output_source_ids": [],
                "output_format": "pdf",
            },
        )
        store.change("reports", {"id": parent["id"]}, latest_revision_id=revised["id"])
    report_path = f"/reports/{parent['id']}"
    revision_path = f"/report-revisions/{revised['id']}"
    _call(
        request,
        "PUT",
        report_path + "/reviewer",
        200,
        json={"reviewer_id": ids["bob"], "expected_revision_id": revised["id"]},
    )
    assert request("bob", "GET", revision_path).status_code == 404
    queued = _call(
        request,
        "POST",
        revision_path + "/outputs",
        202,
        json={"expected_revision_id": revised["id"]},
    )
    assert execute(runtime, queued["job_id"])
    [output] = _call(request, "GET", revision_path + "/outputs", 200)["items"]
    file_path = f"/files/{output['file']['id']}"
    assert request("bob", "GET", file_path).status_code == 404
    requested = _call(
        request,
        "POST",
        report_path + "/review-requests",
        201,
        json={"expected_revision_id": revised["id"], "output_ids": [output["id"]]},
    )
    review_path = f"/review-requests/{requested['id']}"
    assert request("charlie", "GET", review_path).status_code == 404
    assert request("charlie", "GET", file_path).status_code == 404
    view = request("bob", "GET", review_path)
    assert view.status_code == 200, view.text
    visible = view.json()["data"]["revision"]
    assert visible["access_mode"] == "projected"
    assert visible["body"] is None
    assert all(not block["editable"] for block in visible["document"]["blocks"])
    approved_pdf = request("bob", "GET", file_path)
    assert approved_pdf.status_code == 200 and approved_pdf.content.startswith(b"%PDF-")
    assert sha256(approved_pdf.content).hexdigest() == output["file"]["sha256"]
    approval = {
        "expected_revision_id": revised["id"],
        "expected_config_digest": requested["config_digest"],
    }
    assert (
        request("alice", "POST", review_path + "/approve", json=approval).status_code
        == 403
    )
    completed = request("bob", "POST", review_path + "/approve", json=approval)
    assert completed.status_code == 201, completed.text
    record = completed.json()["data"]
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        frozen = store.one("approval_files", approval_id=record["id"], role="pdf")
        assert frozen["frozen_sha256"] == output["file"]["sha256"]
        assert store.get("workflow_runs", run_id)["status"] == "approved"
        assert not store.rows("active_slots", run_id=run_id)
    assert record["delivery_message_ids"] == [] and record["storage_task_ids"] == []


@pytest.mark.parametrize(
    ("filename", "value", "counts"),
    [
        ("personal_a.csv", "80", ("8", "10")),
        ("personal_b.csv", "25", ("3", "12")),
        (None, None, ("0", "0")),
    ],
)
def test_실제_등록_양식이_CSV_입력에서_잠긴_비율과_근거를_생성한다(
    company_case, filename, value, counts
):
    request, ids, runtime = company_case
    template_id = _register(request, {"kind": "user", "user_id": ids["alice"]}, runtime)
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
            "period_start": START,
            "period_end": END,
        },
    )
    run_id = workflow["run"]["id"]
    roles = workflow["run"]["calculation_input_roles"]
    assert [(role["id"], role["formats"]) for role in roles] == [("tasks", ["csv"])]
    assert (
        _call(request, "GET", f"/runs/{run_id}", 200)["calculation_input_roles"]
        == roles
    )
    assert request("bob", "GET", f"/runs/{run_id}").status_code == 404
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        reviewer = u.add(
            "review_assignments",
            workflow_id=workflow["workflow"]["id"],
            reviewer_id=ids["bob"],
            assigned_by=ids["alice"],
            assigned_at=u.timestamp,
        )
    viewed = request("bob", "GET", f"/runs/{run_id}")
    assert viewed.status_code == 200, viewed.text
    assert "calculation_input_roles" not in viewed.json()["data"]
    with runtime.engine.begin() as connection:
        UnitOfWork(connection).remove(
            "review_assignments", workflow_id=reviewer["workflow_id"]
        )
    item = _call(
        request,
        "POST",
        f"/runs/{run_id}/inputs",
        201,
        json={
            "source_kind": "direct",
            "client_filename": "tasks.csv",
            "role_id": "tasks",
        },
    )
    content = (FIXTURES / filename).read_bytes() if filename else EMPTY_CSV.encode()
    upload = _upload(
        request,
        {
            "purpose": "input",
            "run_id": run_id,
            "input_id": item["id"],
            "filename": "tasks.csv",
            "media_type": "text/csv",
        },
        content,
    )
    _call(
        request, "POST", f"/inputs/{item['id']}/upload", 202, json={"upload_id": upload}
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
            job_id = UnitOfWork(connection).one("jobs", run_id=run_id, kind=kind)["id"]
        assert execute(runtime, job_id), kind
    work_id = workflow["workflow"]["id"]
    report_id = _call(request, "GET", f"/workflows/{work_id}", 200)["latest_report_id"]
    report = _call(request, "GET", f"/reports/{report_id}", 200)
    data = report["current_revision"]["body"]["data"]
    rate = data["facts"]["completion_rate"]
    assert rate["value"] == value
    assert rate["verification"] == "raw_computed" and rate["unit"] == "percent"
    assert rate["status"] == ("available" if value is not None else "not_observed")
    evidence = data["provenance"][rate["evidence_ids"][0]]
    assert (evidence["numerator"], evidence["denominator"]) == counts
    assert len(evidence["input_version_ids"]) == 1
    revision = _call(
        request, "GET", f"/report-revisions/{report['current_revision']['id']}", 200
    )
    metric = next(
        block
        for block in revision["document"]["blocks"]
        if block["id"] == "b_completion_rate"
    )
    assert metric["edit_target"] is None and not metric["editable"]
