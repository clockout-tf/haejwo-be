"""회사 보고서 편집본의 기여자 승계와 독립 검토 경계를 검증한다."""

from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.config import Config
from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.report import service as report
from app.modules.review import service as review
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.use_cases import review_flow


def test_회사_보고서_편집본은_기존_기여자를_보존해_이전작성자의_검토자_재배정을_막는다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    company_id = str(uuid4())
    previous_author_id = str(uuid4())
    current_author_id = str(uuid4())
    restored_author_id = str(uuid4())
    unrelated_author_id = str(uuid4())
    workflow_id = str(uuid4())
    run_id = str(uuid4())
    unrelated_workflow_id = str(uuid4())
    unrelated_run_id = str(uuid4())
    report_id = str(uuid4())
    unrelated_report_id = str(uuid4())
    restored_revision_id = str(uuid4())
    previous_revision_id = str(uuid4())
    unrelated_revision_id = str(uuid4())
    work_context = {"kind": "company", "company_id": company_id, "org_id": None}
    body = {
        "sections": [
            {
                "id": "summary",
                "order": 1,
                "title": "요약",
                "text": "기존 내용을 이어 편집합니다.",
                "source_refs": [],
                "tables": [],
            }
        ],
        "followups": [],
    }
    delivery_config = {
        "recipients": [],
        "attachment_ref_ids": [],
        "output_source_ids": [],
        "output_format": "pdf",
    }

    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            u.add(
                "companies",
                id=company_id,
                name="기여자 승계 시험 회사",
                status="active",
                revision=1,
                authz_revision=1,
                quota_bytes=0,
            )
            for user_id, name in (
                (previous_author_id, "이전작성자"),
                (current_author_id, "현재작성자"),
                (restored_author_id, "복원원문작성자"),
                (unrelated_author_id, "다른보고서작성자"),
            ):
                u.add(
                    "users",
                    id=user_id,
                    google_sub=f"contributor-handoff-{user_id}",
                    email=f"{user_id}@example.test",
                    display_name=name,
                    status="active",
                    state_version=1,
                )
                u.add(
                    "company_memberships",
                    company_id=company_id,
                    user_id=user_id,
                    active=True,
                    is_admin=False,
                    revision=1,
                )

            workflow = u.add(
                "workflows",
                id=workflow_id,
                owner_kind="company",
                owner_company_id=company_id,
                work_context=work_context,
                assignee_user_id=current_author_id,
                start_key=f"contributor-handoff-{uuid4()}",
            )
            run = u.add(
                "workflow_runs",
                id=run_id,
                workflow_id=workflow["id"],
                owner_kind="company",
                owner_company_id=company_id,
                work_context=work_context,
                assignee_user_id=current_author_id,
                kind="manual",
                status="editing",
                settings_snapshot={},
                template_id=None,
                period_start=u.timestamp,
                period_end=u.timestamp + timedelta(days=1),
                state_version=1,
                completion_policy="independent_review",
                assignment_epoch=1,
            )
            unrelated_workflow = u.add(
                "workflows",
                id=unrelated_workflow_id,
                owner_kind="company",
                owner_company_id=company_id,
                work_context=work_context,
                assignee_user_id=current_author_id,
                start_key=f"contributor-handoff-unrelated-{uuid4()}",
            )
            unrelated_run = u.add(
                "workflow_runs",
                id=unrelated_run_id,
                workflow_id=unrelated_workflow["id"],
                owner_kind="company",
                owner_company_id=company_id,
                work_context=work_context,
                assignee_user_id=current_author_id,
                kind="manual",
                status="editing",
                settings_snapshot={},
                template_id=None,
                period_start=u.timestamp,
                period_end=u.timestamp + timedelta(days=1),
                state_version=1,
                completion_policy="independent_review",
                assignment_epoch=1,
            )
            report_row = u.add(
                "reports",
                id=report_id,
                owner_kind="company",
                owner_company_id=company_id,
                work_context=work_context,
                workflow_id=workflow["id"],
                known_max_version=2,
                state_version=1,
            )
            restored_revision = u.add(
                "report_revisions",
                id=restored_revision_id,
                owner_kind="company",
                owner_company_id=company_id,
                work_context=work_context,
                workflow_id=workflow["id"],
                report_id=report_row["id"],
                run_id=run["id"],
                version_no=1,
                title="복원 대상 원문",
                body=body,
                template_id=None,
                source_refs=[],
                delivery_config=delivery_config,
                created_by=restored_author_id,
                contributor_ids=[],
                completion_policy="independent_review",
            )
            previous_revision = u.add(
                "report_revisions",
                id=previous_revision_id,
                owner_kind="company",
                owner_company_id=company_id,
                work_context=work_context,
                workflow_id=workflow["id"],
                report_id=report_row["id"],
                run_id=run["id"],
                version_no=2,
                title="기존 보고서",
                body=body,
                template_id=None,
                source_refs=[],
                delivery_config=delivery_config,
                created_by=previous_author_id,
                contributor_ids=[],
                completion_policy="independent_review",
            )
            unrelated_report = u.add(
                "reports",
                id=unrelated_report_id,
                owner_kind="company",
                owner_company_id=company_id,
                work_context=work_context,
                workflow_id=unrelated_workflow["id"],
                known_max_version=1,
                state_version=1,
            )
            unrelated_revision = u.add(
                "report_revisions",
                id=unrelated_revision_id,
                owner_kind="company",
                owner_company_id=company_id,
                work_context=work_context,
                workflow_id=unrelated_workflow["id"],
                report_id=unrelated_report["id"],
                run_id=unrelated_run["id"],
                version_no=1,
                title="다른 보고서",
                body=body,
                template_id=None,
                source_refs=[],
                delivery_config=delivery_config,
                created_by=unrelated_author_id,
                contributor_ids=[unrelated_author_id],
                completion_policy="independent_review",
            )
            u.change(
                "reports",
                {"id": unrelated_report["id"]},
                latest_revision_id=unrelated_revision["id"],
            )
            u.change(
                "reports",
                {"id": report_row["id"]},
                latest_revision_id=previous_revision["id"],
            )
            u.add(
                "active_slots",
                owner_id=current_author_id,
                run_id=run["id"],
                acquired_at=u.timestamp,
            )
            app = SimpleNamespace(config=Config(_env_file=None, use_test_adapters=True))
            edit = report.start_edit(
                u,
                current_author_id,
                {
                    "expected_revision_id": previous_revision["id"],
                    "observed_review_id": None,
                },
                {"report_id": report_row["id"]},
                {},
                app,
                approval_for_revision=review.approval_for_revision,
            )
            draft = edit["draft"]
            draft["title"] = "편집한 보고서"
            draft["body"]["sections"][0]["text"] = "현재 작성자가 수정한 내용입니다."
            saved = report.save_draft(
                u,
                current_author_id,
                {
                    "expected_revision_id": previous_revision["id"],
                    "expected_draft_version": edit["draft_version"],
                    "draft": draft,
                },
                {"edit_id": edit["id"]},
                {},
                app,
            )
            edited_revision_dto, _ = report.commit_edit(
                u,
                current_author_id,
                {
                    "expected_revision_id": previous_revision["id"],
                    "expected_draft_version": saved["draft_version"],
                },
                {"edit_id": edit["id"]},
                {},
                app,
            )
            edited_revision = u.get("report_revisions", edited_revision_dto["id"])

            assert edited_revision["parent_revision_id"] == previous_revision["id"]
            assert edited_revision["created_by"] == current_author_id
            assert edited_revision["contributor_ids"] == [
                previous_author_id,
                current_author_id,
            ]

            u.add(
                "review_assignments",
                workflow_id=workflow["id"],
                reviewer_id=unrelated_author_id,
                assigned_by=current_author_id,
                assigned_at=u.timestamp,
            )

            with pytest.raises(AppError) as denied:
                review_flow.set_reviewer(
                    u,
                    current_author_id,
                    {
                        "reviewer_id": previous_author_id,
                        "expected_revision_id": edited_revision["id"],
                    },
                    {"report_id": report_row["id"]},
                    {},
                    app,
                )

            assert denied.value.info.get("code") == "SELF_APPROVAL"
            assert denied.value.status == 403
            assert (
                u.one("review_assignments", workflow_id=workflow["id"])["reviewer_id"]
                == unrelated_author_id
            )

            u.change(
                "review_assignments",
                {"workflow_id": workflow["id"]},
                reviewer_id=previous_author_id,
                assigned_by=current_author_id,
                assigned_at=u.timestamp,
            )
            pending_review = u.add(
                "review_requests",
                revision_id=edited_revision["id"],
                workflow_id=workflow["id"],
                reviewer_id=previous_author_id,
                status="pending",
                assigned_at=u.timestamp,
                requested_at=u.timestamp,
                config_digest=digest(edited_revision["delivery_config"]),
            )

            with pytest.raises(AppError) as approval_denied:
                review_flow.approve(
                    u,
                    previous_author_id,
                    {
                        "expected_revision_id": edited_revision["id"],
                        "expected_config_digest": digest(
                            edited_revision["delivery_config"]
                        ),
                    },
                    {"review_id": pending_review["id"]},
                    {},
                    app,
                )

            assert approval_denied.value.info.get("code") == "SELF_APPROVAL"
            assert approval_denied.value.status == 403
            assert u.one("approvals", revision_id=edited_revision["id"]) is None
            assert u.one(
                "review_requests",
                id=pending_review["id"],
                status="pending",
            )

            restored_revision_row = report.new_revision(
                u,
                u.get("reports", report_row["id"]),
                run,
                body,
                "복원한 보고서",
                delivery_config,
                [],
                restored=restored_revision["id"],
            )
            assert restored_revision_row["parent_revision_id"] == edited_revision["id"]
            assert restored_revision_row["restored_from_id"] == restored_revision_id
            assert restored_revision_row["contributor_ids"] == [
                previous_author_id,
                current_author_id,
                restored_author_id,
            ]
            assert unrelated_author_id not in restored_revision_row["contributor_ids"]

            u.change(
                "review_assignments",
                {"workflow_id": workflow["id"]},
                reviewer_id=restored_author_id,
                assigned_by=current_author_id,
                assigned_at=u.timestamp,
            )
            u.change(
                "review_requests",
                {"id": pending_review["id"]},
                status="superseded",
            )
            restored_review = u.add(
                "review_requests",
                revision_id=restored_revision_row["id"],
                workflow_id=workflow["id"],
                reviewer_id=restored_author_id,
                status="pending",
                assigned_at=u.timestamp,
                requested_at=u.timestamp,
                config_digest=digest(restored_revision_row["delivery_config"]),
            )

            with pytest.raises(AppError) as restored_author_denied:
                review_flow.approve(
                    u,
                    restored_author_id,
                    {
                        "expected_revision_id": restored_revision_row["id"],
                        "expected_config_digest": digest(
                            restored_revision_row["delivery_config"]
                        ),
                    },
                    {"review_id": restored_review["id"]},
                    {},
                    app,
                )

            assert restored_author_denied.value.info.get("code") == "SELF_APPROVAL"
            assert restored_author_denied.value.status == 403
            assert u.one("approvals", revision_id=restored_revision_row["id"]) is None

            with pytest.raises(AppError) as unrelated_revision_denied:
                report.new_revision(
                    u,
                    u.get("reports", report_row["id"]),
                    run,
                    body,
                    "다른 보고서 원문은 복원할 수 없음",
                    delivery_config,
                    [],
                    restored=unrelated_revision["id"],
                )

            assert unrelated_revision_denied.value.info.get("code") == "INVALID_STATE"
    finally:
        engine.dispose()
