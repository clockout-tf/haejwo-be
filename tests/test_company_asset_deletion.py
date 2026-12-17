"""Confirm and process a single company asset without affecting other owners."""

from app.platform.database.store import UnitOfWork
from app.workers.engine import recover
from tests.test_company_delivery import _approve, _company_form, _connect
from tests.test_company_registration import _change_member
from tests.test_company_workflows import company_case

__all__ = ["company_case"]


def test_회사_양식_삭제는_과거_보고서의_고정_구조와_승인_PDF를_보존한다(company_case):
    request, users, runtime = company_case
    company = request(
        "operator",
        "POST",
        "/ops/companies",
        json={
            "initial_admin_id": users["alice"],
            "name": "과거 양식 보존",
            "quota_bytes": 10_000_000,
        },
    ).json()["data"]["id"]
    _change_member(request, users, company, "bob", revision=1, admin=True)
    template, definition = _company_form(request, runtime, company)
    _connect(runtime, users["alice"])
    approved, _ = _approve(
        company_case, company, template, definition, ["archive@example.test"]
    )
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        pinned = store.get("approvals", approved["id"])
        fixed_definition = store.get("report_templates", template)["schema"]
        revision = store.get("report_revisions", pinned["revision_id"])
        file_id = store.one(
            "approval_files", approval_id=approved["id"], audience_key="full"
        )["file_ref_id"]
        original_id = store.one(
            "report_template_assets", template_id=template, asset_role="source"
        )["file_ref_id"]
    bytes_before = request("alice", "GET", f"/files/{file_id}").content
    assert bytes_before.startswith(b"%PDF-")
    path = f"/admin/companies/{company}/assets"
    preview = request(
        "alice",
        "POST",
        path + "/delete-preview",
        json={"kind": "template", "id": template},
    )
    assert preview.status_code == 200, preview.text
    impact = preview.json()["data"]
    confirmed = request(
        "alice",
        "POST",
        path + "/delete",
        json={
            key: impact[key]
            for key in ("resource", "impact_digest", "expected_company_revision")
        },
    )
    assert confirmed.status_code == 202, confirmed.text
    recover(runtime)
    assert request("alice", "GET", f"/files/{original_id}").status_code == 404
    assert request("alice", "GET", f"/files/{file_id}").content == bytes_before
    assert request("alice", "GET", f"/templates/{template}").status_code == 404
    fetched = request("alice", "GET", f"/report-revisions/{revision['id']}")
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["data"]["document"]["template_version_id"] == template
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        assert not store.rows("report_template_assets", template_id=template)
        assert store.get("report_templates", template)["schema"] == fixed_definition
        assert (
            store.get("approvals", approved["id"])["snapshot_sha256"]
            == pinned["snapshot_sha256"]
        )
