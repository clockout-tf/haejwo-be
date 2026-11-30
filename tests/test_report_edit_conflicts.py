"""임시 보고서 편집·검수 경합의 PostgreSQL 회귀 검증."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.report import service as report
from app.modules.review import service as review
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import LocalStorage
from app.use_cases import review_flow
from app.use_cases.review_flow import commit_edit


class _TestRenderer:
    def render(self, title: str, body: dict, author: str) -> bytes:
        section_text = "\n".join(section["text"] for section in body["sections"])
        return f"rendered:{title}:{section_text}:{author}".encode()


def _seed_report(engine):
    owner_id, reviewer_id = str(uuid4()), str(uuid4())
    workflow_id, run_id, report_id, revision_id = (str(uuid4()) for _ in range(4))
    body = {
        "sections": [
            {
                "id": "summary",
                "order": 1,
                "title": "요약",
                "text": "처음 정식 저장된 내용",
                "source_refs": [],
                "tables": [],
            }
        ],
        "followups": [],
    }
    config = {
        "recipients": [
            {
                "email": "recipient@example.test",
                "address_kind": "to",
                "visible_section_ids": ["summary"],
                "attachment_ref_ids": [],
                "recipient_role": "recipient",
                "required_recipient": True,
                "visible_followup_keys": [],
                "visible_assignee_keys": [],
                "visible_deadline_keys": [],
                "visible_source_ref_keys": [],
                "visible_recipient_emails": [],
            }
        ],
        "attachment_ref_ids": [],
        "output_format": "pdf",
        "output_source_ids": [],
    }
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        for user_id, suffix in ((owner_id, "owner"), (reviewer_id, "reviewer")):
            u.add(
                "users",
                id=user_id,
                google_sub=f"edit-race-{user_id}",
                email=f"{suffix}-{user_id}@example.test",
                display_name=suffix,
                status="active",
                state_version=0,
            )
        u.add(
            "workflows",
            id=workflow_id,
            owner_id=owner_id,
            start_key=f"edit-race-{workflow_id}",
        )
        u.add(
            "workflow_runs",
            id=run_id,
            workflow_id=workflow_id,
            owner_id=owner_id,
            kind="manual",
            status="editing",
            settings_snapshot={},
            period_start=u.timestamp,
            period_end=u.timestamp + timedelta(days=365),
            state_version=1,
        )
        u.add(
            "reports",
            id=report_id,
            workflow_id=workflow_id,
            owner_id=owner_id,
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        u.add(
            "report_revisions",
            id=revision_id,
            owner_id=owner_id,
            workflow_id=workflow_id,
            report_id=report_id,
            run_id=run_id,
            version_no=1,
            title="임시 보고서",
            body=body,
            source_refs=[],
            delivery_config=config,
            created_by=owner_id,
        )
        u.change("reports", {"id": report_id}, latest_revision_id=revision_id)
        u.add("active_slots", owner_id=owner_id, run_id=run_id, acquired_at=u.timestamp)
        u.add(
            "review_assignments",
            workflow_id=workflow_id,
            reviewer_id=reviewer_id,
            assigned_by=owner_id,
            assigned_at=u.timestamp,
        )
        old_review = u.add(
            "review_requests",
            revision_id=revision_id,
            workflow_id=workflow_id,
            reviewer_id=reviewer_id,
            status="pending",
            assigned_at=u.timestamp,
            requested_at=u.timestamp,
            config_digest="old-config",
        )
        edit = report.start_edit(
            u,
            owner_id,
            {"expected_revision_id": revision_id, "observed_review_id": None},
            {"report_id": report_id},
            {},
            SimpleNamespace(),
        )
    return {
        "owner_id": owner_id,
        "reviewer_id": reviewer_id,
        "workflow_id": workflow_id,
        "run_id": run_id,
        "report_id": report_id,
        "revision_id": revision_id,
        "review_id": old_review["id"],
        "edit_id": edit["id"],
        "body": body,
        "config": config,
    }


def _dirty_draft(engine, seeded):
    draft_body = {
        "sections": [
            {
                "id": "summary",
                "order": 1,
                "title": "요약",
                "text": "작성자가 편집한 최신 내용",
                "source_refs": [],
                "tables": [],
            }
        ],
        "followups": [],
    }
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        row = u.get("edit_sessions", seeded["edit_id"])
        return report.save_draft(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": row["draft_version"],
                "draft": {
                    "title": "임시 보고서",
                    "body": draft_body,
                    "delivery_config": seeded["config"],
                },
            },
            {"edit_id": seeded["edit_id"]},
            {},
            SimpleNamespace(),
        )


def test_postgresql_오래된_임시_저장은_최신_초안을_덮어쓰지_않는다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    saved = _dirty_draft(engine, seeded)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as conflict:
            report.save_draft(
                u,
                seeded["owner_id"],
                {
                    "expected_revision_id": seeded["revision_id"],
                    "expected_draft_version": 0,
                    "draft": {
                        "title": "오래된 탭 내용",
                        "body": seeded["body"],
                        "delivery_config": seeded["config"],
                    },
                },
                {"edit_id": seeded["edit_id"]},
                {},
                SimpleNamespace(),
            )
        latest = u.get("edit_sessions", seeded["edit_id"])

    engine.dispose()
    assert conflict.value.info["code"] == "DRAFT_VERSION_CONFLICT"
    assert saved["draft_version"] == 1
    assert (
        latest["draft_body"]["body"]["sections"][0]["text"]
        == "작성자가 편집한 최신 내용"
    )


def test_postgresql_정식_수정은_이전_검토를_대체하고_새_버전을_보존한다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    saved = _dirty_draft(engine, seeded)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = commit_edit(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": saved["draft_version"],
            },
            {"edit_id": seeded["edit_id"]},
            {},
            SimpleNamespace(),
        )
        report_row = u.get("reports", seeded["report_id"])
        old_review = u.one("review_requests", revision_id=seeded["revision_id"])
        edit = u.get("edit_sessions", seeded["edit_id"])

    engine.dispose()
    assert revision["parent_revision_id"] == seeded["revision_id"]
    assert report_row["latest_revision_id"] == revision["id"]
    assert revision["version_no"] == 2
    assert revision["body"]["sections"][0]["text"] == "작성자가 편집한 최신 내용"
    assert old_review["status"] == "superseded"
    assert edit["status"] == "committed"


def test_postgresql_수정후_새_출력으로_새_버전_검토요청을_완료한다(
    postgres_database_url, tmp_path
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    saved = _dirty_draft(engine, seeded)
    app = SimpleNamespace(renderer=_TestRenderer(), storage=LocalStorage(tmp_path))

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        new_revision = commit_edit(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": saved["draft_version"],
            },
            {"edit_id": seeded["edit_id"]},
            {},
            app,
        )
        old_review = u.get("review_requests", seeded["review_id"])

        report.prepare_job(u, {"target_id": new_revision["id"]}, app)
        output_ids = [
            output["id"]
            for output in u.rows("report_outputs", revision_id=new_revision["id"])
        ]
        new_review, reviewer_id, workflow_id, superseded = review.request_review(
            u,
            seeded["owner_id"],
            {"expected_revision_id": new_revision["id"], "output_ids": output_ids},
            {"report_id": seeded["report_id"]},
            {},
            app,
        )
        saved_review = u.get("review_requests", new_review["id"])
        saved_run = u.get("workflow_runs", seeded["run_id"])
        saved_outputs = u.rows("report_outputs", revision_id=new_revision["id"])

    engine.dispose()
    assert old_review["status"] == "superseded"
    assert saved_review["revision_id"] == new_revision["id"]
    assert saved_review["status"] == "pending"
    assert len(saved_outputs) == 2
    assert {output["id"] for output in saved_outputs} == set(output_ids)
    assert reviewer_id == seeded["reviewer_id"]
    assert workflow_id == seeded["workflow_id"]
    assert superseded == []
    assert saved_run["status"] == "review_pending"


def test_postgresql_미확정_편집이_있으면_새_검토요청을_거절한다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    _dirty_draft(engine, seeded)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as conflict:
            review.request_review(
                u,
                seeded["owner_id"],
                {"expected_revision_id": seeded["revision_id"], "output_ids": []},
                {"report_id": seeded["report_id"]},
                {},
                SimpleNamespace(),
            )
        requests = u.rows("review_requests", revision_id=seeded["revision_id"])

    engine.dispose()
    assert conflict.value.info["code"] == "UNCOMMITTED_CHANGES"
    assert len(requests) == 1
    assert requests[0]["status"] == "pending"


def test_postgresql_편집과_승인_경합은_이전_검토결과를_적용하지_않는다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url, pool_size=2, max_overflow=0)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    saved = _dirty_draft(engine, seeded)
    barrier = Barrier(2)

    def commit_revision():
        barrier.wait()
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            body = {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": saved["draft_version"],
            }
            path = {"edit_id": seeded["edit_id"]}
            participants = review_flow.mutation_users(
                u, seeded["owner_id"], "commitEdit", body, path
            )
            u.lock_users(*participants)
            assert (
                review_flow.mutation_users(
                    u, seeded["owner_id"], "commitEdit", body, path
                )
                <= participants
            )
            return commit_edit(
                u,
                seeded["owner_id"],
                body,
                path,
                {},
                SimpleNamespace(),
            )["id"]

    def request_review_for_old_revision():
        barrier.wait()
        try:
            with engine.begin() as connection:
                u = UnitOfWork(connection)
                body = {
                    "expected_revision_id": seeded["revision_id"],
                    "expected_config_digest": digest(seeded["config"]),
                }
                path = {"review_id": seeded["review_id"]}
                participants = review_flow.mutation_users(
                    u, seeded["reviewer_id"], "approveReport", body, path
                )
                u.lock_users(*participants)
                assert (
                    review_flow.mutation_users(
                        u, seeded["reviewer_id"], "approveReport", body, path
                    )
                    <= participants
                )
                review.approval_context(
                    u,
                    seeded["reviewer_id"],
                    body,
                    path,
                    SimpleNamespace(),
                    lock=True,
                )
        except AppError as error:
            return error.info["code"]
        return "unexpected_review_success"

    with ThreadPoolExecutor(max_workers=2) as pool:
        commit_future = pool.submit(commit_revision)
        review_future = pool.submit(request_review_for_old_revision)
        new_revision_id = commit_future.result(timeout=10)
        review_result = review_future.result(timeout=10)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        latest = u.get("reports", seeded["report_id"])["latest_revision_id"]
        old_reviews = u.rows("review_requests", revision_id=seeded["revision_id"])
        new_reviews = u.rows("review_requests", revision_id=new_revision_id)
    engine.dispose()

    assert review_result in {"UNCOMMITTED_CHANGES", "APPROVAL_ALREADY_DECIDED"}
    assert latest == new_revision_id
    assert old_reviews[0]["status"] == "superseded"
    assert new_reviews == []
