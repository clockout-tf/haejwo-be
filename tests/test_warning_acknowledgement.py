"""민감 WARN 확인과 전달 재개 경계를 검증한다."""

from datetime import timedelta
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.modules.review.retention import RETENTION as REVIEW_RETENTION
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.workers.engine import execute, reserve_dispatch
from scripts.seed import seed

pytest_plugins = (
    "tests.test_report_edit_conflicts",
    "tests.test_drive_storage",
)

WARN_VALUE = "4111 1111 1111 1112"


def _post(post, role, path, body, key):
    return post(role, path, body, key)


def _request_review(post, seeded, outputs):
    response = _post(
        post,
        "owner",
        f"/api/v1/reports/{seeded['report_id']}/review-requests",
        {
            "expected_revision_id": seeded["revision_id"],
            "output_ids": [output["id"] for output in outputs],
        },
        f"warning-review-{uuid4()}",
    )
    assert response.status_code == 201, response.json()
    return response.json()["data"]


def _plant_warning(runtime, revision_id):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = u.get("report_revisions", revision_id)
        body = revision["body"]
        body["sections"][0]["text"] = f"카드 식별 후보 {WARN_VALUE}"
        u.change("report_revisions", {"id": revision_id}, body=body)


def _ack(post, review_id, revision_id, digest, key, *, role="reviewer"):
    return _post(
        post,
        role,
        f"/api/v1/review-requests/{review_id}/sensitive-warning-acknowledgements",
        {
            "expected_revision_id": revision_id,
            "expected_warning_set_digest": digest,
        },
        key,
    )


