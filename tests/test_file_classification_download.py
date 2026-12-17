"""파일 다운로드에서 현재 자료의 기밀 반출 정책을 적용한다."""

import pytest

from app.modules.classification import initialize_policy
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.files import create_ref
from tests.api_contract_checks import assert_error
from tests.test_company_delivery import _approve, _company_form, _connect
from tests.test_company_registration import _change_member

pytest_plugins = ("tests.test_company_workflows",)


@pytest.mark.parametrize("classification", ["L1", "L2", "L3", None])
def test_원본_파일_다운로드는_현재_기밀_반출_정책과_기존_접근권한을_따른다(
    company_case, classification
):
    request, users, runtime = company_case
    source = "다운로드 경계 검증용 가상 자료".encode()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        document = u.add(
            "documents",
            owner_id=users["alice"],
            owner_kind="user",
            title="개인 원본 자료",
            tracked=False,
            work_context={"kind": "personal"},
        )
        version_id = uid()
        ref = create_ref(
            u,
            runtime.storage,
            users["alice"],
            "source",
            version_id,
            "source.txt",
            "text/plain",
            source,
        )
        u.add(
            "document_versions",
            id=version_id,
            owner_id=users["alice"],
            owner_kind="user",
            document_id=document["id"],
            version_no=1,
            file_ref_id=ref["id"],
            extraction_version="fixture-v1",
            extracted_text=source.decode(),
            extraction_metadata={},
            source_modified_at=None,
        )
        u.change("documents", {"id": document["id"]}, latest_version_id=version_id)
        initialize_policy(u, "document", document["id"], "L1", users["alice"])

    initial = request("alice", "GET", f"/files/{ref['id']}")
    assert initial.status_code == 200
    assert initial.content == source
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "classification_policies",
            {"resource_type": "document", "resource_id": document["id"]},
            classification=classification or "L2",
            confirmation_state="confirmed" if classification else "unconfirmed",
        )

    response = request("alice", "GET", f"/files/{ref['id']}")
    if classification == "L1":
        assert response.status_code == 200
        assert response.content == source
    else:
        assert_error(response, 403, "CLASSIFICATION_DENIED")

    outsider = request("bob", "GET", f"/files/{ref['id']}")
    assert_error(outsider, 404, "RESOURCE_NOT_FOUND")


def test_기존_승인_PDF도_다운로드_시점의_보고서_반출_정책을_따른다(company_case):
    request, users, runtime = company_case
    response = request(
        "operator",
        "POST",
        "/ops/companies",
        json={
            "initial_admin_id": users["alice"],
            "name": "다운로드 정책 검증 회사",
            "quota_bytes": 10_000_000,
        },
    )
    assert response.status_code == 201, response.text
    company_id = response.json()["data"]["id"]
    _change_member(request, users, company_id, "bob", revision=1, admin=True)
    template, definition = _company_form(request, runtime, company_id)
    _connect(runtime, users["alice"])
    approval, _ = _approve(
        company_case,
        company_id,
        template,
        definition,
        ["archive@example.test"],
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        pinned = u.get("approvals", approval["id"])
        revision = u.get("report_revisions", pinned["revision_id"])
        file_id = u.one(
            "approval_files", approval_id=approval["id"], audience_key="full"
        )["file_ref_id"]

    initial = request("alice", "GET", f"/files/{file_id}")
    assert initial.status_code == 200
    assert initial.content.startswith(b"%PDF-")

    for classification, confirmation in (("L2", "unconfirmed"), ("L3", "confirmed")):
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.change(
                "classification_policies",
                {"resource_type": "report", "resource_id": revision["report_id"]},
                classification=classification,
                confirmation_state=confirmation,
            )
        blocked = request("alice", "GET", f"/files/{file_id}")
        assert_error(blocked, 403, "CLASSIFICATION_DENIED")
