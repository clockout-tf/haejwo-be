"""Keep old excluded public approvals readable without selecting them again."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
from uuid import uuid4

from reportlab.pdfgen.canvas import Canvas

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.workflow import register_job
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import create_ref, sha
from app.use_cases.workflow_flow import schedule_tick
from tests.test_poc_company import company_case
from tests.test_poc_company_registration import _data
from tests.test_poc_registered_calculation import _register

__all__ = ["company_case"]

EXCLUDED_KEYS = {"D01-01", "D01-03", "D02-01", "D04-06", "D12-01"}


def _historical_approval(store, storage, owner, reviewer, key):
    template = store.add(
        "report_templates",
        template_key=key,
        version=1,
        schema={"title": key},
        enabled=True,
    )
    workflow = store.add("workflows", owner_id=owner, start_key=str(uuid4()))
    run = store.add(
        "workflow_runs",
        workflow_id=workflow["id"],
        owner_id=owner,
        template_id=template["id"],
        kind="manual",
        status="approved",
        settings_snapshot={"template_id": template["id"], "input_modes": ["direct"]},
        period_start=store.timestamp - timedelta(days=1),
        period_end=store.timestamp,
        state_version=1,
    )
    report = store.add(
        "reports",
        workflow_id=workflow["id"],
        owner_id=owner,
        known_max_version=1,
        state_version=1,
    )
    body = {"sections": [], "followups": []}
    config = {
        "recipients": [],
        "attachment_ref_ids": [],
        "output_source_ids": [],
        "output_format": "pdf",
    }
    revision = store.add(
        "report_revisions",
        owner_id=owner,
        workflow_id=workflow["id"],
        run_id=run["id"],
        report_id=report["id"],
        template_id=template["id"],
        version_no=1,
        title=key,
        body=body,
        source_refs=[],
        delivery_config=config,
    )
    store.change("reports", {"id": report["id"]}, latest_revision_id=revision["id"])
    review = store.add(
        "review_requests",
        workflow_id=workflow["id"],
        revision_id=revision["id"],
        reviewer_id=reviewer,
        status="approved",
        assigned_at=store.timestamp,
        requested_at=store.timestamp,
        config_digest=digest(config),
    )
    approval = store.add(
        "approvals",
        review_request_id=review["id"],
        revision_id=revision["id"],
        approved_at=store.timestamp,
        snapshot={"body": body},
        snapshot_sha256=digest({"body": body}),
    )
    stream = BytesIO()
    pdf = Canvas(stream)
    pdf.drawString(36, 720, f"Historical approval {key}")
    pdf.save()
    raw = stream.getvalue()
    file = create_ref(
        store,
        storage,
        owner,
        "report_pdf",
        revision["id"],
        "original.pdf",
        "application/pdf",
        raw,
    )
    output = store.add(
        "report_outputs",
        revision_id=revision["id"],
        audience_key="full",
        config_digest=digest(config),
        output_format="pdf",
        author_name="Fixture Author",
        file_ref_id=file["id"],
        purpose="review",
    )
    store.add(
        "approval_files",
        approval_id=approval["id"],
        output_id=output["id"],
        file_ref_id=file["id"],
        audience_key="full",
        role="pdf",
        frozen_sha256=sha(raw),
        frozen_size=len(raw),
    )
    return template["id"], report["id"], revision["id"], file["id"], raw


def _schedule(template_id):
    return {
        "frequency": "daily",
        "local_time": "08:00",
        "timezone": "UTC",
        "period_rule": {},
        "enabled": True,
        "defaults": {
            "template_id": template_id,
            "input_modes": ["direct"],
            "input_source_ids": [],
            "output_source_ids": [],
            "recipients": [],
        },
    }


def test_제외된_공용_다섯_양식의_과거_승인만_기존_권한으로_유지한다(company_case):
    request, users, runtime = company_case
    personal = _register(request, {"kind": "user", "user_id": users["alice"]}, runtime)
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        historical = [
            _historical_approval(
                store, runtime.storage, users["alice"], users["bob"], key
            )
            for key in sorted(EXCLUDED_KEYS)
        ]
        store.change("report_templates", {"id": personal}, template_key="D01-01")

    dashboard = _data(request("alice", "GET", "/dashboard"), 200)
    candidates = {entry["id"] for entry in dashboard["templates"]}
    assert personal in candidates
    assert candidates.isdisjoint(item[0] for item in historical)
    for template, report, revision, file, raw in historical:
        assert request("alice", "GET", f"/templates/{template}").status_code == 404
        assert (
            request(
                "alice",
                "POST",
                "/workflows",
                json={
                    "template_id": template,
                    "input_modes": ["direct"],
                    "source_ids": [],
                },
            ).status_code
            == 404
        )
        assert (
            request("alice", "POST", "/schedules", json=_schedule(template)).status_code
            == 404
        )
        assert (
            _data(request("alice", "GET", f"/reports/{report}"), 200)[
                "latest_revision_id"
            ]
            == revision
        )
        assert request("alice", "GET", f"/files/{file}").content == raw
        assert request("charlie", "GET", f"/files/{file}").status_code == 404

    template = historical[0][0]
    legacy_config = _schedule(template)
    before = datetime(2040, 4, 1, 7, tzinfo=timezone.utc)
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        legacy_schedule = store.add(
            "schedules",
            owner_id=users["alice"],
            enabled=True,
            schedule_version=1,
            frequency="daily",
            local_rule={"local_time": "08:00"},
            timezone="UTC",
            period_rule={},
            settings_ref=legacy_config["defaults"],
            updated_at=before,
        )
        store.timestamp = before + timedelta(hours=2)
        schedule_tick(store, runtime)

    occurrences = _data(
        request("alice", "GET", f"/schedules/{legacy_schedule['id']}/occurrences"), 200
    )["items"]
    assert len(occurrences) == 1 and occurrences[0]["status"] == "queued"
    assert occurrences[0]["template_action_required"] and not occurrences[0].get(
        "workflow_id"
    )
    assert (
        request(
            "alice",
            "PATCH",
            f"/schedules/{legacy_schedule['id']}",
            json={"expected_schedule_version": 1, "config": legacy_config},
        ).status_code
        == 404
    )
    assert request("alice", "GET", f"/templates/{personal}").status_code == 200
    _data(
        request(
            "alice",
            "POST",
            "/workflows",
            json={
                "template_id": personal,
                "input_modes": ["direct"],
                "source_ids": [],
                "work_context": {"kind": "personal"},
                "completion_policy": "private_finalize",
            },
        ),
        201,
    )
    assert (
        request("alice", "GET", f"/files/{historical[0][3]}").content
        == historical[0][4]
    )


def test_제외된_공용_양식의_기존_생성_실패를_재시도하지_않는다(company_case):
    request, users, runtime = company_case
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        template = store.add(
            "report_templates",
            template_key="D04-06",
            version=1,
            schema={"title": "기존 양식"},
            enabled=True,
        )
        workflow = store.add(
            "workflows", owner_id=users["alice"], start_key=str(uuid4())
        )
        run = store.add(
            "workflow_runs",
            workflow_id=workflow["id"],
            owner_id=users["alice"],
            kind="manual",
            template_id=template["id"],
            status="blocked",
            blocked_stage="generation",
            settings_snapshot={},
            period_start=store.timestamp - timedelta(days=1),
            period_end=store.timestamp,
            state_version=1,
        )
        job = register_job(
            store,
            "generate_report",
            run["id"],
            users["alice"],
            workflow_id=workflow["id"],
            run_id=run["id"],
        )
        error = AppError("INTEGRATION_UNAVAILABLE", 503, retryable=True)
        store.change(
            "jobs",
            {"id": job["id"]},
            status="failed",
            error_info=error.info,
            error_code=error.info["code"],
        )
    response = request("alice", "POST", f"/jobs/{job['id']}/retry", json={})
    assert (
        response.status_code == 409
        and response.json()["error"]["code"] == "JOB_NOT_RETRYABLE"
    ), response.text
    with runtime.engine.begin() as connection:
        assert UnitOfWork(connection).get("jobs", job["id"])["status"] == "failed"
