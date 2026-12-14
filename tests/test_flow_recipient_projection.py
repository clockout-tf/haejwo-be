"""Render, approve, and send separate audiences through the local adapter."""

import json
from email import policy
from email.parser import BytesParser
from io import BytesIO
from uuid import uuid4

from pypdf import PdfReader

from app.core.contracts import digest
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import sha
from app.workers.engine import execute
from tests.test_company_workflows import company_case
from tests.test_registered_calculation import FIXTURES, _call, _register

__all__ = ["company_case"]


def _recipient(address, group):
    return {
        "email": address,
        "address_kind": "to",
        "recipient_role": "recipient",
        "visible_section_ids": [group],
        "attachment_ref_ids": [],
        "required_recipient": True,
    }


def test_개인_가변_보고서는_수신자별_공개그룹_PDF를_독립_승인하고_같은_바이트를_전달한다(
    company_case,
):
    request, users, runtime = company_case
    template = _register(
        request,
        {"kind": "user", "user_id": users["alice"]},
        runtime,
        separate_goals=True,
    )
    work = _call(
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
    person = users["alice"]
    run = work["run"]["id"]
    workflow = work["workflow"]["id"]
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        store.change("workflow_runs", {"id": run}, status="editing")
        store.add(
            "integrations",
            user_id=person,
            provider="google",
            account_ref=str(uuid4()),
            granted_scopes=["gmail_send"],
            encrypted_credentials={"fixture": True},
            status="active",
            expires_at=None,
        )
        parent = store.add(
            "reports",
            owner_id=person,
            workflow_id=workflow,
            known_max_version=1,
            state_version=1,
        )
        body = json.loads((FIXTURES / "personal_fixture_body.json").read_bytes())
        body["data"]["authored"]["analysis"] = "CONFIDENTIAL-SUMMARY"
        row = store.add(
            "report_revisions",
            owner_id=person,
            workflow_id=workflow,
            run_id=run,
            report_id=parent["id"],
            title="Audience test",
            body=body,
            source_refs=[],
            template_id=template,
            version_no=1,
            delivery_config={
                "recipients": [],
                "attachment_ref_ids": [],
                "output_source_ids": [],
                "output_format": "pdf",
            },
        )
        store.change("reports", {"id": parent["id"]}, latest_revision_id=row["id"])
    report_path = f"/reports/{parent['id']}"
    edit = _call(
        request,
        "POST",
        report_path + "/edits",
        201,
        json={
            "expected_revision_id": row["id"],
            "observed_review_id": None,
            "observed_approval_id": None,
        },
    )
    config = edit["draft"]["delivery_config"]
    then = _recipient("charlie@example.test", "summary")
    later = _recipient("bob@example.test", "goals")
    config["recipients"] = [then, later]
    edit_path = f"/edits/{edit['id']}"
    saved = _call(
        request,
        "PUT",
        edit_path + "/draft",
        200,
        json={
            "expected_revision_id": row["id"],
            "expected_draft_version": edit["draft_version"],
            "draft": edit["draft"],
        },
    )
    confirmed = _call(
        request,
        "POST",
        edit_path + "/commit",
        201,
        json={
            "expected_revision_id": row["id"],
            "expected_draft_version": saved["draft_version"],
        },
    )
    revision = confirmed["id"]
    revision_path = f"/report-revisions/{revision}"
    _call(
        request,
        "PUT",
        report_path + "/reviewer",
        200,
        json={"reviewer_id": users["bob"], "expected_revision_id": revision},
    )
    outputs = _call(
        request,
        "POST",
        revision_path + "/outputs",
        202,
        json={"expected_revision_id": revision},
    )
    assert execute(runtime, outputs["job_id"])
    outputs = _call(request, "GET", revision_path + "/outputs", 200)["items"]
    assert (
        len(outputs) == 3 and len({output["file"]["sha256"] for output in outputs}) == 3
    )
    by_key = {output["audience_key"]: output for output in outputs}
    # Request payload normalization fills optional recipient visibility arrays.
    digest_by_email = {
        record["email"]: digest(record)
        for record in confirmed["delivery_config"]["recipients"]
    }
    target = by_key[digest_by_email[then["email"]]]
    other = by_key[digest_by_email[later["email"]]]
    target_pdf = request("alice", "GET", f"/files/{target['file']['id']}").content
    other_pdf = request("alice", "GET", f"/files/{other['file']['id']}").content
    target_text = "".join(
        page.extract_text() for page in PdfReader(BytesIO(target_pdf)).pages
    )
    other_text = "".join(
        page.extract_text() for page in PdfReader(BytesIO(other_pdf)).pages
    )
    assert (
        "CONFIDENTIAL-SUMMARY" in target_text
        and "CONFIDENTIAL-SUMMARY" not in other_text
    )
    assert "차월 권고 목표" not in target_text and "차월 권고 목표" in other_text
    assert request("charlie", "GET", f"/files/{other['file']['id']}").status_code == 404

    review = _call(
        request,
        "POST",
        report_path + "/review-requests",
        201,
        json={
            "expected_revision_id": revision,
            "output_ids": [item["id"] for item in outputs],
        },
    )
    approved = request(
        "bob",
        "POST",
        f"/review-requests/{review['id']}/approve",
        json={
            "expected_revision_id": revision,
            "expected_config_digest": review["config_digest"],
        },
    )
    assert approved.status_code == 201, approved.text
    approval = approved.json()["data"]
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        frozen = {
            row["audience_key"]: row["frozen_sha256"]
            for row in store.rows("approval_files", approval_id=approval["id"])
        }
        jobs = {
            store.get("delivery_messages", message)["audience_key"]: (
                message,
                store.one("jobs", kind="send_message", target_id=message)["id"],
            )
            for message in approval["delivery_message_ids"]
        }
    assert frozen == {key: output["file"]["sha256"] for key, output in by_key.items()}
    for key, (message, job) in jobs.items():
        assert execute(runtime, job)
        local_mail = runtime.adapters.root / f"{message}.eml"
        parsed = BytesParser(policy=policy.default).parsebytes(local_mail.read_bytes())
        [pdf] = list(parsed.iter_attachments())
        assert sha(pdf.get_payload(decode=True)) == frozen[key]
        assert not execute(runtime, job)
