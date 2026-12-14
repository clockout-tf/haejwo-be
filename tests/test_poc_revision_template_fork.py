"""Fork published structure without carrying data or source identifiers."""

import json
from io import BytesIO
from uuid import uuid4
from zipfile import ZipFile

from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from tests.test_poc_company import company_case
from tests.test_poc_company_delivery import _approve, _company_form, _connect
from tests.test_poc_company_registration import _change_member, _data
from tests.test_poc_registered_calculation import FIXTURES, _register

__all__ = ["company_case"]


def test_보고서에서_양식을_분기해도_실제_본문_계산_근거는_복제되지_않는다(company_case):
    request, users, runtime = company_case
    actor = users["alice"]
    owner = {"kind": "user", "user_id": actor}
    template = _register(request, owner, runtime, separate_goals=True)
    started = _data(
        request(
            "alice",
            "POST",
            "/workflows",
            json={
                "template_id": template,
                "input_modes": ["direct"],
                "source_ids": [],
                "work_context": {"kind": "personal"},
                "completion_policy": "independent_review",
            },
        ),
        201,
    )
    run, work = started["run"]["id"], started["workflow"]["id"]
    body = json.loads((FIXTURES / "personal_fixture_body.json").read_bytes())
    body["data"]["authored"]["analysis"] = "ORIGINAL-AUTHORED-SECRET"
    raw_source_id = str(uuid4())
    source_refs = [
        {
            "kind": "document",
            "version_id": raw_source_id,
            "locator": "PRIVATE-INPUT-PATH",
        }
    ]
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        definition = store.get("report_templates", template)["schema"]
        ids = [block["id"] for block in definition["document_spec"]["blocks"]]
        body["layout_patch"]["block_order"] = list(reversed(ids))
        parent = store.add(
            "reports",
            owner_id=actor,
            workflow_id=work,
            known_max_version=1,
            state_version=1,
        )
        revision = store.add(
            "report_revisions",
            owner_id=actor,
            workflow_id=work,
            run_id=run,
            report_id=parent["id"],
            version_no=1,
            title="PRIVATE-REPORT-TITLE",
            body=body,
            template_id=template,
            source_refs=source_refs,
            delivery_config={
                "recipients": [],
                "attachment_ref_ids": [],
                "output_source_ids": [],
                "output_format": "pdf",
            },
        )
        store.change("reports", {"id": parent["id"]}, latest_revision_id=revision["id"])
    command = {
        "revision_id": revision["id"],
        "expected_revision_id": revision["id"],
        "title": "다시 쓸 양식",
        "owner": owner,
        "confirm_company_copy": False,
    }
    path = "/templates/from-revision"
    assert (
        request(
            "bob",
            "POST",
            path,
            json={**command, "owner": {"kind": "user", "user_id": users["bob"]}},
        ).status_code
        == 404
    )
    key = str(uuid4())
    fork = _data(request("alice", "POST", path, key=key, json=command), 201)
    assert fork["owner"] == owner and fork["status"] == "analyzing"
    assert execute(runtime, fork["job_id"])
    location = f"/template-registrations/{fork['id']}"
    draft = _data(request("alice", "GET", location), 200)
    fields = [item["meaning"] for item in draft["candidate"]["fields"]]
    assert fields.index("차월 권고 목표") < fields.index("분석")
    assert "완료/계획 비율" not in fields
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        changed = store.get("report_revisions", revision["id"])
        assert changed["body"] == body and changed["source_refs"] == source_refs
        draft_row = store.get("template_registration_drafts", fork["id"])
        assert draft_row["source_kind"] == "revision_fork"
        origin = draft_row["source_ref_id"]
        assert (
            origin
            != store.one("template_registration_drafts", active_template_id=template)[
                "source_ref_id"
            ]
        )
    file = request("alice", "GET", f"/files/{origin}")
    assert file.status_code == 200, file.text
    serialized = json.dumps(draft["candidate"], ensure_ascii=False)
    with ZipFile(BytesIO(file.content)) as archive:
        xml = archive.read("word/document.xml").decode()
    for secret in (
        "ORIGINAL-AUTHORED-SECRET",
        "PRIVATE-INPUT-PATH",
        "PRIVATE-REPORT-TITLE",
        raw_source_id,
    ):
        assert secret not in serialized and secret not in xml
    answers = {
        question["id"]: question["options"][0] for question in draft["questions"]
    }
    edited = _data(
        request(
            "alice",
            "PATCH",
            location,
            json={
                "candidate": draft["candidate"],
                "expected_revision": draft["revision"],
                "answers": answers,
            },
        ),
        200,
    )
    submitted = _data(
        request(
            "alice",
            "POST",
            location + "/validate",
            json={
                "expected_revision": edited["revision"],
                "candidate_digest": edited["candidate_digest"],
            },
        ),
        202,
    )
    assert execute(runtime, submitted["job_id"])
    ready = _data(request("alice", "GET", location), 200)
    activated = _data(
        request(
            "alice",
            "POST",
            location + "/activate",
            json={
                "expected_revision": ready["revision"],
                "validated_digest": ready["validated_digest"],
            },
        ),
        201,
    )
    assert activated["id"] != template
    assert (
        _data(request("alice", "POST", path, key=key, json=command), 201)["id"]
        == fork["id"]
    )

    company = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": actor,
                "name": "구조 사본 회사",
                "quota_bytes": 1_000_000,
            },
        ),
        201,
    )["id"]
    company_command = {**command, "owner": {"kind": "company", "company_id": company}}
    assert request("alice", "POST", path, json=company_command).status_code in {
        403,
        409,
    }
    company_fork = _data(
        request(
            "alice",
            "POST",
            path,
            json={**company_command, "confirm_company_copy": True},
        ),
        201,
    )
    assert execute(runtime, company_fork["job_id"])
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        company_draft = store.get("template_registration_drafts", company_fork["id"])
        assert (
            company_draft["owner_company_id"] == company
            and company_draft["owner_id"] is None
        )
        assert (
            store.get("file_refs", company_draft["source_ref_id"])["owner_company_id"]
            == company
        )
        assert store.get("file_refs", origin)["owner_id"] == actor


