"""회사 정리는 다른 소유 범위의 바이트를 보존한다."""

from app.modules.classification import initialize_policy
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.files import create_ref
from app.workers.engine import recover
from tests.test_company_workflows import _create, company_case

__all__ = ["company_case"]


def _import(request, company_id, source, *, revision, key=None):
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
    upload_id = upload.json()["data"]["id"]
    staged = request("alice", "PUT", f"/uploads/{upload_id}/content", content=source)
    assert staged.status_code == 200, staged.json()
    command = {
        "upload_id": upload_id,
        "org_id": None,
        "title": "회사 원자료",
        "expected_company_revision": revision,
    }
    pushed = request(
        "alice",
        "POST",
        f"/admin/companies/{company_id}/documents",
        key=key,
        json=command,
    )
    assert pushed.status_code == 201, pushed.json()
    return pushed.json()["data"]


def test_회사_정리는_자기_참조만_제거하고_같은_blob의_개인_참조를_보존한다(
    company_case,
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], "정리 회사")
    company_id = company["id"]
    source = "개인과 회사가 각각 소유한 동일 바이트".encode()
    document = _import(request, company_id, source, revision=1)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        version = u.get("document_versions", document["version_id"])
        company_ref = u.get("file_refs", version["file_ref_id"])
        personal_document = u.add(
            "documents",
            owner_id=ids["alice"],
            owner_kind="user",
            title="개인 원자료",
            tracked=False,
            work_context={"kind": "personal"},
        )
        personal_version_id = uid()
        personal_ref = create_ref(
            u,
            runtime.storage,
            ids["alice"],
            "source",
            personal_version_id,
            "personal.txt",
            "text/plain",
            source,
        )
        u.add(
            "document_versions",
            id=personal_version_id,
            owner_id=ids["alice"],
            owner_kind="user",
            document_id=personal_document["id"],
            version_no=1,
            file_ref_id=personal_ref["id"],
            extraction_version="fixture-v1",
            extracted_text=source.decode("utf-8"),
            extraction_metadata={},
            source_modified_at=None,
        )
        u.change(
            "documents",
            {"id": personal_document["id"]},
            latest_version_id=personal_version_id,
        )
        initialize_policy(u, "document", personal_document["id"], "L1", ids["alice"])
        assert company_ref["blob_id"] == personal_ref["blob_id"]
    path = f"/ops/companies/{company_id}"
    preview = request(
        "operator", "POST", path + "/retire-preview", json={"expected_revision": 2}
    )
    assert preview.status_code == 200, preview.json()
    assert preview.json()["data"]["affected_assets"] == 1
    queued = request(
        "operator",
        "POST",
        path + "/retire",
        json={
            "expected_company_revision": 2,
            "impact_digest": preview.json()["data"]["impact_digest"],
            "disposition": "delete_now",
        },
    )
    assert queued.status_code == 202, queued.json()
    assert request("alice", "GET", f"/files/{company_ref['id']}").status_code == 404
    recover(runtime)
    task = request("operator", "GET", path + f"/purge/{queued.json()['data']['id']}")
    assert task.json()["data"]["status"] == "succeeded", task.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("file_refs", id=company_ref["id"], live=False) is None
        assert (
            u.get("file_refs", personal_ref["id"])["blob_id"] == personal_ref["blob_id"]
        )
        assert u.one("company_storage_usage", company_id=company_id)["used_bytes"] == 0
    retained = request("alice", "GET", f"/files/{personal_ref['id']}")
    assert retained.status_code == 200 and retained.content == source
