"""Source file references must resolve their own current document context."""

from app.platform.database.store import UnitOfWork
from app.platform.storage.files import create_ref
from tests.test_company_purge import _create, _import

pytest_plugins = ("tests.test_company_workflows",)


def test_유효한_회사원본과_회사를가리키는_개인참조를_구분한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], "원본 참조 검증 회사")
    source = "실제 회사 원본의 테스트 바이트".encode()
    imported = _import(request, company["id"], source, revision=1)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "classification_policies",
            {"resource_type": "document", "resource_id": imported["document_id"]},
            classification="L1",
            confirmation_state="confirmed",
        )
        company_version = u.get("document_versions", imported["version_id"])
        company_ref = u.get("file_refs", company_version["file_ref_id"])
        malformed_personal_ref = create_ref(
            u,
            runtime.storage,
            ids["alice"],
            "source",
            company_version["id"],
            "개인으로 잘못 연결된 원본.txt",
            "text/plain",
            source,
        )
        assert malformed_personal_ref["owner_id"] == ids["alice"]
        assert malformed_personal_ref["blob_id"] == company_ref["blob_id"]

    readable_company_source = request("alice", "GET", f"/files/{company_ref['id']}")
    assert readable_company_source.status_code == 200
    assert readable_company_source.content == source

    rejected_cross_owner_reference = request(
        "alice", "GET", f"/files/{malformed_personal_ref['id']}"
    )
    assert rejected_cross_owner_reference.status_code == 404