def test_회사_보고서_구조는_동일_회사의_관리자만_복제한다(company_case):
    request, users, runtime = company_case
    company, other = [
        _data(
            request(
                "operator",
                "POST",
                "/ops/companies",
                json={
                    "initial_admin_id": users["alice"],
                    "name": name,
                    "quota_bytes": 1_000_000,
                },
            ),
            201,
        )["id"]
        for name in ("원본 회사", "다른 회사")
    ]
    _change_member(request, users, company, "bob", revision=1, admin=True)
    _change_member(request, users, company, "charlie", revision=2)
    template, definition = _company_form(request, runtime, company)
    _connect(runtime, users["alice"])
    _approve(company_case, company, template, definition, ["archive@example.test"])
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        parent = store.one("reports", owner_company_id=company)
        revision = store.get("report_revisions", parent["latest_revision_id"])
        approval = store.one("approvals", revision_id=revision["id"])
    assert approval
    command = {
        "revision_id": revision["id"],
        "expected_revision_id": revision["id"],
        "title": "회사 구조 사본",
        "confirm_company_copy": True,
        "owner": {"kind": "company", "company_id": company},
    }
    path = "/templates/from-revision"
    assert request("charlie", "POST", path, json=command).status_code in {403, 404}
    for owner in (
        {"kind": "user", "user_id": users["alice"]},
        {"kind": "company", "company_id": other},
    ):
        assert (
            request("alice", "POST", path, json={**command, "owner": owner}).status_code
            == 404
        )
    assert (
        request(
            "alice",
            "POST",
            path,
            json={**command, "expected_revision_id": str(uuid4())},
        ).status_code
        == 409
    )
    fork = _data(request("alice", "POST", path, json=command), 201)
    assert execute(runtime, fork["job_id"])
    retrieved = _data(
        request("alice", "GET", f"/template-registrations/{fork['id']}"), 200
    )
    assert retrieved["status"] == "needs_confirmation"
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        assert store.get("approvals", approval["id"]) == approval
        assert store.get("report_revisions", revision["id"]) == revision
