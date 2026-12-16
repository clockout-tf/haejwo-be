"""Verify company grants at the list and direct original-download boundaries."""

from datetime import timedelta

from app.modules.document.service import persist_document
from app.platform.database.store import UnitOfWork
from tests.test_company_purge import _import
from tests.test_company_workflows import _create, company_case

__all__ = ["company_case"]


def test_개인_자료_목록에는_현재_복사할_수_있는_직접_자료만_표시한다(company_case):
    request, ids, runtime = company_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        versions = {
            label: persist_document(
                u,
                runtime,
                {
                    "source_id": None,
                    "external_id": "external" if label == "provider" else None,
                },
                {"owner_id": ids["alice"]},
                label.encode(),
                f"{label}.txt",
                "text/plain",
            )
            for label in ("direct", "provider", "expired")
        }
        u.change(
            "file_refs",
            {"id": versions["expired"]["file_ref_id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )
    response = request("alice", "GET", "/documents")
    assert response.status_code == 200, response.text
    allowed = {
        row["id"]
        for row in response.json()["data"]["items"]
        if row.get("copy_to_company_allowed")
    }
    assert allowed == {versions["direct"]["document_id"]}
    other = request("bob", "GET", "/documents")
    assert other.status_code == 200, other.text
    assert not any(
        row.get("copy_to_company_allowed") for row in other.json()["data"]["items"]
    )


def test_회사_원본_읽기_권한은_같은_회사의_대상_자료에만_적용하고_즉시_회수한다(
    company_case,
):
    request, ids, runtime = company_case
    company_id = _create(request, ids["alice"], "자료 읽기")["id"]
    base = f"/admin/companies/{company_id}"
    joined = request(
        "alice",
        "PUT",
        f"{base}/members/{ids['bob']}",
        json={
            "active": True,
            "is_admin": False,
            "expected_company_revision": 1,
            "expected_member_revision": None,
        },
    )
    assert joined.status_code == 200
    document = _import(request, company_id, b"Company source", revision=2)
    with runtime.engine.begin() as connection:
        ref_id = UnitOfWork(connection).get(
            "document_versions", document["version_id"]
        )["file_ref_id"]
    command = {
        "expected_company_revision": 3,
        "resource_kind": "document",
        "resource_id": document["document_id"],
        "role": "reader",
        "active": True,
    }
    assert request("bob", "GET", f"/files/{ref_id}").status_code == 404
    assert (
        request(
            "alice",
            "PUT",
            f"{base}/grants",
            json={**command, "user_id": ids["charlie"]},
        ).status_code
        == 404
    )
    response = request(
        "alice", "PUT", f"{base}/grants", json={**command, "user_id": ids["bob"]}
    )
    assert response.status_code == 200, response.text
    assert request("bob", "GET", f"/files/{ref_id}").content == b"Company source"
    listed = request("bob", "GET", f"/companies/{company_id}/assets").json()["data"][
        "items"
    ]
    assert [row["id"] for row in listed] == [document["document_id"]]
    revoked = request(
        "alice",
        "PUT",
        f"{base}/grants",
        json={
            **command,
            "user_id": ids["bob"],
            "active": False,
            "expected_company_revision": 4,
        },
    )
    assert revoked.status_code == 200, revoked.text
    assert request("bob", "GET", f"/files/{ref_id}").status_code == 404
