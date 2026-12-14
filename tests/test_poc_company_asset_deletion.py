"""Confirm and process a single company asset without affecting other owners."""

from uuid import uuid4

from app.platform.database.store import UnitOfWork
from app.platform.storage.files import create_ref
from app.workers.engine import recover
from tests.test_poc_company import _create, company_case
from tests.test_poc_company_delivery import _approve, _company_form, _connect
from tests.test_poc_company_purge import _import
from tests.test_poc_company_registration import _change_member

__all__ = ["company_case"]


def test_회사_자료_삭제는_최근_미리보기에_해당하는_소유_참조만_처리한다(company_case):
    request, users, runtime = company_case
    company = _create(request, users["alice"], "자료 삭제 회사")["id"]
    other = _create(request, users["alice"], "같은 바이트를 보유한 회사")["id"]
    content = "회사와 개인이 공유한 물리 바이트".encode()
    document = _import(request, company, content, revision=1)
    foreign = _import(request, other, content, revision=1)
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        primary = store.get("document_versions", document["version_id"])["file_ref_id"]
        elsewhere = store.get("document_versions", foreign["version_id"])["file_ref_id"]
        personal = create_ref(
            store,
            runtime.storage,
            users["charlie"],
            "source",
            str(uuid4()),
            "개인.txt",
            "text/plain",
            content,
        )["id"]
        blob = store.get("file_refs", primary)["blob_id"]
        assert (
            blob
            == store.get("file_refs", elsewhere)["blob_id"]
            == store.get("file_refs", personal)["blob_id"]
        )
    resource = {"kind": "document", "id": document["document_id"]}
    path = f"/admin/companies/{company}/assets"
    preview_path = path + "/delete-preview"
    assert request("charlie", "POST", preview_path, json=resource).status_code == 404
    assert (
        request(
            "alice",
            "POST",
            f"/admin/companies/{other}/assets/delete-preview",
            json=resource,
        ).status_code
        == 404
    )

    def preview():
        response = request("alice", "POST", preview_path, json=resource)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["resource"] == resource and data["affected_items"] >= 3
        return {
            key: data[key]
            for key in ("resource", "impact_digest", "expected_company_revision")
        }

    stale = preview()
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        store.change("documents", {"id": resource["id"]}, title="확인 범위 변경")
    assert request("alice", "POST", path + "/delete", json=stale).status_code == 409
    fresh = preview()
    assert stale["impact_digest"] != fresh["impact_digest"]
    key = str(uuid4())
    confirmed = request("alice", "POST", path + "/delete", key=key, json=fresh)
    assert confirmed.status_code == 202, confirmed.text
    deletion_id = confirmed.json()["data"]["deletion_id"]
    assert request("alice", "GET", f"/files/{primary}").status_code == 404
    assert request("alice", "GET", f"/files/{elsewhere}").content == content
    assert request("charlie", "GET", f"/files/{personal}").content == content
    for _ in range(3):
        recover(runtime)
    again = request("alice", "POST", path + "/delete", key=key, json=fresh)
    assert (
        again.status_code == 202 and again.json()["data"]["deletion_id"] == deletion_id
    )
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        task = store.get("company_purge_tasks", deletion_id)
        assert task["status"] == "succeeded"
        assert store.one("documents", id=resource["id"], live=False) is None
        assert store.one("file_refs", id=primary, live=False) is None
        assert store.get("file_blobs", blob)["state"] == "available"
        assert store.one("company_storage_usage", company_id=company)["used_bytes"] == 0
        assert store.one("company_storage_usage", company_id=other)[
            "used_bytes"
        ] == len(content)
        assert store.get("companies", company)["status"] == "active"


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
