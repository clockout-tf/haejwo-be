"""회사 자료 귀속, 용량 및 직접 UUID 접근을 PostgreSQL에서 검증한다."""

from hashlib import sha256

from app.modules.auth.service import begin_withdrawal
from app.platform.database.store import UnitOfWork
from tests.test_company_workflows import _create, company_case

__all__ = ["company_case"]


def test_회사가_직접_등록한_바이트와_용량을_작성자_탈퇴_후에도_보존한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], "자료 보존 회사")
    other = _create(request, ids["charlie"], "접근 불가 회사")
    company_id = company["id"]
    base = f"/admin/companies/{company_id}"
    add = request(
        "alice",
        "PUT",
        f"{base}/members/{ids['bob']}",
        json={
            "active": True,
            "is_admin": True,
            "expected_company_revision": 1,
            "expected_member_revision": None,
        },
    )
    assert add.status_code == 200, add.json()
    source = "회사가 직접 등록한 자료입니다.".encode()
    upload = request(
        "alice",
        "POST",
        "/uploads",
        json={
            "purpose": "company_library",
            "filename": "company-source.txt",
            "media_type": "text/plain",
            "size_bytes": len(source),
            "owner": {"kind": "company", "company_id": company_id},
        },
    )
    assert upload.status_code == 201, upload.json()
    uploaded_id = upload.json()["data"]["id"]
    staged = request("alice", "PUT", f"/uploads/{uploaded_id}/content", content=source)
    assert staged.status_code == 200, staged.json()
    pushed = request(
        "alice",
        "POST",
        f"{base}/documents",
        json={
            "upload_id": uploaded_id,
            "org_id": None,
            "title": "회사 원자료",
            "expected_company_revision": 2,
        },
    )
    assert pushed.status_code == 201, pushed.json()
    ids_row = pushed.json()["data"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        created = u.get("document_versions", ids_row["version_id"])
        assert created["owner_id"] is None and created["owner_company_id"] == company_id
        ref_id = created["file_ref_id"]
        assert u.get("file_refs", ref_id)["owner_company_id"] == company_id
        assert u.one("company_storage_usage", company_id=company_id)[
            "used_bytes"
        ] == len(source)
        begin_withdrawal(u, ids["alice"])
        assert (
            u.get("document_versions", ids_row["version_id"])["owner_company_id"]
            == company_id
        )

    allowed = request("bob", "GET", f"/files/{ref_id}")
    assert allowed.status_code == 200
    assert sha256(allowed.content).hexdigest() == sha256(source).hexdigest()
    denied = request("charlie", "GET", f"/files/{ref_id}")
    assert denied.status_code == 404
    denied_assets = request("charlie", "GET", f"/companies/{company_id}/assets")
    assert denied_assets.status_code == 404
    own_assets = request("charlie", "GET", f"/companies/{other['id']}/assets")
    assert own_assets.status_code == 200 and own_assets.json()["data"]["items"] == []
    listed = request("bob", "GET", f"/companies/{company_id}/assets")
    assert listed.status_code == 200
    assert [item["version_id"] for item in listed.json()["data"]["items"]] == [
        ids_row["version_id"]
    ]
    measured = request(
        "bob",
        "GET",
        f"{base}/usage",
        params={
            "start_at": "2026-01-01T00:00:00Z",
            "end_at": "2027-01-01T00:00:00Z",
        },
    )
    assert measured.status_code == 200, measured.json()
    assert measured.json()["data"]["storage"] == {
        "used_bytes": len(source),
        "reserved_bytes": 0,
        "quota_bytes": 1024,
    }
