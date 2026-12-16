"""회사 정리는 다른 소유 범위의 바이트를 보존한다."""

from app.platform.database.store import UnitOfWork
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
        personal_ref = create_ref(
            u,
            runtime.storage,
            ids["alice"],
            "source",
            version["id"],
            "personal.txt",
            "text/plain",
            source,
        )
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


def test_물리_삭제_실패_후_같은_회사_정리를_재개한다(company_case, monkeypatch):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], "재시도 회사")
    company_id = company["id"]
    document = _import(request, company_id, b"company unique file", revision=1)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        ref = u.get(
            "file_refs",
            u.get("document_versions", document["version_id"])["file_ref_id"],
        )
        object_key = u.get("file_blobs", ref["blob_id"])["object_key"]
    path = f"/ops/companies/{company_id}"
    preview = request(
        "operator", "POST", path + "/retire-preview", json={"expected_revision": 2}
    )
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
    task_id = queued.json()["data"]["id"]
    delete = runtime.storage.delete

    def fail_unique(key):
        if key == object_key:
            raise OSError("synthetic storage failure")
        delete(key)

    with monkeypatch.context() as fault:
        fault.setattr(runtime.storage, "delete", fail_unique)
        recover(runtime)
    task_path = path + f"/purge/{task_id}"
    assert (
        request("operator", "GET", task_path).json()["data"]["status"] == "retry_wait"
    )
    assert runtime.storage.read_if_exists(object_key) == b"company unique file"
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        assert u.one("file_refs", id=ref["id"], live=False) is None
        task = u.one("company_purge_tasks", id=task_id, live=False)
        assert task["purge_manifest"]["blob_ids"] == [ref["blob_id"]]
        u.change("company_purge_tasks", {"id": task_id}, next_attempt_at=u.timestamp)
    recover(runtime)
    assert request("operator", "GET", task_path).json()["data"]["status"] == "succeeded"
    assert runtime.storage.read_if_exists(object_key) is None