def test_확인_기록은_전달을_실행하지_않고_재요청에_멱등하다(review_http_case, caplog):
    runtime, seeded, outputs, _, post = review_http_case
    review = _request_review(post, seeded, outputs)
    _plant_warning(runtime, seeded["revision_id"])

    response = post(
        "reviewer",
        f"/api/v1/review-requests/{review['id']}",
        {},
        f"warning-detail-{uuid4()}",
        method="GET",
    )
    assert response.status_code == 200, response.json()
    detail = response.json()["data"]
    acknowledgement = detail["sensitive_warning_acknowledgement"]
    assert acknowledgement["status"] == "required"
    assert acknowledgement["can_acknowledge"] is True
    assert WARN_VALUE not in str(acknowledgement)
    assert acknowledgement["warning_summary"]
    owner_attempt = _ack(
        post,
        review["id"],
        seeded["revision_id"],
        acknowledgement["warning_set_digest"],
        f"warning-ack-owner-{uuid4()}",
        role="owner",
    )
    assert owner_attempt.status_code == 403
    assert owner_attempt.json()["error"]["code"] == "SELF_APPROVAL"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        before = {
            table: len(u.rows(table, live=False))
            for table in ("jobs", "delivery_messages", "storage_tasks")
        }

    invalid = _ack(
        post,
        review["id"],
        seeded["revision_id"],
        "0" * 64,
        f"warning-ack-invalid-{uuid4()}",
    )
    assert invalid.status_code == 409
    assert invalid.json()["error"]["code"] == "REVISION_CONFLICT"
    assert WARN_VALUE not in invalid.text

    key = f"warning-ack-{uuid4()}"
    response = _ack(
        post,
        review["id"],
        seeded["revision_id"],
        acknowledgement["warning_set_digest"],
        key,
    )
    assert response.status_code == 201, response.json()
    assert response.json()["data"]["status"] == "acknowledged"
    assert response.json()["data"]["can_acknowledge"] is False
    assert WARN_VALUE not in response.text
    replay = _ack(
        post,
        review["id"],
        seeded["revision_id"],
        acknowledgement["warning_set_digest"],
        key,
    )
    assert replay.status_code == 201, replay.json()
    assert replay.json()["data"]["status"] == "acknowledged"
    assert replay.json()["data"]["can_acknowledge"] is False
    assert WARN_VALUE not in replay.text

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        after = {
            table: len(u.rows(table, live=False))
            for table in ("jobs", "delivery_messages", "storage_tasks")
        }
        [row] = u.rows(
            "report_warning_acknowledgements",
            review_request_id=review["id"],
            live=False,
        )
        assert WARN_VALUE not in str(row)
        assert row["warning_summary"] == acknowledgement["warning_summary"]
        assert row["ownership_user_id"] == seeded["owner_id"]
        assert row["ownership_company_id"] is None
        assert row["expires_at"] - row["created_at"] == timedelta(days=90)
        assert "report_warning_acknowledgements" in REVIEW_RETENTION.tables
        u.change(
            "report_warning_acknowledgements",
            {"id": row["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        REVIEW_RETENTION.minimize(
            u,
            "report_warning_acknowledgements",
            {"id": row["id"]},
            independent=True,
        )
        minimized = u.one("report_warning_acknowledgements", id=row["id"], live=False)
        assert minimized["access_state"] == "purged"
        assert all(
            minimized[field] is None
            for field in (
                "review_request_id",
                "revision_id",
                "reviewer_id",
                "warning_set_digest",
                "warning_summary",
                "rule_version",
                "acknowledged_at",
                "ownership_kind",
                "ownership_user_id",
                "ownership_company_id",
            )
        )
    assert after == before
    assert WARN_VALUE not in caplog.text


def test_확인_대기_Job은_다음_dispatch_poll에서_같은_작업으로_재개한다(
    review_http_case, monkeypatch
):
    runtime, seeded, outputs, _, post = review_http_case
    review = _request_review(post, seeded, outputs)
    _plant_warning(runtime, seeded["revision_id"])
    approved = post(
        "reviewer",
        f"/api/v1/review-requests/{review['id']}/approve",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_config_digest": review["config_digest"],
        },
        f"warning-approve-{uuid4()}",
    )
    assert approved.status_code == 201, approved.json()
    approval_id = approved.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [message] = u.rows("delivery_messages", approval_id=approval_id)
        [job] = u.rows("jobs", kind="send_message", target_id=message["id"])

    calls = []
    original_send = runtime.adapters.send

    def send(*args):
        calls.append(args)
        return original_send(*args)

    monkeypatch.setattr(runtime.adapters, "send", send)
    assert not execute(runtime, job["id"])
    assert calls == []
    with runtime.engine.begin() as connection:
        blocked = UnitOfWork(connection).get("jobs", job["id"])
        assert blocked["status"] == "blocked"
        assert blocked["error_code"] == "SENSITIVE_WARNING_ACK_REQUIRED"

    detail = post(
        "reviewer",
        f"/api/v1/review-requests/{review['id']}",
        {},
        f"warning-detail-{uuid4()}",
        method="GET",
    ).json()["data"]
    acknowledgement = detail["sensitive_warning_acknowledgement"]
    assert acknowledgement["can_acknowledge"] is True
    ack_response = _ack(
        post,
        review["id"],
        seeded["revision_id"],
        acknowledgement["warning_set_digest"],
        f"warning-ack-{uuid4()}",
    )
    assert ack_response.status_code == 201, ack_response.json()
    assert calls == []

    resumed = reserve_dispatch(runtime)
    assert job["id"] in resumed
    with runtime.engine.begin() as connection:
        pending = UnitOfWork(connection).get("jobs", job["id"])
        assert pending["status"] == "pending"
        assert pending["error_code"] is None
        assert UnitOfWork(connection).rows(
            "jobs", kind="send_message", target_id=message["id"], live=False
        ) == [pending]

    assert execute(runtime, job["id"])
    assert len(calls) == 1
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", job["id"])["status"] == "succeeded"
        assert u.get("delivery_messages", message["id"])["status"] == "accepted"


def test_검사실패한_WARN은_다른_due_작업을_막지_않고_복구후_한번_재개한다(
    review_http_case, monkeypatch, caplog
):
    runtime, seeded, outputs, _, post = review_http_case
    review = _request_review(post, seeded, outputs)
    _plant_warning(runtime, seeded["revision_id"])
    approved = post(
        "reviewer",
        f"/api/v1/review-requests/{review['id']}/approve",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_config_digest": review["config_digest"],
        },
        f"warning-approve-{uuid4()}",
    )
    assert approved.status_code == 201, approved.json()
    approval_id = approved.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [message] = u.rows("delivery_messages", approval_id=approval_id)
        [warning_job] = u.rows("jobs", kind="send_message", target_id=message["id"])

    sent = []
    original_send = runtime.adapters.send

    def record_send(*args):
        sent.append(args)
        return original_send(*args)

    monkeypatch.setattr(runtime.adapters, "send", record_send)
    assert not execute(runtime, warning_job["id"])
    assert sent == []

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        unrelated = u.add(
            "jobs",
            owner_id=seeded["owner_id"],
            kind="notify",
            target_id=str(uuid4()),
            effect_key=f"unrelated-due-{uuid4()}",
            status="pending",
            attempt_count=0,
            recovery_round=0,
            lease_epoch=0,
            input_ref={},
            reconcile_count=0,
        )
    from app.modules.report import sensitive_guard

    original_scan_blocks = sensitive_guard.scan_blocks

    def detector_failure(_blocks):
        raise RuntimeError("synthetic detector failure")

    monkeypatch.setattr(sensitive_guard, "scan_blocks", detector_failure)
    reserved = reserve_dispatch(runtime)
    assert unrelated["id"] in reserved
    assert warning_job["id"] not in reserved
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        blocked = u.get("jobs", warning_job["id"])
        assert blocked["status"] == "blocked"
        assert blocked["error_code"] == "SENSITIVE_WARNING_ACK_REQUIRED"
        assert blocked["next_dispatch_at"] is not None
        assert u.get("delivery_messages", message["id"])["status"] == "blocked"
    assert sent == []
    assert WARN_VALUE not in caplog.text
    assert "warning_job_resume_deferred" in caplog.text
    assert "SENSITIVE_CHECK_UNAVAILABLE" in caplog.text

    monkeypatch.setattr(sensitive_guard, "scan_blocks", original_scan_blocks)
    detail = post(
        "reviewer",
        f"/api/v1/review-requests/{review['id']}",
        {},
        f"warning-detail-recovery-{uuid4()}",
        method="GET",
    ).json()["data"]
    warning = detail["sensitive_warning_acknowledgement"]
    acknowledged = _ack(
        post,
        review["id"],
        seeded["revision_id"],
        warning["warning_set_digest"],
        f"warning-ack-recovery-{uuid4()}",
    )
    assert acknowledged.status_code == 201, acknowledged.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "jobs",
            {"id": warning_job["id"]},
            next_dispatch_at=u.timestamp - timedelta(seconds=1),
        )

    resumed = reserve_dispatch(runtime)
    assert resumed.count(warning_job["id"]) == 1
    assert warning_job["id"] not in reserve_dispatch(runtime)
    assert execute(runtime, warning_job["id"])
    assert len(sent) == 1
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", warning_job["id"])["status"] == "succeeded"
        assert u.rows(
            "jobs", kind="send_message", target_id=message["id"], live=False
        ) == [u.get("jobs", warning_job["id"])]


