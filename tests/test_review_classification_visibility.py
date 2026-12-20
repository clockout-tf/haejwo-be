"""검토 조회와 승인 가능 표시의 현재 기밀 정책을 검증한다."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.classification import (
    authorize_delivery_boundary,
    authorize_report_review_read,
    authorize_resource_access,
    initialize_policy,
)
from app.modules.report import report_access
from app.modules.review import service as review
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import create_ref
from tests.api_contract_checks import assert_error, assert_success
from tests.test_company_workflows import _start_company_run

pytest_plugins = ["tests.test_company_workflows"]


def _seed_company_review(
    company_case,
    *,
    classification="L1",
    confirmation_state="confirmed",
    read_grant=True,
    inherited_source=False,
):
    request, users, runtime = company_case
    company, template, work = _start_company_run(request, users, runtime)
    workflow_id = work["workflow"]["id"]
    run_id = work["run"]["id"]
    actor_id = users["charlie"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        report_row = u.add(
            "reports",
            workflow_id=workflow_id,
            owner_id=None,
            owner_company_id=company["id"],
            owner_kind="company",
            work_context={"kind": "company", "company_id": company["id"]},
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        source_refs = []
        source_document = None
        if inherited_source:
            source_document = u.add(
                "documents",
                owner_id=None,
                owner_company_id=company["id"],
                owner_kind="company",
                work_context={"kind": "company", "company_id": company["id"]},
                title="검토 정책 원본",
                source_id=None,
                external_id=None,
                latest_version_id=None,
                tracked=False,
            )
            source_version = u.add(
                "document_versions",
                owner_id=None,
                owner_company_id=company["id"],
                owner_kind="company",
                document_id=source_document["id"],
                version_no=1,
                parent_version_id=None,
                file_ref_id=None,
                extraction_version="review-policy-test-v1",
                extracted_text="검토 정책 시험 자료",
                extraction_metadata={},
            )
            u.change(
                "documents",
                {"id": source_document["id"]},
                latest_version_id=source_version["id"],
            )
            initialize_policy(u, "document", source_document["id"], "L1", users["bob"])
            source_refs = [
                {
                    "kind": "document",
                    "version_id": source_version["id"],
                    "locator": "fixture:summary",
                    "extraction_version": "review-policy-test-v1",
                }
            ]

        body = {
            "sections": [
                {
                    "id": "summary",
                    "order": 1,
                    "title": "요약",
                    "text": "회사 내부 검토 내용",
                    "source_refs": source_refs,
                    "tables": [],
                }
            ],
            "followups": [],
        }
        delivery_config = {
            "recipients": [],
            "attachment_ref_ids": [],
            "output_format": "pdf",
            "output_source_ids": [],
        }
        revision = u.add(
            "report_revisions",
            owner_id=None,
            owner_company_id=company["id"],
            owner_kind="company",
            workflow_id=workflow_id,
            report_id=report_row["id"],
            run_id=run_id,
            version_no=1,
            template_id=template["id"],
            title="회사 검토 정책 테스트",
            body=body,
            source_refs=source_refs,
            delivery_config=delivery_config,
            created_by=users["bob"],
            completion_policy="independent_review",
            contributor_ids=[],
        )
        u.change("reports", {"id": report_row["id"]}, latest_revision_id=revision["id"])
        initialize_policy(u, "report", report_row["id"], classification, users["bob"])
        if confirmation_state == "unconfirmed":
            policy = u.one(
                "classification_policies",
                resource_type="report",
                resource_id=report_row["id"],
            )
            u.change(
                "classification_policies",
                {"id": policy["id"]},
                confirmation_state="unconfirmed",
            )
        if read_grant:
            targets = [("report", report_row["id"])]
            if source_document:
                targets.append(("document", source_document["id"]))
            for kind, identity in targets:
                u.add(
                    "resource_grants",
                    resource_kind=kind,
                    resource_id=identity,
                    user_id=actor_id,
                    role=f"review:{workflow_id}",
                    scope={},
                    valid_until=u.timestamp + timedelta(days=1),
                    revoked_at=None,
                    owner_company_id=company["id"],
                )
        u.add(
            "review_assignments",
            workflow_id=workflow_id,
            reviewer_id=actor_id,
            assigned_by=users["bob"],
            assigned_at=u.timestamp,
        )
        review_request = u.add(
            "review_requests",
            revision_id=revision["id"],
            workflow_id=workflow_id,
            sender_user_id=users["bob"],
            reviewer_id=actor_id,
            status="pending",
            assigned_at=u.timestamp,
            requested_at=u.timestamp,
            config_digest=digest(delivery_config),
        )

    return (
        runtime,
        actor_id,
        report_row["id"],
        revision["id"],
        review_request["id"],
        source_document,
    )


def _get_review(runtime, actor_id, review_id):
    with runtime.engine.begin() as connection:
        return review.get_review(
            UnitOfWork(connection), actor_id, {}, {"review_id": review_id}, {}, runtime
        )


@pytest.mark.parametrize(
    ("classification", "confirmation_state", "can_approve"),
    [
        ("L1", "confirmed", True),
        ("L2", "confirmed", True),
        ("L3", "confirmed", False),
        ("L2", "unconfirmed", False),
    ],
)
def test_검토_승인_가능여부가_현재_등급과_확정상태를_따른다(
    company_case, classification, confirmation_state, can_approve
):
    runtime, actor_id, _, _, review_id, _ = _seed_company_review(
        company_case,
        classification=classification,
        confirmation_state=confirmation_state,
    )

    detail = _get_review(runtime, actor_id, review_id)

    assert detail["can_approve"] is can_approve
    assert detail["can_reject"] is True
    if can_approve:
        assert "CLASSIFICATION_DENIED" not in detail["blocking_codes"]
    else:
        assert "CLASSIFICATION_DENIED" in detail["blocking_codes"]


def test_파생_원본의_등급이_상향되면_이미_열어둔_검토의_승인을_막는다(
    company_case,
):
    runtime, actor_id, _, _, review_id, source_document = _seed_company_review(
        company_case, inherited_source=True
    )
    before = _get_review(runtime, actor_id, review_id)
    assert before["can_approve"] is True

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        policy = u.one(
            "classification_policies",
            resource_type="document",
            resource_id=source_document["id"],
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L3",
        )

    after = _get_review(runtime, actor_id, review_id)
    assert after["can_approve"] is False
    assert after["can_reject"] is True
    assert "CLASSIFICATION_DENIED" in after["blocking_codes"]


def test_회사_검토는_만료된_원본을_숨기고_보고서본문은_유지한다(company_case):
    runtime, actor_id, _, _, review_id, source_document = _seed_company_review(
        company_case, inherited_source=True
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        version = u.rows("document_versions", document_id=source_document["id"])[0]
        u.change(
            "document_versions",
            {"id": version["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )

    detail = _get_review(runtime, actor_id, review_id)

    assert detail["can_reject"] is True
    assert detail["revision"]["body"]["sections"][0]["text"] == "회사 내부 검토 내용"
    assert detail["revision"]["body"]["sections"][0]["source_refs"] == []


def test_보고서_L2_조회는_개인_원본의_기존_경계를_유지한다(company_case):
    runtime, actor_id, report_id, revision_id, _, _ = _seed_company_review(company_case)
    _, users, _ = company_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        source = u.add(
            "documents",
            owner_id=users["alice"],
            owner_company_id=None,
            owner_kind="user",
            work_context={"kind": "personal"},
            title="개인 L2 원본",
            source_id=None,
            external_id=None,
            latest_version_id=None,
            tracked=False,
        )
        version = u.add(
            "document_versions",
            owner_id=users["alice"],
            owner_company_id=None,
            owner_kind="user",
            document_id=source["id"],
            version_no=1,
            parent_version_id=None,
            file_ref_id=None,
            extraction_version="review-source-v1",
            extracted_text="개인 원본",
            extraction_metadata={},
        )
        u.change("documents", {"id": source["id"]}, latest_version_id=version["id"])
        initialize_policy(u, "document", source["id"], "L2", users["alice"])
        revision = u.get("report_revisions", revision_id)
        source_ref = {
            "kind": "document",
            "version_id": version["id"],
            "locator": "fixture:private",
        }
        body = dict(revision["body"])
        section = dict(body["sections"][0])
        section["source_refs"] = [source_ref]
        body["sections"] = [section]
        u.change(
            "report_revisions",
            {"id": revision_id},
            source_refs=[source_ref],
            body=body,
        )

        with pytest.raises(AppError) as review_error:
            authorize_report_review_read(u, actor_id, report_id)
        assert review_error.value.info["code"] == "CLASSIFICATION_DENIED"
        with pytest.raises(AppError) as read_error:
            authorize_resource_access(u, actor_id, "report", report_id, "read")
        assert read_error.value.info["code"] == "CLASSIFICATION_DENIED"


def test_보고서_L2_조회는_같은_회사_경계의_원본을_허용한다(company_case):
    runtime, actor_id, report_id, _, _, source_document = _seed_company_review(
        company_case, inherited_source=True
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        policy = u.one(
            "classification_policies",
            resource_type="document",
            resource_id=source_document["id"],
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L2",
            confirmation_state="confirmed",
        )
        assert (
            authorize_report_review_read(u, actor_id, report_id).classification == "L2"
        )


def test_보고서_상속은_원본의_단일열람자를_유지한다(company_case):
    _, users, _ = company_case
    runtime, actor_id, report_id, _, _, source_document = _seed_company_review(
        company_case, inherited_source=True
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        policy = u.one(
            "classification_policies",
            resource_type="document",
            resource_id=source_document["id"],
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L3",
            owner_only_read=True,
            sole_viewer_user_id=users["alice"],
        )

        with pytest.raises(AppError) as error:
            authorize_report_review_read(u, actor_id, report_id)
    assert error.value.info["code"] == "CLASSIFICATION_DENIED"


def test_회사_L2수신자는_기존_관리자와_배정검토자_ACL을_따른다(company_case):
    _, users, _ = company_case
    runtime, actor_id, report_id, _, _, _ = _seed_company_review(company_case)
    recipients = [users["alice"], actor_id]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        policy = u.one(
            "classification_policies",
            resource_type="report",
            resource_id=report_id,
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L2",
            confirmation_state="confirmed",
        )

        def can_read(user_id):
            report_access(
                u,
                report_id,
                user_id,
                reviewer_assigned=user_id == actor_id,
            )
            return True

        result = authorize_delivery_boundary(
            u,
            users["bob"],
            "report",
            report_id,
            recipients,
            recipient_can_read=can_read,
        )
        assert result.classification == "L2"

        with pytest.raises(AppError) as no_acl:
            authorize_delivery_boundary(
                u,
                users["bob"],
                "report",
                report_id,
                [users["operator"]],
                recipient_can_read=lambda user_id: bool(
                    report_access(u, report_id, user_id)
                ),
            )
        assert no_acl.value.info["code"] == "RESOURCE_NOT_FOUND"


def test_보고서_원본식별자를_확인할수없으면_검토본문을_차단한다(company_case):
    runtime, actor_id, report_id, _, review_id, _ = _seed_company_review(
        company_case, inherited_source=True
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        review_request = u.get("review_requests", review_id)
        u.change(
            "report_revisions",
            {"id": review_request["revision_id"]},
            source_refs=[
                {
                    "kind": "document",
                    "version_id": f"missing-source-{report_id}",
                    "locator": "fixture:summary",
                }
            ],
        )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as error:
            authorize_report_review_read(u, actor_id, report_id)
    assert error.value.info["code"] == "CLASSIFICATION_DENIED"
    assert error.value.status == 403


def test_L3_공유권한이_없는_검토는_목록과_상세에서_본문을_노출하지_않는다(
    company_case,
):
    runtime, actor_id, _, _, review_id, _ = _seed_company_review(
        company_case, classification="L3", read_grant=False
    )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        result = review.list_reviews(
            u,
            actor_id,
            {},
            {},
            {"status": "pending", "scope": "assigned"},
            runtime,
        )
    assert review_id not in {item["id"] for item in result["items"]}

    with pytest.raises(AppError) as error:
        _get_review(runtime, actor_id, review_id)
    assert error.value.info["code"] == "CLASSIFICATION_DENIED"
    assert error.value.status == 403


def _set_company_admin(request, runtime, company_id, user_id, is_admin):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        company = u.get("companies", company_id)
        member = u.one("company_memberships", company_id=company_id, user_id=user_id)
        body = {
            "expected_company_revision": company["revision"],
            "expected_member_revision": member["revision"],
            "active": True,
            "is_admin": is_admin,
        }
    response = request(
        "alice",
        "PUT",
        f"/admin/companies/{company_id}/members/{user_id}",
        json=body,
    )
    assert response.status_code == 200, response.text


def _add_review_output(u, runtime, users, company_id, review_id):
    review_row = u.get("review_requests", review_id)
    revision = u.get("report_revisions", review_row["revision_id"])
    output_id = str(uuid4())
    output_ref = create_ref(
        u,
        runtime.storage,
        users["bob"],
        "report_pdf",
        output_id,
        "review.pdf",
        "application/pdf",
        b"%PDF-1.4\nsynthetic review output\n%%EOF\n",
        company_id=company_id,
    )
    output = u.add(
        "report_outputs",
        id=output_id,
        revision_id=revision["id"],
        audience_key="full",
        file_ref_id=output_ref["id"],
        config_digest=digest(revision["delivery_config"]),
        output_format="pdf",
        author_name="가상 작성자",
        purpose="review",
    )
    u.add(
        "review_request_outputs",
        review_request_id=review_id,
        output_id=output["id"],
    )


def test_승인후_회사관리자강등은_실제보고서와_검토조회API에_즉시반영된다(
    company_case,
):
    request, users, runtime = company_case
    runtime, _, report_id, _, review_id, _ = _seed_company_review(company_case)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        report_row = u.get("reports", report_id)
        company_id = report_row["owner_company_id"]
        _add_review_output(u, runtime, users, company_id, review_id)
        # Seed an already-decided request so the test checks authorization after approval.
        u.change("review_requests", {"id": review_id}, status="approved")

    assert_success(
        "/reports/{report_id}",
        "get",
        request("alice", "GET", f"/reports/{report_id}"),
    )
    assert_success(
        "/review-requests/{review_id}",
        "get",
        request("alice", "GET", f"/review-requests/{review_id}"),
    )

    _set_company_admin(request, runtime, company_id, users["bob"], True)
    _set_company_admin(request, runtime, company_id, users["alice"], False)

    assert_error(
        request("alice", "GET", f"/reports/{report_id}"),
        404,
        "RESOURCE_NOT_FOUND",
    )
    assert_error(
        request("alice", "GET", f"/review-requests/{review_id}"),
        404,
        "RESOURCE_NOT_FOUND",
    )
