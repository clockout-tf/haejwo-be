"""기밀 변경 요청·결정 감사의 행위자·버전·보존 회귀."""

from datetime import timedelta

import pytest
import sqlalchemy as sa

from app.modules.classification import (
    decide_policy_request,
    initialize_policy,
    request_policy_change,
)
from app.platform.database.store import UnitOfWork

pytest_plugins = ("tests.test_classification_service",)


def test_요청과_승인_감사는_정책정보만_기록하고_180일간_보존한다(
    classification_case,
):
    engine, users, document_id = classification_case
    author_id = users["author"]
    reviewer_id = users["reviewer"]
    body_marker = "synthetic-private-document-body-4fc2"

    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        version = uow.add(
            "document_versions",
            owner_id=author_id,
            document_id=document_id,
            version_no=1,
            parent_version_id=None,
            source_version_ref=None,
            file_ref_id=None,
            extraction_version="test-v1",
            extracted_text=body_marker,
            extraction_metadata=None,
            source_modified_at=None,
            owner_kind="user",
            owner_company_id=None,
            source_copy_version_id=None,
            created_by=author_id,
        )
        uow.change("documents", {"id": document_id}, latest_version_id=version["id"])
        initialize_policy(uow, "document", document_id, "L1", author_id)
        request = request_policy_change(
            uow,
            author_id,
            "document",
            document_id,
            {
                "target_classification": "L3",
                "expected_policy_version": 1,
                "reason": "합성 문서 보호를 위해 등급 상향",
            },
        )

    with engine.begin() as connection:
        uow = UnitOfWork(connection)
        decision = decide_policy_request(
            uow,
            reviewer_id,
            request["id"],
            {
                "decision": "approve",
                "reason": "독립 검토 완료",
                "expected_policy_version": 2,
            },
            decision_authorizer=lambda _request: None,
        )
        request_row = uow.get("classification_requests", request["id"])
        audits = uow.rows(
            "classification_audit_events",
            request_id=request["id"],
        )

    assert decision["status"] == "approved"
    assert request_row["requested_by"] == author_id
    assert request_row["decided_by"] == reviewer_id
    assert request_row["reason"] == "합성 문서 보호를 위해 등급 상향"
    assert request_row["decision_reason"] == "독립 검토 완료"
    assert {audit["event_type"] for audit in audits} == {"requested", "approved"}

    requested_audit = next(
        audit for audit in audits if audit["event_type"] == "requested"
    )
    approved_audit = next(
        audit for audit in audits if audit["event_type"] == "approved"
    )
    assert requested_audit["actor_user_id"] == author_id
    assert requested_audit["reason"] == request_row["reason"]
    assert requested_audit["policy_version"] == 2
    assert requested_audit["before_policy"]["classification"] == "L1"
    assert requested_audit["before_policy"]["policy_version"] == 1
    assert requested_audit["after_policy"]["classification"] == "L3"
    assert requested_audit["after_policy"]["policy_version"] == 2
    assert approved_audit["actor_user_id"] == reviewer_id
    assert approved_audit["reason"] == request_row["decision_reason"]
    assert approved_audit["policy_version"] == 3
    assert approved_audit["before_policy"]["policy_version"] == 2
    assert approved_audit["after_policy"]["policy_version"] == 3
    for audit in audits:
        assert audit["expires_at"] - audit["created_at"] == timedelta(days=180)
        assert set(audit["after_policy"]) == {
            "resource_type",
            "resource_id",
            "classification",
            "confirmation_state",
            "owner_only_read",
            "sole_viewer_user_id",
            "policy_version",
            "reassessment_state",
        }
    assert body_marker not in repr(audits)

    with pytest.raises(sa.exc.DBAPIError):
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "DELETE FROM classification_audit_events "
                    "WHERE request_id = :request_id"
                ),
                {"request_id": request["id"]},
            )
    with engine.connect() as connection:
        remaining = connection.execute(
            sa.text(
                "SELECT count(*) FROM classification_audit_events "
                "WHERE request_id = :request_id"
            ),
            {"request_id": request["id"]},
        ).scalar_one()
    assert remaining == 2