def test_검토자_재배정은_기존_확인의_발송_효력을_무효화한다(
    review_http_case, monkeypatch
):
    runtime, seeded, outputs, _, post = review_http_case
    review = _request_review(post, seeded, outputs)
    _plant_warning(runtime, seeded["revision_id"])
    approved = post(
        "reviewer",
        f"/api/v1/review-requests/{review['id']}/approve",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_config_digest": review["config_digest"],
        },
        f"warning-approve-{uuid4()}",
    )
    assert approved.status_code == 201, approved.json()
    approval_id = approved.json()["data"]["id"]
    detail = post(
        "reviewer",
        f"/api/v1/review-requests/{review['id']}",
        {},
        f"warning-detail-{uuid4()}",
        method="GET",
    ).json()["data"]
    acknowledgement = detail["sensitive_warning_acknowledgement"]
    ack_response = _ack(
        post,
        review["id"],
        seeded["revision_id"],
        acknowledgement["warning_set_digest"],
        f"warning-ack-{uuid4()}",
    )
    assert ack_response.status_code == 201, ack_response.json()

    replacement_reviewer = str(uuid4())
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "users",
            id=replacement_reviewer,
            google_sub=f"warning-reviewer-{replacement_reviewer}",
            email=f"{replacement_reviewer}@example.test",
            display_name="새 검토자",
            status="active",
            state_version=0,
        )
        u.change(
            "review_assignments",
            {"workflow_id": seeded["workflow_id"]},
            reviewer_id=replacement_reviewer,
        )
        [message] = u.rows("delivery_messages", approval_id=approval_id)
        [job] = u.rows("jobs", kind="send_message", target_id=message["id"])

    calls = []
    original_send = runtime.adapters.send

    def send(*args):
        calls.append(args)
        return original_send(*args)

    monkeypatch.setattr(runtime.adapters, "send", send)
    assert not execute(runtime, job["id"])
    assert calls == []
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        blocked = u.get("jobs", job["id"])
        assert blocked["status"] == "blocked"
        assert blocked["error_code"] == "SENSITIVE_WARNING_ACK_REQUIRED"
        assert u.get("delivery_messages", message["id"])["status"] == "blocked"


