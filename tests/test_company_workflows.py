"""회사 소속과 서비스 운영 권한을 실제 API와 PostgreSQL에서 검증한다."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import Runtime
from app.core.config import Config
from app.core.surface import ApiSurface
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from tests.fixtures.template_assets import seed_template_assets


@pytest.fixture
def company_case(postgres_database_url, tmp_path, validate_pdf_test_fonts):
    regular, bold = validate_pdf_test_fonts
    common = {
        "_env_file": None,
        "app_env": "test",
        "use_test_adapters": True,
        "cookie_secure": False,
        "database_url": postgres_database_url,
        "document_index_backend": "memory",
        "storage_dir": tmp_path,
        "session_secret": "company-membership-test-only",
        "origin": "http://testserver",
        "pdf_font_regular": regular,
        "pdf_font_bold": bold,
    }
    operator = Config(**common, api_surface=ApiSurface.OPERATOR)
    member = Config(**common, api_surface=ApiSurface.MEMBER)
    runtime = Runtime(member)
    metadata.create_all(runtime.engine)
    ids = {}
    sessions = {}
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        for actor in ("operator", "alice", "bob", "charlie"):
            row = u.add(
                "users",
                google_sub=f"fixture-company-{actor}",
                email=f"{actor}@example.test",
                display_name=actor,
                status="active",
                state_version=1,
            )
            ids[actor] = row["id"]
            for config in (member, operator):
                sessions[(actor, config.api_surface)] = issue_session(
                    u, row["id"], surface=config.api_surface
                )
        u.add(
            "service_operator_grants", user_id=ids["operator"], granted_at=u.timestamp
        )

    def request(actor, method, path, *, key=None, surface=None, **kwargs):
        active_surface = surface or (
            operator.api_surface if actor == "operator" else member.api_surface
        )
        config = operator if active_surface == operator.api_surface else member
        token = sessions[(actor, active_surface)]
        headers = {
            "Origin": config.origin,
            "X-CSRF-Token": csrf(config.session_secret, token),
            "X-Haejwo-User": ids[actor],
            "Idempotency-Key": key or str(uuid4()),
        }
        with TestClient(create_app(config)) as client:
            client.cookies.set(config.session_cookie_name, token)
            return client.request(method, "/api/v1" + path, headers=headers, **kwargs)

    try:
        yield request, ids, runtime
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def _create(request, admin, name, *, key=None):
    response = request(
        "operator",
        "POST",
        "/ops/companies",
        key=key,
        json={"initial_admin_id": admin, "name": name, "quota_bytes": 1024},
    )
    assert response.status_code == 201, response.json()
    return response.json()["data"]


def _set_company_member(request, runtime, company_id, user_id, active):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        company = u.get("companies", company_id)
        member = u.one("company_memberships", company_id=company_id, user_id=user_id)
        body = {
            "expected_company_revision": company["revision"],
            "expected_member_revision": member["revision"] if member else None,
            "active": active,
            "is_admin": False,
        }
    response = request(
        "alice",
        "PUT",
        f"/admin/companies/{company_id}/members/{user_id}",
        json=body,
    )
    assert response.status_code == 200, response.json()
    return response.json()["data"]


def _start_company_run(request, ids, runtime):
    from app.modules.settings.service import initialize

    company = _create(request, ids["alice"], f"재개 회사 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    _set_company_member(request, runtime, company["id"], ids["charlie"], True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        initialize(u, ids["charlie"])
        template = u.add(
            "report_templates",
            template_key=f"fixture-company-resume-{uuid4()}",
            schema={"title": "회사 보고", "sections": ["summary"]},
            version=1,
            enabled=True,
        )
    response = request(
        "bob",
        "POST",
        "/workflows",
        json={
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["direct"],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
        },
    )
    assert response.status_code == 201, response.json()
    return company, template, response.json()["data"]


def _reassign_company_run(request, runtime, company, work, successor_id):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current_company = u.get("companies", company["id"])
        run = u.get("workflow_runs", work["run"]["id"])
        body = {
            "expected_company_revision": current_company["revision"],
            "expected_state_version": run["state_version"],
            "assignee_user_id": successor_id,
        }
    response = request(
        "alice",
        "POST",
        f"/admin/companies/{company['id']}/workflows/{work['workflow']['id']}/reassign",
        json=body,
    )
    assert response.status_code == 200, response.json()
    return response.json()["data"]


def _set_company_team_member(request, runtime, company_id, org_id, user_id, active):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        company = u.get("companies", company_id)
        team = u.get("organizations", org_id)
        membership = u.one("org_memberships", org_id=org_id, user_id=user_id)
        body = {
            "expected_company_revision": company["revision"],
            "expected_org_revision": team["revision"],
            "expected_active": bool(membership and membership["active"]),
            "expected_is_admin": bool(membership and membership["is_admin"]),
            "active": active,
            "is_admin": False,
        }
    response = request(
        "alice",
        "PUT",
        f"/admin/companies/{company_id}/teams/{org_id}/members/{user_id}",
        json=body,
    )
    assert response.status_code == 200, response.json()
    return response.json()["data"]


def _start_private_run(request, runtime, actor_id):
    from app.modules.settings.service import initialize

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, actor_id)
        template = u.add(
            "report_templates",
            template_key="fixture-personal-native",
            schema={"title": "월간 기록", "sections": ["summary"]},
            version=1,
            enabled=True,
        )
    response = request(
        "alice",
        "POST",
        "/workflows",
        json={
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["direct"],
            "work_context": {"kind": "personal"},
            "completion_policy": "private_finalize",
        },
    )
    assert response.status_code == 201, response.json()
    run = response.json()["data"]["run"]
    assert run["completion_policy"] == "private_finalize"
    assert run["slot_held"] is True
    return run


def test_회사_업무가_행위자와_소유자를_분리하고_타사_접근과_개인_완료를_차단한다(
    company_case,
):
    from app.modules.settings.service import initialize

    request, ids, runtime = company_case
    denied_operator_read = request(
        "alice",
        "GET",
        "/ops/companies",
        surface=ApiSurface.OPERATOR,
    )
    assert denied_operator_read.status_code == 403, denied_operator_read.text
    assert denied_operator_read.json()["error"]["code"] == "ACCESS_DENIED"

    created_company_a = request(
        "operator",
        "POST",
        "/ops/companies",
        json={
            "initial_admin_id": ids["alice"],
            "name": "감사본문비노출",
            "quota_bytes": 987654321,
        },
    )
    assert created_company_a.status_code == 201, created_company_a.text
    company_a = created_company_a.json()["data"]
    company_b = _create(request, ids["bob"], "회사나")
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        successful_audit = u.one(
            "service_operator_audit_events",
            request_id=created_company_a.headers["X-Request-ID"],
        )
        denied_audit = u.one(
            "service_operator_audit_events",
            request_id=denied_operator_read.headers["X-Request-ID"],
        )
        assert successful_audit is not None
        assert successful_audit["actor_id"] == ids["operator"]
        assert successful_audit["actor_kind"] == "operator"
        assert successful_audit["action"] == "company_create"
        assert successful_audit["target_kind"] == "company"
        assert successful_audit["target_id"] == company_a["id"]
        assert successful_audit["outcome"] == "succeeded"
        assert denied_audit is not None
        assert denied_audit["actor_id"] == ids["alice"]
        assert denied_audit["actor_kind"] == "user"
        assert denied_audit["action"] == "companies_read"
        assert denied_audit["target_kind"] is None
        assert denied_audit["target_id"] is None
        assert denied_audit["outcome"] == "denied"
        assert set(successful_audit) == set(
            metadata.tables["service_operator_audit_events"].c.keys()
        )
        audit_rows = u.rows("service_operator_audit_events")
        audit_text = repr(audit_rows)
        for sensitive_value in (
            "alice@example.test",
            "감사본문비노출",
            "987654321",
            "initial_admin_id",
            "quota_bytes",
        ):
            assert sensitive_value not in audit_text

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["alice"])
        template = u.add(
            "report_templates",
            template_key="fixture-company-native",
            schema={"title": "회사 보고", "sections": ["summary"]},
            version=1,
            enabled=True,
        )

    body = {
        "template_id": template["id"],
        "source_ids": [],
        "input_modes": ["direct"],
        "work_context": {
            "kind": "company",
            "company_id": company_a["id"],
            "org_id": None,
        },
    }
    denied = request(
        "alice",
        "POST",
        "/workflows",
        json={
            **body,
            "work_context": {**body["work_context"], "company_id": company_b["id"]},
        },
    )
    assert denied.status_code == 404, denied.json()
    wrong_policy = request(
        "alice",
        "POST",
        "/workflows",
        json={**body, "completion_policy": "private_finalize"},
    )
    assert wrong_policy.status_code == 409, wrong_policy.json()
    key = str(uuid4())
    started = request("alice", "POST", "/workflows", key=key, json=body)
    assert started.status_code == 201, started.json()
    actual = started.json()["data"]
    assert actual["workflow"]["owner_id"] is None
    assert actual["run"]["actor_scope"]["owner"] == {
        "kind": "company",
        "company_id": company_a["id"],
    }
    assert actual["run"]["actor_scope"]["assignee_user_id"] == ids["alice"]
    assert actual["run"]["completion_policy"] == "independent_review"
    replayed = request("alice", "POST", "/workflows", key=key, json=body)
    assert replayed.status_code == 201, replayed.json()
    assert replayed.json()["data"]["run"]["id"] == actual["run"]["id"]
    unauthorized = request("bob", "GET", f"/runs/{actual['run']['id']}")
    assert unauthorized.status_code == 404, unauthorized.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        row = u.get("workflow_runs", actual["run"]["id"])
        assert row["owner_id"] is None
        assert row["owner_company_id"] == company_a["id"]
        assert u.one("active_slots", owner_id=ids["alice"], run_id=row["id"])

    from app.core.exceptions import AppError
    from app.modules.workflow import claim_job, live_job

    run_path = f"/runs/{actual['run']['id']}"
    item = request(
        "alice",
        "POST",
        run_path + "/inputs",
        json={"source_kind": "direct", "client_filename": "회사자료.txt"},
    )
    assert item.status_code == 201, item.text
    input_id = item.json()["data"]["id"]
    reserved = request(
        "alice",
        "POST",
        "/uploads",
        json={
            "purpose": "input",
            "run_id": actual["run"]["id"],
            "input_id": input_id,
            "filename": "회사자료.txt",
            "size_bytes": 5,
            "media_type": "text/plain",
            "owner": {"kind": "company", "company_id": company_a["id"]},
        },
    )
    assert reserved.status_code == 201, reserved.text
    upload_id = reserved.json()["data"]["id"]
    staged = request("alice", "PUT", f"/uploads/{upload_id}/content", content=b"ready")
    assert staged.status_code == 200, staged.text
    queued = request(
        "alice",
        "POST",
        f"/inputs/{input_id}/upload",
        json={"upload_id": upload_id, "initial_classification": "L1"},
    )
    assert queued.status_code == 202, queued.text
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.one("jobs", kind="extract_document", run_id=actual["run"]["id"])
        lease = claim_job(u, job["id"], "verify-end-run")
    assert lease is not None
    assert request("bob", "POST", run_path + "/end", json={}).status_code == 404
    ended = request("alice", "POST", run_path + "/end", json={})
    assert ended.status_code == 200, ended.text
    assert (
        ended.json()["data"]["status"] == "ended"
        and not ended.json()["data"]["slot_held"]
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", job["id"])["status"] == "cancelled"
        assert u.get("upload_reservations", upload_id)["status"] == "released"
        assert (
            u.one("company_storage_usage", company_id=company_a["id"])["reserved_bytes"]
            == 0
        )
        with pytest.raises(AppError):
            live_job(u, lease)


def test_회사_재배정은_차단을_유지하고_동시_명시_재개는_한_번만_슬롯을_얻는다(
    company_case,
):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta

    from app.core.contracts import digest
    from app.core.exceptions import AppError
    from app.modules.workflow import claim_job, live_job, register_job

    request, ids, runtime = company_case
    company, template, work = _start_company_run(request, ids, runtime)
    original_run_id = work["run"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        original = u.get("workflow_runs", original_run_id)
        report_row = u.add(
            "reports",
            workflow_id=work["workflow"]["id"],
            owner_company_id=company["id"],
            owner_kind="company",
            work_context={"kind": "company", "company_id": company["id"]},
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        revision = u.add(
            "report_revisions",
            owner_id=None,
            owner_company_id=company["id"],
            owner_kind="company",
            workflow_id=work["workflow"]["id"],
            report_id=report_row["id"],
            run_id=original_run_id,
            version_no=1,
            template_id=template["id"],
            title="이전 승인본",
            body={"sections": [{"id": "summary", "text": "보존할 내용"}]},
            source_refs=[],
            delivery_config={},
            created_by=ids["bob"],
            completion_policy="independent_review",
        )
        u.change("reports", {"id": report_row["id"]}, latest_revision_id=revision["id"])
        u.add(
            "review_assignments",
            workflow_id=work["workflow"]["id"],
            reviewer_id=ids["alice"],
            assigned_by=ids["bob"],
            assigned_at=u.timestamp,
        )
        review_request = u.add(
            "review_requests",
            revision_id=revision["id"],
            workflow_id=work["workflow"]["id"],
            sender_user_id=ids["bob"],
            reviewer_id=ids["alice"],
            status="approved",
            assigned_at=u.timestamp,
            requested_at=u.timestamp,
            decided_at=u.timestamp,
            config_digest="approved-config",
        )
        snapshot = {"revision_id": revision["id"], "decision": "approved"}
        approval = u.add(
            "approvals",
            review_request_id=review_request["id"],
            revision_id=revision["id"],
            reviewer_id=ids["alice"],
            approved_at=u.timestamp,
            snapshot=snapshot,
            snapshot_sha256=digest(snapshot),
        )
        delivery = u.add(
            "delivery_messages",
            approval_id=approval["id"],
            audience_key="approved-recipient",
            message_key=f"accepted:{approval['id']}",
            sender_user_id=ids["bob"],
            status="accepted",
            provider_message_id="preserved-provider-message",
            accepted_at=u.timestamp,
            mime_digest=digest({"effect": "accepted"}),
        )
        u.change(
            "workflow_runs",
            {"id": original_run_id},
            status="approved",
            state_version=original["state_version"] + 1,
            created_at=u.timestamp - timedelta(seconds=1),
        )
        u.remove("active_slots", owner_id=ids["bob"], run_id=original_run_id)
        current = u.add(
            "workflow_runs",
            workflow_id=work["workflow"]["id"],
            owner_kind="company",
            owner_company_id=company["id"],
            assignee_user_id=ids["bob"],
            assignment_epoch=1,
            kind="revision",
            status="editing",
            template_id=template["id"],
            settings_snapshot=original["settings_snapshot"],
            work_context=original["work_context"],
            completion_policy="independent_review",
            period_start=original["period_start"],
            period_end=original["period_end"],
            state_version=1,
            created_at=u.timestamp,
        )
        u.add(
            "active_slots",
            owner_id=ids["bob"],
            run_id=current["id"],
            acquired_at=u.timestamp,
        )
        history = {
            "revision": u.get("report_revisions", revision["id"]),
            "approval": u.get("approvals", approval["id"]),
            "delivery": u.get("delivery_messages", delivery["id"]),
        }
    work = {**work, "run": current}
    run_id = work["run"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = register_job(
            u,
            "generate_report",
            run_id,
            ids["bob"],
            workflow_id=work["workflow"]["id"],
            run_id=run_id,
            input_ref={"fixture": "stale assignment"},
        )
        stale_lease = claim_job(u, job["id"], "old-company-worker")
    assert stale_lease is not None

    _set_company_member(request, runtime, company["id"], ids["bob"], False)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("workflow_runs", run_id)["status"] == "blocked"
        assert u.get("jobs", job["id"])["status"] == "cancelled"
        with pytest.raises(AppError):
            live_job(u, stale_lease)

    _reassign_company_run(request, runtime, company, work, ids["charlie"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError):
            live_job(u, stale_lease)
    fetched = request("charlie", "GET", f"/runs/{run_id}")
    assert fetched.status_code == 200, fetched.json()
    blocked = fetched.json()["data"]
    assert blocked["status"] == "blocked"
    assert blocked["slot_held"] is False
    assert blocked["assignment_epoch"] >= 3
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.one("active_slots", owner_id=ids["charlie"])

    resume_body = {
        "expected_state_version": blocked["state_version"],
        "expected_assignment_epoch": blocked["assignment_epoch"],
    }
    denied_admin = request("alice", "POST", f"/runs/{run_id}/resume", json=resume_body)
    assert denied_admin.status_code == 404, denied_admin.json()

    keys = [str(uuid4()), str(uuid4())]
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(
            pool.map(
                lambda key: (
                    key,
                    request(
                        "charlie",
                        "POST",
                        f"/runs/{run_id}/resume",
                        key=key,
                        json=resume_body,
                    ),
                ),
                keys,
            )
        )
    succeeded = [
        (key, response) for key, response in attempts if response.status_code == 200
    ]
    rejected = [response for _, response in attempts if response.status_code == 409]
    assert len(succeeded) == 1
    assert len(rejected) == 1
    key, resumed = succeeded[0]
    resumed_run = resumed.json()["data"]
    assert resumed_run["status"] == "editing"
    assert resumed_run["slot_held"] is True
    replayed = request(
        "charlie",
        "POST",
        f"/runs/{run_id}/resume",
        key=key,
        json=resume_body,
    )
    assert replayed.status_code == 200, replayed.json()
    assert replayed.json()["data"]["id"] == run_id
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        slots = u.rows("active_slots", owner_id=ids["charlie"])
        assert len(slots) == 1
        assert slots[0]["run_id"] == run_id
        assert (
            u.get("report_revisions", history["revision"]["id"]) == history["revision"]
        )
        assert u.get("approvals", history["approval"]["id"]) == history["approval"]
        assert (
            u.get("delivery_messages", history["delivery"]["id"]) == history["delivery"]
        )


def test_회사_재개는_선임_슬롯_뒤에_대기하고_권한_회수_후_멱등_재생을_차단한다(
    company_case,
):
    request, ids, runtime = company_case
    company, template, work = _start_company_run(request, ids, runtime)
    run_id = work["run"]["id"]
    personal = request(
        "charlie",
        "POST",
        "/workflows",
        json={
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["direct"],
            "work_context": {"kind": "personal"},
            "completion_policy": "private_finalize",
        },
    )
    assert personal.status_code == 201, personal.json()
    personal_run_id = personal.json()["data"]["run"]["id"]
    _set_company_member(request, runtime, company["id"], ids["bob"], False)
    _reassign_company_run(request, runtime, company, work, ids["charlie"])
    blocked = request("charlie", "GET", f"/runs/{run_id}").json()["data"]
    body = {
        "expected_state_version": blocked["state_version"],
        "expected_assignment_epoch": blocked["assignment_epoch"],
    }
    key = str(uuid4())
    waiting = request("charlie", "POST", f"/runs/{run_id}/resume", key=key, json=body)
    assert waiting.status_code == 200, waiting.json()
    assert waiting.json()["data"]["status"] == "waiting_slot"
    assert waiting.json()["data"]["slot_held"] is False
    replayed_wait = request(
        "charlie", "POST", f"/runs/{run_id}/resume", key=key, json=body
    )
    assert replayed_wait.status_code == 200, replayed_wait.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        queued = u.get("workflow_runs", run_id)
        assert queued["queue_at"] is not None
        assert queued["queue_order"] is not None
        assert queued["resume_status"] == "collecting"
        first_queue_position = (queued["queue_at"], queued["queue_order"])
        assert not u.one("active_slots", owner_id=ids["charlie"], run_id=run_id)

    _set_company_member(request, runtime, company["id"], ids["charlie"], False)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        paused = u.get("workflow_runs", run_id)
        assert paused["status"] == "blocked"
        assert paused["resume_status"] == "collecting"
        assert (paused["queue_at"], paused["queue_order"]) == first_queue_position

    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    _reassign_company_run(request, runtime, company, work, ids["bob"])
    _set_company_member(request, runtime, company["id"], ids["bob"], False)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        paused_again = u.get("workflow_runs", run_id)
        assert paused_again["status"] == "blocked"
        assert paused_again["blocked_stage"] == "assignee_unavailable"
        assert paused_again["resume_status"] == "collecting"
        assert (paused_again["queue_at"], paused_again["queue_order"]) == (
            first_queue_position
        )

    _set_company_member(request, runtime, company["id"], ids["charlie"], True)
    _reassign_company_run(request, runtime, company, work, ids["charlie"])
    blocked_again = request("charlie", "GET", f"/runs/{run_id}").json()["data"]
    resumed_wait = request(
        "charlie",
        "POST",
        f"/runs/{run_id}/resume",
        json={
            "expected_state_version": blocked_again["state_version"],
            "expected_assignment_epoch": blocked_again["assignment_epoch"],
        },
    )
    assert resumed_wait.status_code == 200, resumed_wait.json()
    assert resumed_wait.json()["data"]["status"] == "waiting_slot"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        requeued = u.get("workflow_runs", run_id)
        assert (requeued["queue_at"], requeued["queue_order"]) == first_queue_position

    ended = request("charlie", "POST", f"/runs/{personal_run_id}/end", json={})
    assert ended.status_code == 200, ended.json()
    from app.use_cases.workflow_flow import schedule_tick

    with runtime.engine.begin() as connection:
        schedule_tick(UnitOfWork(connection), runtime)
    active = request("charlie", "GET", f"/runs/{run_id}")
    assert active.status_code == 200, active.json()
    assert active.json()["data"]["status"] == "collecting"
    assert active.json()["data"]["slot_held"] is True

    _set_company_member(request, runtime, company["id"], ids["charlie"], False)
    denied_replay = request(
        "charlie", "POST", f"/runs/{run_id}/resume", key=key, json=body
    )
    assert denied_replay.status_code == 404, denied_replay.json()


@pytest.mark.parametrize("change", ["membership", "retire"])
def test_팀_권한_회수나_종료후_재개_멱등재생을_차단하고_중복작업을_만들지_않는다(
    company_case, change
):
    from app.modules.settings.service import initialize
    from app.modules.workflow import service as workflow_service

    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"팀 권한 재개 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    _set_company_member(request, runtime, company["id"], ids["charlie"], True)
    created_team = request(
        "alice",
        "POST",
        f"/admin/companies/{company['id']}/teams",
        json={
            "expected_company_revision": 3,
            "initial_admin_id": ids["alice"],
            "name": "업무 팀",
        },
    )
    assert created_team.status_code == 201, created_team.json()
    org_id = created_team.json()["data"]["id"]
    _set_company_team_member(request, runtime, company["id"], org_id, ids["bob"], True)
    _set_company_team_member(
        request, runtime, company["id"], org_id, ids["charlie"], True
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        initialize(u, ids["charlie"])
        template = u.add(
            "report_templates",
            template_key=f"fixture-team-resume-{uuid4()}",
            schema={"title": "팀 업무", "sections": ["summary"]},
            version=1,
            enabled=True,
        )
    started = request(
        "bob",
        "POST",
        "/workflows",
        json={
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["direct"],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": org_id,
            },
        },
    )
    assert started.status_code == 201, started.json()
    work = started.json()["data"]
    run_id = work["run"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "workflow_runs",
            {"id": run_id},
            status="generating",
            generation_input_snapshot={"input_ids": []},
        )
        workflow_service.register_job(
            u,
            "generate_report",
            run_id,
            ids["bob"],
            workflow_id=work["workflow"]["id"],
            run_id=run_id,
            input_ref={"input_ids": []},
        )

    _set_company_member(request, runtime, company["id"], ids["bob"], False)
    _reassign_company_run(request, runtime, company, work, ids["charlie"])
    blocked = request("charlie", "GET", f"/runs/{run_id}").json()["data"]
    body = {
        "expected_state_version": blocked["state_version"],
        "expected_assignment_epoch": blocked["assignment_epoch"],
    }
    key = str(uuid4())
    first = request("charlie", "POST", f"/runs/{run_id}/resume", key=key, json=body)
    assert first.status_code == 200, first.json()
    replayed = request("charlie", "POST", f"/runs/{run_id}/resume", key=key, json=body)
    assert replayed.status_code == 200, replayed.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        before_job_ids = sorted(job["id"] for job in u.rows("jobs", run_id=run_id))
        assert len(before_job_ids) == 2
        slots = u.rows("active_slots", owner_id=ids["charlie"])
        assert len(slots) == 1 and slots[0]["run_id"] == run_id

    if change == "membership":
        _set_company_team_member(
            request, runtime, company["id"], org_id, ids["charlie"], False
        )
    else:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            current_company = u.get("companies", company["id"])
            team = u.get("organizations", org_id)
            body = {
                "expected_company_revision": current_company["revision"],
                "expected_org_revision": team["revision"],
            }
        retired = request(
            "alice",
            "POST",
            f"/admin/companies/{company['id']}/teams/{org_id}/retire",
            json=body,
        )
        assert retired.status_code == 200, retired.json()

    denied = request(
        "charlie",
        "POST",
        f"/runs/{run_id}/resume",
        key=key,
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert denied.status_code == 404, denied.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            sorted(job["id"] for job in u.rows("jobs", run_id=run_id)) == before_job_ids
        )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("workflow_runs", run_id)["status"] == "blocked"
        assert not u.one("active_slots", owner_id=ids["charlie"])


@pytest.mark.parametrize(
    ("slot_occupied", "cancel_before_resume", "reviewer_is_successor"),
    [
        (False, True, False),
        (True, True, False),
        (True, False, False),
        (False, False, True),
    ],
)
def test_검토요청_취소시_기존_revision으로_복구해_재요청_후_승인한다(
    company_case, slot_occupied, cancel_before_resume, reviewer_is_successor
):
    from app.modules.classification import initialize_policy
    from app.modules.report.service import prepare_job
    from app.use_cases.workflow_flow import schedule_tick

    request, ids, runtime = company_case
    company, template, work = _start_company_run(request, ids, runtime)
    run_id = work["run"]["id"]
    reviewer_id = ids["charlie"] if reviewer_is_successor else ids["alice"]
    personal = None
    if slot_occupied:
        personal = request(
            "charlie",
            "POST",
            "/workflows",
            json={
                "template_id": template["id"],
                "source_ids": [],
                "input_modes": ["direct"],
                "work_context": {"kind": "personal"},
                "completion_policy": "private_finalize",
            },
        )
        assert personal.status_code == 201, personal.json()
    body = {
        "sections": [
            {
                "id": "summary",
                "order": 1,
                "title": "요약",
                "text": "인계 전 확정한 내용",
                "source_refs": [],
                "tables": [],
            }
        ],
        "followups": [],
    }
    config = {
        "recipients": [],
        "attachment_ref_ids": [],
        "output_format": "pdf",
        "output_source_ids": [],
    }
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("companies", {"id": company["id"]}, quota_bytes=50_000_000)
        seed_template_assets(u, runtime.storage, template["id"])
        report_row = u.add(
            "reports",
            workflow_id=work["workflow"]["id"],
            owner_id=None,
            owner_company_id=company["id"],
            owner_kind="company",
            work_context={"kind": "company", "company_id": company["id"]},
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        initialize_policy(u, "report", report_row["id"], "L1", ids["bob"])
        revision = u.add(
            "report_revisions",
            owner_id=None,
            owner_company_id=company["id"],
            owner_kind="company",
            workflow_id=work["workflow"]["id"],
            report_id=report_row["id"],
            run_id=run_id,
            version_no=1,
            template_id=template["id"],
            title="인계 검토 보고서",
            body=body,
            source_refs=[],
            delivery_config=config,
            created_by=ids["bob"],
            completion_policy="independent_review",
            contributor_ids=[],
        )
        u.change("reports", {"id": report_row["id"]}, latest_revision_id=revision["id"])
        u.add(
            "review_assignments",
            workflow_id=work["workflow"]["id"],
            reviewer_id=reviewer_id,
            assigned_by=ids["bob"],
            assigned_at=u.timestamp,
        )
        prepare_job(
            u,
            {
                "target_id": revision["id"],
                "owner_company_id": company["id"],
                "actor_user_id": ids["bob"],
            },
            runtime,
        )
        outputs = u.rows("report_outputs", revision_id=revision["id"])

    requested = request(
        "bob",
        "POST",
        f"/reports/{report_row['id']}/review-requests",
        json={
            "expected_revision_id": revision["id"],
            "output_ids": [output["id"] for output in outputs],
        },
    )
    assert requested.status_code == 201, requested.json()
    review_request = requested.json()["data"]
    assert review_request["status"] == "pending"
    _set_company_member(request, runtime, company["id"], ids["bob"], False)
    _reassign_company_run(request, runtime, company, work, ids["charlie"])
    blocked = request("charlie", "GET", f"/runs/{run_id}").json()["data"]
    assert blocked["status"] == "blocked"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        paused = u.get("workflow_runs", run_id)
        assert paused["resume_status"] == "review_pending"
        assert paused["resume_slot_held"] is True

    def cancel_review_request():
        reassigned_reviewer = request(
            "charlie",
            "PUT",
            f"/reports/{report_row['id']}/reviewer",
            json={
                "reviewer_id": ids["alice"],
                "expected_revision_id": revision["id"],
            },
        )
        assert reassigned_reviewer.status_code == 200, reassigned_reviewer.json()
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            cancelled = u.get("review_requests", review_request["id"])["status"]
            assert cancelled == "cancelled"
            assert (
                u.get("reports", report_row["id"])["latest_revision_id"]
                == revision["id"]
            )

    if cancel_before_resume and not reviewer_is_successor:
        cancel_review_request()

    resume_body = {
        "expected_state_version": blocked["state_version"],
        "expected_assignment_epoch": blocked["assignment_epoch"],
    }
    resumed = request("charlie", "POST", f"/runs/{run_id}/resume", json=resume_body)
    assert resumed.status_code == 200, resumed.json()
    expected_status = "waiting_slot" if slot_occupied else "editing"
    assert resumed.json()["data"]["status"] == expected_status
    assert resumed.json()["data"]["slot_held"] is (not slot_occupied)
    if not cancel_before_resume and not reviewer_is_successor:
        cancel_review_request()
    if reviewer_is_successor:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert (
                u.get("review_requests", review_request["id"])["status"] == "cancelled"
            )
            reminder = u.one("requests", kind="review", subject_id=review_request["id"])
            assert reminder and reminder["status"] == "closed"
            assert not u.one("review_assignments", workflow_id=work["workflow"]["id"])
            assert (
                u.get("reports", report_row["id"])["latest_revision_id"]
                == revision["id"]
            )
    if slot_occupied:
        assert personal is not None
        assert resumed.json()["data"]["slot_held"] is False
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            queued_run = u.get("workflow_runs", run_id)
            expected_resume_status = (
                "editing" if cancel_before_resume else "review_pending"
            )
            assert queued_run["resume_status"] == expected_resume_status

        ended = request(
            "charlie",
            "POST",
            f"/runs/{personal.json()['data']['run']['id']}/end",
            json={},
        )
        assert ended.status_code == 200, ended.json()
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            schedule_tick(u, runtime)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.get("workflow_runs", run_id)
        assert current["status"] == "editing"
        assert current["resume_status"] is None
        assert u.one("active_slots", owner_id=ids["charlie"], run_id=run_id)
        assert (
            u.get("reports", report_row["id"])["latest_revision_id"] == revision["id"]
        )

    if reviewer_is_successor:
        assigned = request(
            "charlie",
            "PUT",
            f"/reports/{report_row['id']}/reviewer",
            json={
                "reviewer_id": ids["alice"],
                "expected_revision_id": revision["id"],
            },
        )
        assert assigned.status_code == 200, assigned.json()

    requested_again = request(
        "charlie",
        "POST",
        f"/reports/{report_row['id']}/review-requests",
        json={
            "expected_revision_id": revision["id"],
            "output_ids": [output["id"] for output in outputs],
        },
    )
    assert requested_again.status_code == 201, requested_again.json()
    replacement_review = requested_again.json()["data"]
    assert replacement_review["status"] == "pending"
    assert replacement_review["id"] != review_request["id"]

    approved = request(
        "alice",
        "POST",
        f"/review-requests/{replacement_review['id']}/approve",
        json={
            "expected_revision_id": revision["id"],
            "expected_config_digest": replacement_review["config_digest"],
        },
    )
    assert approved.status_code == 201, approved.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("workflow_runs", run_id)["status"] == "approved"
        assert (
            u.get("reports", report_row["id"])["latest_revision_id"] == revision["id"]
        )
        assert u.get("review_requests", review_request["id"])["status"] == "cancelled"
        assert (
            u.get("review_requests", replacement_review["id"])["status"] == "approved"
        )
        assert u.one("approvals", review_request_id=replacement_review["id"])
        assert not u.one("active_slots", owner_id=ids["charlie"])


def test_보고서_수신자_닉네임은_회사_활성_멤버로_제한한다(company_case):
    from app.modules.auth import recipient_nicknames

    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"수신 회사 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        for actor in ("bob", "charlie"):
            store.change(
                "users", {"id": ids[actor]}, nickname=actor, nickname_key=actor
            )
        assert recipient_nicknames(
            store,
            {"bob@example.test", "charlie@example.test"},
            company_id=company["id"],
            participant_ids=set(),
        ) == [{"email": "bob@example.test", "nickname": "bob"}]
        assert not recipient_nicknames(
            store,
            {"charlie@example.test"},
            company_id=None,
            participant_ids={ids["alice"]},
        )


def test_company_member_window_keeps_cursor_and_authorization(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"구성원 조회 {uuid4()}")
    for name in ("bob", "charlie"):
        _set_company_member(request, runtime, company["id"], ids[name], True)
    path = f"/admin/companies/{company['id']}/members"
    full = request("alice", "GET", f"{path}?limit=1000")
    assert full.status_code == 200, full.text
    members = full.json()["data"]["items"]
    assert [r["user_id"] for r in members] == sorted(
        ids[n] for n in ("alice", "bob", "charlie")
    )
    first = request("alice", "GET", f"{path}?limit=2").json()["data"]
    second = request(
        "alice", "GET", f"{path}?limit=2&cursor={first['next_cursor']}"
    ).json()["data"]
    assert first["items"] + second["items"] == members
    assert second["next_cursor"] is None
    assert request("alice", "GET", f"{path}?cursor={uuid4()}").status_code == 422
    assert request("alice", "GET", f"{path}?limit=1001").status_code == 422
    assert request("bob", "GET", f"{path}?limit=1000").status_code in (403, 404)


def test_company_directory_returns_more_than_two_hundred_members(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"대규모 구성원 조회 {uuid4()}")
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        for index in range(200):
            member = u.add(
                "users",
                google_sub=f"directory-{index}",
                email=f"directory-{index}@example.test",
                display_name=f"구성원 {index}",
                status="active",
                state_version=1,
            )
            u.add(
                "company_memberships",
                company_id=company["id"],
                user_id=member["id"],
                revision=1,
                active=True,
                is_admin=False,
            )
    response = request(
        "alice", "GET", f"/admin/companies/{company['id']}/members?limit=1000"
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert len(data["items"]) == 201
    assert data["next_cursor"] is None
