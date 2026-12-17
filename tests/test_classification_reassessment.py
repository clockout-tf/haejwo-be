"""정책·감사·파생물 보류·재평가 Job의 원자성을 확인한다."""

import pytest

from app.core.exceptions import AppError
from app.modules.classification import (
    authorize_resource_access,
    effective_policy,
    request_policy_change,
)
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute

pytest_plugins = ("tests.test_classification_api",)


def _use_document(runtime, seeded, document_id):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        version = u.add(
            "document_versions",
            owner_id=seeded["owner_id"],
            document_id=document_id,
            version_no=1,
            parent_version_id=None,
            source_version_ref=None,
            file_ref_id=None,
            extraction_version="test",
            extracted_text="가상 근거",
            extraction_metadata={},
            source_modified_at=None,
        )
        u.change("documents", {"id": document_id}, latest_version_id=version["id"])
        u.change(
            "report_revisions",
            {"id": seeded["revision_id"]},
            source_refs=[
                {
                    "kind": "document",
                    "version_id": version["id"],
                    "locator": "본문",
                    "extraction_version": "test",
                }
            ],
        )


def test_원본_상향과_파생물_보류가_원자적이며_실제_재평가_작업으로_해제된다(
    classification_http,
):
    client, seeded, document_id, _, _ = classification_http
    runtime = client.app.state.runtime
    _use_document(runtime, seeded, document_id)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        request_policy_change(
            u,
            seeded["owner_id"],
            "document",
            document_id,
            {
                "target_classification": "L3",
                "expected_policy_version": 1,
                "reason": "가상 정책 강화",
            },
        )
        job = u.one("jobs", kind="classification_reassessment", target_id=document_id)
        assert job is not None
        policy = effective_policy(u, "report", seeded["report_id"])
        assert policy.classification == "L3"
        assert policy.reassessment_state == "pending"
        with pytest.raises(AppError):
            authorize_resource_access(
                u, seeded["owner_id"], "report", seeded["report_id"], "read"
            )
    assert execute(runtime, job["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        policy = authorize_resource_access(
            u, seeded["owner_id"], "report", seeded["report_id"], "read"
        )
        assert policy.reassessment_state == "ready"
        assert policy.classification == "L3"
        assert u.get("jobs", job["id"])["status"] == "succeeded"


def test_감사_저장_실패시_정책과_요청과_재평가_등록이_모두_롤백된다(
    classification_http, monkeypatch
):
    client, seeded, document_id, _, _ = classification_http
    runtime = client.app.state.runtime
    from app.modules.classification import changes

    def fail_audit(*args, **kwargs):
        raise RuntimeError("가상 감사 저장 실패")

    monkeypatch.setattr(changes, "audit_policy", fail_audit)
    with pytest.raises(RuntimeError):
        with runtime.engine.begin() as connection:
            request_policy_change(
                UnitOfWork(connection),
                seeded["owner_id"],
                "document",
                document_id,
                {
                    "target_classification": "L3",
                    "expected_policy_version": 1,
                    "reason": "가상 정책 강화",
                },
            )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert effective_policy(u, "document", document_id).classification == "L1"
        assert not u.rows("classification_requests", resource_id=document_id)
        assert not u.rows(
            "jobs", kind="classification_reassessment", target_id=document_id
        )