def test_유효한_확인이_있어도_재검사_실패는_메일을_차단한다(
    review_http_case, monkeypatch
):
    from app.modules.report import sensitive_guard

    runtime, seeded, outputs, _, post = review_http_case
    review = _request_review(post, seeded, outputs)
    _plant_warning(runtime, seeded["revision_id"])
    approved = post(
        "reviewer",
        f"/api/v1/review-requests/{review['id']}/approve",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_config_digest": review["config_digest"],
        },
        f"warning-approve-{uuid4()}",
    )
    assert approved.status_code == 201, approved.json()
    approval_id = approved.json()["data"]["id"]
    detail = post(
        "reviewer",
        f"/api/v1/review-requests/{review['id']}",
        {},
        f"warning-detail-{uuid4()}",
        method="GET",
    ).json()["data"]
    acknowledgement = detail["sensitive_warning_acknowledgement"]
    ack_response = _ack(
        post,
        review["id"],
        seeded["revision_id"],
        acknowledgement["warning_set_digest"],
        f"warning-ack-{uuid4()}",
    )
    assert ack_response.status_code == 201, ack_response.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [message] = u.rows("delivery_messages", approval_id=approval_id)
        [job] = u.rows("jobs", kind="send_message", target_id=message["id"])

    calls = []
    original_send = runtime.adapters.send
    monkeypatch.setattr(
        runtime.adapters,
        "send",
        lambda *args: calls.append(args) or original_send(*args),
    )

    def detector_failed(_blocks):
        raise RuntimeError("synthetic detector failure")

    monkeypatch.setattr(sensitive_guard, "scan_blocks", detector_failed)
    assert not execute(runtime, job["id"])
    assert calls == []
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("jobs", job["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "SENSITIVE_CHECK_UNAVAILABLE"
        assert u.get("delivery_messages", message["id"])["status"] == "failed"


def test_확인_없는_WARN은_Drive_저장_전에_외부효과를_막는다(
    drive_storage_worker_case, monkeypatch
):
    from types import SimpleNamespace

    from app.modules.report import sensitive_guard
    from tests.test_drive_storage import _StorageMutationAdapter

    case = drive_storage_worker_case
    monkeypatch.setattr(
        sensitive_guard,
        "scan_blocks",
        lambda _blocks: [
            {
                "action": "warn",
                "kind": "phone",
                "count": 1,
                "rule_version": "vul01-r3",
                "block_id": "synthetic-warning",
            }
        ],
    )
    adapters = _StorageMutationAdapter(
        case["config"],
        case["engine"],
        case["task_id"],
        case["source_id"],
        case["alternate_ref"],
        None,
    )
    runtime = SimpleNamespace(
        engine=case["engine"],
        config=case["config"],
        storage=case["storage"],
        adapters=adapters,
        telemetry=case["telemetry"],
    )

    assert not execute(runtime, case["job_id"])
    assert adapters.allocate_calls == 0
    assert adapters.write_calls == 0
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", case["job_id"])
        task = u.get("storage_tasks", case["task_id"])
        assert job["status"] == "blocked"
        assert job["error_code"] == "SENSITIVE_WARNING_ACK_REQUIRED"
        assert task["status"] == "blocked"
        assert task["error_code"] == "SENSITIVE_WARNING_ACK_REQUIRED"


def test_0045_기존_데이터를_유지하며_확인_테이블을_추가한다(
    postgres_database_url, monkeypatch
):
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    engine = create_engine(postgres_database_url)
    try:
        # Build the 0046 predecessor locally: current ERD minus the new table,
        # retaining existing checks and triggers from the metadata create hook.
        metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(sa.text("DROP TABLE report_warning_acknowledgements"))
        with engine.begin() as connection:
            assert not sa.inspect(connection).has_table(
                "report_warning_acknowledgements"
            )
            assert connection.execute(
                sa.text(
                    "SELECT EXISTS (SELECT 1 FROM pg_trigger trigger "
                    "JOIN pg_class relation ON relation.oid = trigger.tgrelid "
                    "WHERE trigger.tgname = "
                    "'trg_classification_audit_events_append_only' "
                    "AND relation.relname = 'classification_audit_events' "
                    "AND NOT trigger.tgisinternal)"
                )
            ).scalar_one()
        seed(engine)
        with engine.begin() as connection:
            before = {
                table: connection.execute(
                    sa.text(f"SELECT count(*) FROM {table}")
                ).scalar_one()
                for table in ("users", "organizations", "report_templates")
            }

        command.stamp(AlembicConfig("alembic.ini"), "0045_support_ticket_parity")
        command.upgrade(AlembicConfig("alembic.ini"), "head")

        with engine.begin() as connection:
            after = {
                table: connection.execute(
                    sa.text(f"SELECT count(*) FROM {table}")
                ).scalar_one()
                for table in before
            }
            assert after == before
            assert (
                connection.execute(
                    sa.text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0047_concurrent_workflows"
            )
            assert sa.inspect(connection).has_table("report_warning_acknowledgements")
            columns = {
                column["name"]
                for column in sa.inspect(connection).get_columns(
                    "report_warning_acknowledgements"
                )
            }
            assert {
                "review_request_id",
                "revision_id",
                "reviewer_id",
                "warning_set_digest",
                "warning_summary",
                "rule_version",
                "acknowledged_at",
                "ownership_user_id",
                "ownership_company_id",
            } <= columns
            assert connection.execute(
                sa.text(
                    "SELECT EXISTS (SELECT 1 FROM pg_trigger trigger "
                    "JOIN pg_class relation ON relation.oid = trigger.tgrelid "
                    "WHERE trigger.tgname = 'inherit_ownership' "
                    "AND relation.relname = 'report_warning_acknowledgements' "
                    "AND NOT trigger.tgisinternal)"
                )
            ).scalar_one()
    finally:
        engine.dispose()
