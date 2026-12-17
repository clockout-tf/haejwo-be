"""Review visibility and approval previews use current classification policy."""

from datetime import timedelta

import pytest

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.classification import initialize_policy
from app.modules.review import service as review
from app.platform.database.store import UnitOfWork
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
