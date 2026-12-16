"""제품 등록, CSV 수집과 Worker 생성 사이의 실제 제한 계산."""

import json
from pathlib import Path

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
