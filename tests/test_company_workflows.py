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
            sessions[actor] = issue_session(
                u,
                row["id"],
                surface=operator.api_surface
                if actor == "operator"
                else member.api_surface,
            )
        u.add(
            "service_operator_grants", user_id=ids["operator"], granted_at=u.timestamp
        )

    def request(actor, method, path, *, key=None, **kwargs):
        config = operator if actor == "operator" else member
        token = sessions[actor]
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


def test_회사를_생성하고_같은_멱등키에서_동일_회사만_돌려준다(company_case):
    request, ids, runtime = company_case
    key = str(uuid4())
    first = _create(request, ids["alice"], "회사가", key=key)
    same = _create(request, ids["alice"], "회사가", key=key)
    assert first == same
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert len(u.rows("companies")) == 1
        assert u.rows("company_storage_usage")[0]["used_bytes"] == 0


def test_활성_회사_관리자는_다른_회사_소속을_조회할_수_없다(company_case):
    request, ids, _ = company_case
    first = _create(request, ids["alice"], "회사가")
    second = _create(request, ids["bob"], "회사나")
    listed = request("alice", "GET", "/companies/mine")
    assert listed.status_code == 200, listed.json()
    assert [row["company"]["id"] for row in listed.json()["data"]["items"]] == [
        first["id"]
    ]

    owned = request("alice", "GET", f"/admin/companies/{first['id']}/members")
    assert owned.status_code == 200, owned.json()
    assert [row["user_id"] for row in owned.json()["data"]["items"]] == [ids["alice"]]

    denied = request("alice", "GET", f"/admin/companies/{second['id']}/members")
    assert denied.status_code == 404, denied.json()


def test_마지막_관리자_강등과_오래된_멤버십_요청을_거절한다(company_case):
    request, ids, _ = company_case
    company = _create(request, ids["alice"], "회사가")
    members = f"/admin/companies/{company['id']}/members"
    forbidden = request(
        "alice",
        "PUT",
        f"{members}/{ids['alice']}",
        json={
            "expected_company_revision": 1,
            "expected_member_revision": 1,
            "active": True,
            "is_admin": False,
        },
    )
    assert forbidden.status_code == 409, forbidden.json()
    added = request(
        "alice",
        "PUT",
        f"{members}/{ids['charlie']}",
        json={
            "expected_company_revision": 1,
            "expected_member_revision": None,
            "active": True,
            "is_admin": False,
        },
    )
    assert added.status_code == 200, added.json()
    stale = request(
        "alice",
        "PUT",
        f"{members}/{ids['bob']}",
        json={
            "expected_company_revision": 1,
            "expected_member_revision": None,
            "active": True,
            "is_admin": False,
        },
    )
    assert stale.status_code == 409, stale.json()
    assert stale.json()["error"]["code"] == "REVISION_CONFLICT"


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


def test_개인_완료가_최신_편집본만_확정하고_승인_없는_상태로_슬롯을_해제한다(
    company_case,
):
    request, ids, runtime = company_case
    run = _start_private_run(request, runtime, ids["alice"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("workflow_runs", {"id": run["id"]}, status="editing")
        report = u.add(
            "reports",
            owner_id=ids["alice"],
            workflow_id=run["workflow_id"],
            state_version=1,
            known_max_version=1,
        )
        revision = u.add(
            "report_revisions",
            owner_id=ids["alice"],
            workflow_id=run["workflow_id"],
            report_id=report["id"],
            run_id=run["id"],
            version_no=1,
            title="월간 기록",
            body={
                "sections": [
                    {
                        "id": "summary",
                        "title": "기록",
                        "order": 1,
                        "text": "완료 8건",
                        "tables": [],
                        "source_refs": [],
                    }
                ],
                "followups": [],
            },
            template_id=u.get("workflow_runs", run["id"])["template_id"],
            source_refs=[],
            delivery_config={
                "recipients": [],
                "attachment_ref_ids": [],
                "output_source_ids": [],
                "output_format": "pdf",
            },
        )
        u.change("reports", {"id": report["id"]}, latest_revision_id=revision["id"])

    path = f"/reports/{report['id']}/finalize"
    body = {
        "run_id": run["id"],
        "expected_revision_id": revision["id"],
        "expected_state_version": run["state_version"],
    }
    stale = request("alice", "POST", path, json={**body, "expected_state_version": 99})
    assert stale.status_code == 409, stale.json()
    key = str(uuid4())
    result = request("alice", "POST", path, key=key, json=body)
    assert result.status_code == 201, result.json()
    assert result.json()["data"]["revision_id"] == revision["id"]
    replayed = request("alice", "POST", path, key=key, json=body)
    assert replayed.json()["data"] == result.json()["data"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("workflow_runs", run["id"])["status"] == "finalized"
        assert not u.one("active_slots", owner_id=ids["alice"])
        assert len(u.rows("personal_finalizations", run_id=run["id"])) == 1
        assert not u.rows("approvals", revision_id=revision["id"])
        assert not u.rows("jobs", run_id=run["id"])


def test_회사_업무가_행위자와_소유자를_분리하고_타사_접근과_개인_완료를_차단한다(
    company_case,
):
    from app.modules.settings.service import initialize

    request, ids, runtime = company_case
    company_a = _create(request, ids["alice"], "회사가")
    company_b = _create(request, ids["bob"], "회사나")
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
        "alice", "POST", f"/inputs/{input_id}/upload", json={"upload_id": upload_id}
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


def test_빈_슬롯에서도_명시_재개는_먼저_대기한_회사_업무를_앞서지_않는다(
    company_case,
):
    from app.use_cases.workflow_flow import schedule_tick

    request, ids, runtime = company_case
    company, template, first_work = _start_company_run(request, ids, runtime)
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

    _set_company_member(request, runtime, company["id"], ids["bob"], False)
    _reassign_company_run(request, runtime, company, first_work, ids["charlie"])
    first_blocked = request(
        "charlie", "GET", f"/runs/{first_work['run']['id']}"
    ).json()["data"]
    first_queued = request(
        "charlie",
        "POST",
        f"/runs/{first_work['run']['id']}/resume",
        json={
            "expected_state_version": first_blocked["state_version"],
            "expected_assignment_epoch": first_blocked["assignment_epoch"],
        },
    )
    assert first_queued.status_code == 200, first_queued.json()
    assert first_queued.json()["data"]["status"] == "waiting_slot"

    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    second_started = request(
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
    assert second_started.status_code == 201, second_started.json()
    second_work = second_started.json()["data"]
    _set_company_member(request, runtime, company["id"], ids["bob"], False)
    _reassign_company_run(request, runtime, company, second_work, ids["charlie"])

    ended = request(
        "charlie", "POST", f"/runs/{personal.json()['data']['run']['id']}/end", json={}
    )
    assert ended.status_code == 200, ended.json()
    second_blocked = request(
        "charlie", "GET", f"/runs/{second_work['run']['id']}"
    ).json()["data"]
    second_queued = request(
        "charlie",
        "POST",
        f"/runs/{second_work['run']['id']}/resume",
        json={
            "expected_state_version": second_blocked["state_version"],
            "expected_assignment_epoch": second_blocked["assignment_epoch"],
        },
    )
    assert second_queued.status_code == 200, second_queued.json()
    assert second_queued.json()["data"]["status"] == "waiting_slot"
    assert second_queued.json()["data"]["slot_held"] is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        first = u.get("workflow_runs", first_work["run"]["id"])
        second = u.get("workflow_runs", second_work["run"]["id"])
        assert (first["queue_at"], first["queue_order"]) < (
            second["queue_at"],
            second["queue_order"],
        )
        schedule_tick(u, runtime)
        assert u.get("workflow_runs", first["id"])["status"] == "collecting"
        assert u.get("workflow_runs", second["id"])["status"] == "waiting_slot"

    ended_first = request(
        "charlie", "POST", f"/runs/{first_work['run']['id']}/end", json={}
    )
    assert ended_first.status_code == 200, ended_first.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        schedule_tick(u, runtime)
        assert (
            u.get("workflow_runs", second_work["run"]["id"])["status"] == "collecting"
        )


def test_인계_대기중인_회사_업무의_입력변경과_선택종료를_차단한다(company_case):
    request, ids, runtime = company_case
    company, _, work = _start_company_run(request, ids, runtime)
    run_id = work["run"]["id"]
    selected = request(
        "bob",
        "POST",
        f"/runs/{run_id}/inputs",
        json={"source_kind": "direct", "client_filename": "handoff.txt"},
    )
    assert selected.status_code == 201, selected.json()
    input_id = selected.json()["data"]["id"]

    _set_company_member(request, runtime, company["id"], ids["bob"], False)
    _reassign_company_run(request, runtime, company, work, ids["charlie"])

    attempts = (
        request(
            "charlie",
            "POST",
            f"/runs/{run_id}/inputs",
            json={"source_kind": "direct", "client_filename": "new.txt"},
        ),
        request(
            "charlie",
            "POST",
            f"/runs/{run_id}/input-selection/complete",
            json={"input_modes": ["direct"]},
        ),
        request(
            "charlie",
            "POST",
            "/uploads",
            json={
                "purpose": "input",
                "run_id": run_id,
                "input_id": input_id,
                "filename": "blocked.txt",
                "size_bytes": 5,
                "media_type": "text/plain",
                "owner": {"kind": "company", "company_id": company["id"]},
            },
        ),
        request(
            "charlie",
            "POST",
            f"/inputs/{input_id}/actions",
            json={"action": "exclude"},
        ),
    )
    assert [
        (response.status_code, response.json()["error"]["code"])
        for response in attempts
    ] == [
        (409, "INVALID_STATE"),
        (409, "INVALID_STATE"),
        (409, "INVALID_STATE"),
        (409, "INVALID_STATE"),
    ]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("input_items", input_id)["status"] == "selected"
        run = u.get("workflow_runs", run_id)
        assert run["status"] == "blocked"
        assert run["generation_input_snapshot"] is None
        assert not u.rows("jobs", run_id=run_id)
        assert not u.one("active_slots", owner_id=ids["charlie"])


def test_이관이전_재개단계가_없는_업무는_추측해_재개하지_않는다(company_case):
    request, ids, runtime = company_case
    company, _, work = _start_company_run(request, ids, runtime)
    run_id = work["run"]["id"]
    _set_company_member(request, runtime, company["id"], ids["bob"], False)
    _reassign_company_run(request, runtime, company, work, ids["charlie"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("workflow_runs", {"id": run_id}, resume_status=None)

    blocked = request("charlie", "GET", f"/runs/{run_id}").json()["data"]
    response = request(
        "charlie",
        "POST",
        f"/runs/{run_id}/resume",
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert response.status_code == 409, response.json()
    assert response.json()["error"]["code"] == "INVALID_STATE"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.get("workflow_runs", run_id)
        assert current["status"] == "blocked"
        assert current["blocked_stage"] == "assignee_unavailable"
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


def test_v2_편집_API가_실제_Revision의_사실을_고정한_채_작성값을_저장한다(
    company_case, tmp_path
):
    import json
    from pathlib import Path

    request, ids, runtime = company_case
    fixtures = Path(__file__).with_name("fixtures") / "reports"
    definition = json.loads((fixtures / "personal_fixture.json").read_bytes())
    original = json.loads((fixtures / "personal_fixture_body.json").read_bytes())
    run = _start_private_run(request, runtime, ids["alice"])
    delivery = {
        "recipients": [],
        "attachment_ref_ids": [],
        "output_source_ids": [],
        "output_format": "pdf",
    }
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        row = u.get("workflow_runs", run["id"])
        u.change("report_templates", {"id": row["template_id"]}, schema=definition)
        u.change("workflow_runs", {"id": run["id"]}, status="editing")
        parent = u.add(
            "reports",
            owner_id=ids["alice"],
            workflow_id=run["workflow_id"],
            known_max_version=1,
            state_version=1,
        )
        revision = u.add(
            "report_revisions",
            owner_id=ids["alice"],
            workflow_id=run["workflow_id"],
            report_id=parent["id"],
            run_id=run["id"],
            version_no=1,
            title="월간 기록",
            body=original,
            template_id=row["template_id"],
            source_refs=[],
            delivery_config=delivery,
        )
        u.change("reports", {"id": parent["id"]}, latest_revision_id=revision["id"])
    revision_path = f"/report-revisions/{revision['id']}"
    view = request("alice", "GET", revision_path)
    assert view.status_code == 200, view.json()
    assert view.json()["data"]["document"]["blocks"][0]["edit_target"] is None
    session = request(
        "alice",
        "POST",
        f"/reports/{parent['id']}/edits",
        json={
            "expected_revision_id": revision["id"],
            "observed_review_id": None,
            "observed_approval_id": None,
        },
    )
    assert session.status_code == 201, session.json()
    edit = session.json()["data"]
    saved_body = edit["draft"]["body"]
    assert "data" not in saved_body
    saved_body["authored"]["analysis"] = "실제 계획은 9건입니다."
    saved = request(
        "alice",
        "PUT",
        f"/edits/{edit['id']}/draft",
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": edit["draft_version"],
            "draft": {
                "title": "월간 기록",
                "body": saved_body,
                "delivery_config": delivery,
            },
        },
    )
    assert saved.status_code == 200, saved.json()
    draft_version = saved.json()["data"]["draft_version"]
    committed = request(
        "alice",
        "POST",
        f"/edits/{edit['id']}/commit",
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": draft_version,
        },
    )
    assert committed.status_code in {200, 201}, committed.json()
    body = committed.json()["data"]["body"]
    assert body["data"]["authored"]["analysis"] == "실제 계획은 9건입니다."
    assert body["data"]["facts"] == original["data"]["facts"]
    assert body["data"]["provenance"] == original["data"]["provenance"]

    edited_id = committed.json()["data"]["id"]
    report_path = f"/reports/{parent['id']}"
    compared = request(
        "alice",
        "GET",
        report_path + "/diff",
        params={
            "left_id": revision["id"],
            "right_id": edited_id,
        },
    )
    assert compared.status_code == 200, compared.text
    assert compared.json()["data"]["changes"] == [
        {
            "kind": "modified",
            "item_id": "authored:analysis",
            "before": original["data"]["authored"]["analysis"],
            "after": "실제 계획은 9건입니다.",
        }
    ]
    denied = request(
        "bob",
        "GET",
        report_path + "/diff",
        params={
            "left_id": revision["id"],
            "right_id": edited_id,
        },
    )
    assert denied.status_code == 404
    restored = request(
        "alice",
        "POST",
        report_path + "/restore",
        json={
            "expected_latest_id": edited_id,
            "source_version_id": revision["id"],
        },
    )
    assert restored.status_code == 201, restored.text
    restored_revision = restored.json()["data"]
    assert restored_revision["id"] not in {edited_id, revision["id"]}
    assert restored_revision["body"] == original
    restored_edit = request(
        "alice",
        "POST",
        report_path + "/restore",
        json={
            "expected_latest_id": restored_revision["id"],
            "source_version_id": edited_id,
        },
    )
    assert restored_edit.status_code == 201, restored_edit.text
    assert restored_edit.json()["data"]["body"] == body

    from hashlib import sha256
    from io import BytesIO

    from pypdf import PdfReader

    from app.core.contracts import digest
    from app.modules.lifecycle.signing import ManifestSigner
    from app.workers.engine import execute

    new_id = restored_edit.json()["data"]["id"]
    current_run = request("alice", "GET", f"/runs/{run['id']}").json()["data"]
    finalized = request(
        "alice",
        "POST",
        f"/reports/{parent['id']}/finalize",
        json={
            "run_id": run["id"],
            "expected_revision_id": new_id,
            "expected_state_version": current_run["state_version"],
        },
    )
    assert finalized.status_code == 201, finalized.json()
    backup_path = f"/report-revisions/{new_id}/backups"
    queued = request("alice", "POST", backup_path, json={})
    assert queued.status_code == 202, queued.text
    test_config = runtime.config
    # Keep the test signer, while exercising the production backup policy branch.
    runtime.config = test_config.model_copy(update={"app_env": "production"})
    try:
        assert execute(runtime, queued.json()["data"]["job_id"]) is True
    finally:
        runtime.config = test_config
    backups = request("alice", "GET", backup_path)
    assert backups.status_code == 200, backups.text
    [package] = backups.json()["data"]["items"]
    assert package["pdf"] is None
    files = {}
    for name in ("manifest", "json_file"):
        file_url = f"/files/{package[name]['id']}"
        response = request("alice", "GET", file_url)
        assert response.status_code == 200, response.text
        assert request("bob", "GET", file_url).status_code == 404
        files[name] = response.content
    envelope = json.loads(files["manifest"])
    manifest, signature = envelope["manifest"], envelope["signature"]
    assert ManifestSigner(runtime.config).verify(manifest, signature)
    assert manifest["owner_id"] == ids["alice"]
    assert manifest["revision_id"] == new_id
    assert manifest["body_format"] == "template_data_v2"
    assert manifest["template_id"] == revision["template_id"]
    assert manifest["template_definition_digest"] == digest(definition)
    assert manifest["pdf_sha256"] is None
    assert manifest["json_sha256"] == sha256(files["json_file"]).hexdigest()
    assert json.loads(files["json_file"])["body"] == body

    path = f"/report-revisions/{new_id}/outputs"
    accepted = request(
        "alice",
        "POST",
        path,
        json={"expected_revision_id": new_id, "purpose": "personal_export"},
    )
    assert accepted.status_code == 202, accepted.json()
    job_id = accepted.json()["data"]["job_id"]
    assert execute(runtime, job_id) is True
    outputs = request("alice", "GET", path)
    assert outputs.status_code == 200, outputs.json()
    row = outputs.json()["data"]["items"][0]
    assert row["purpose"] == "personal_export"
    file_id = row["file"]["id"]
    download = request("alice", "GET", f"/files/{file_id}")
    assert download.status_code == 200
    pdf = PdfReader(BytesIO(download.content))
    assert len(pdf.pages) >= 1
    assert any("실제 계획은 9건입니다." in page.extract_text() for page in pdf.pages)
    denied = request("bob", "GET", f"/files/{file_id}")
    assert denied.status_code == 404
    pdf_digest = sha256(download.content).hexdigest()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        ref = u.get("file_refs", file_id)
        assert u.get("file_blobs", ref["blob_id"])["sha256"] == pdf_digest
        assert not u.rows("approvals", revision_id=new_id)
        assert not u.rows("review_requests", revision_id=new_id)
    (tmp_path / "actual-v2-personal.pdf").write_bytes(download.content)
    (tmp_path / "actual-v2-personal.sha256").write_text(pdf_digest + "\n")

    uploads = {}
    for file_key, content in files.items():
        reserved = request(
            "alice",
            "POST",
            "/uploads",
            json={
                "purpose": "backup",
                "size_bytes": len(content),
                "filename": f"{file_key}.json",
                "media_type": "application/json",
            },
        )
        assert reserved.status_code == 201, reserved.text
        upload_id = reserved.json()["data"]["id"]
        received = request(
            "alice", "PUT", f"/uploads/{upload_id}/content", content=content
        )
        assert received.status_code == 200, received.text
        uploads[file_key] = upload_id
    command = {
        "owner": {"kind": "user", "user_id": ids["alice"]},
        "pdf_upload_id": None,
        "json_upload_id": uploads["json_file"],
        "manifest_upload_id": uploads["manifest"],
        "conflict_choice": "use_imported",
    }
    path = "/backups/import-v2"
    assert request("bob", "POST", path, json=command).status_code == 404
    key = str(uuid4())
    imported = request("alice", "POST", path, json=command, key=key)
    assert imported.status_code == 201, imported.text
    result = imported.json()["data"]
    new_version = result["revision_id"]
    assert result["restored"] is True and new_version != new_id
    previous = request("alice", "GET", f"/report-revisions/{new_id}").json()["data"]
    latest = request("alice", "GET", report_path).json()["data"]["current_revision"]
    assert (
        latest["id"] == new_version
        and latest["version_no"] == previous["version_no"] + 1
    )
    assert latest["body"] == previous["body"] == body
    assert (
        request("alice", "POST", path, json=command, key=key).json()["data"] == result
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.rows("approvals", revision_id=new_version)
        assert not u.rows("review_requests", revision_id=new_version)
        assert not u.rows("report_outputs", revision_id=new_version)


@pytest.mark.parametrize(
    ("extension", "media"),
    [
        ("pdf", "application/pdf"),
        (
            "docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
    ],
)
def test_미등록_원본_한_파일에서_개인_양식의_검증과_버전_등록을_수행한다(
    company_case,
    extension,
    media,
):
    from pathlib import Path

    from app.workers.engine import execute

    request, ids, runtime = company_case
    source = (
        Path(__file__).with_name("fixtures") / "reports" / f"blank-weekly.{extension}"
    )
    content = source.read_bytes()
    owner = {"kind": "user", "user_id": ids["alice"]}
    reserve = request(
        "alice",
        "POST",
        "/uploads",
        json={
            "purpose": "template_registration",
            "size_bytes": len(content),
            "filename": source.name,
            "media_type": media,
            "owner": owner,
        },
    )
    assert reserve.status_code == 201, reserve.json()
    upload_id = reserve.json()["data"]["id"]
    uploaded = request("alice", "PUT", f"/uploads/{upload_id}/content", content=content)
    assert uploaded.status_code == 200, uploaded.json()
    created = request(
        "alice",
        "POST",
        "/template-registrations",
        json={
            "source_upload_id": upload_id,
            "title": "새 주간 양식",
            "owner": owner,
            "previous_template_id": None,
            "example_upload_ids": [],
        },
    )
    assert created.status_code == 201, created.json()
    registration = created.json()["data"]
    path = f"/template-registrations/{registration['id']}"
    assert execute(runtime, registration["job_id"]) is True
    fetched = request("alice", "GET", path)
    assert fetched.status_code == 200, fetched.json()
    candidate = fetched.json()["data"]
    assert candidate["status"] == "needs_confirmation", candidate
    assert candidate["candidate"]["document_spec"]["blocks"]
    assert request("bob", "GET", path).status_code == 404
    answers = {
        question["id"]: question["options"][0] for question in candidate["questions"]
    }
    update = request(
        "alice",
        "PATCH",
        path,
        json={
            "expected_revision": candidate["revision"],
            "candidate": candidate["candidate"],
            "answers": answers,
        },
    )
    assert update.status_code == 200, update.json()
    updated = update.json()["data"]
    validation = request(
        "alice",
        "POST",
        f"{path}/validate",
        json={
            "expected_revision": updated["revision"],
            "candidate_digest": updated["candidate_digest"],
        },
    )
    assert validation.status_code == 202, validation.json()
    assert execute(runtime, validation.json()["data"]["job_id"]) is True
    ready = request("alice", "GET", path).json()["data"]
    assert ready["status"] == "ready", ready
    stale = request(
        "alice",
        "POST",
        f"{path}/activate",
        json={
            "expected_revision": ready["revision"],
            "validated_digest": "a" * 64,
        },
    )
    assert stale.status_code == 409, stale.json()
    activated = request(
        "alice",
        "POST",
        f"{path}/activate",
        json={
            "expected_revision": ready["revision"],
            "validated_digest": ready["validated_digest"],
        },
    )
    assert activated.status_code == 201, activated.json()
    summary = activated.json()["data"]
    detail = request("alice", "GET", f"/templates/{summary['id']}")
    assert detail.status_code == 200, detail.json()
    assert detail.json()["data"]["definition_format"] == "flow_v2"
    assert request("bob", "GET", f"/templates/{summary['id']}").status_code == 404

    started = request(
        "alice",
        "POST",
        "/workflows",
        json={
            "template_id": summary["id"],
            "input_modes": ["direct"],
            "source_ids": [],
            "work_context": {"kind": "personal"},
            "completion_policy": "private_finalize",
        },
    )
    assert started.status_code == 201, started.json()
    work = started.json()["data"]
    run_id = work["run"]["id"]
    chosen = request(
        "alice",
        "POST",
        f"/runs/{run_id}/inputs",
        json={
            "source_kind": "direct",
            "client_filename": "fixture.txt",
        },
    )
    assert chosen.status_code == 201, chosen.json()
    input_id = chosen.json()["data"]["id"]
    raw = "입력 데이터에서 진행 요약을 작성합니다.".encode()
    reserved = request(
        "alice",
        "POST",
        "/uploads",
        json={
            "purpose": "input",
            "run_id": run_id,
            "input_id": input_id,
            "size_bytes": len(raw),
            "filename": "fixture.txt",
            "media_type": "text/plain",
        },
    )
    assert reserved.status_code == 201, reserved.json()
    source_id = reserved.json()["data"]["id"]
    assert (
        request(
            "alice", "PUT", f"/uploads/{source_id}/content", content=raw
        ).status_code
        == 200
    )
    attached = request(
        "alice", "POST", f"/inputs/{input_id}/upload", json={"upload_id": source_id}
    )
    assert attached.status_code == 202, attached.json()
    selection = request(
        "alice",
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )
    assert selection.status_code == 200, selection.json()

    def job(kind):
        with runtime.engine.begin() as connection:
            row = UnitOfWork(connection).one("jobs", run_id=run_id, kind=kind)
            assert row is not None, kind
            return row["id"]

    assert execute(runtime, job("extract_document")) is True
    assert execute(runtime, job("generate_report")) is True
    assert execute(runtime, job("check_report")) is True
    workflow = request("alice", "GET", f"/workflows/{work['workflow']['id']}")
    assert workflow.status_code == 200, workflow.json()
    report_id = workflow.json()["data"]["latest_report_id"]
    report = request("alice", "GET", f"/reports/{report_id}")
    assert report.status_code == 200, report.json()
    revision = report.json()["data"]["current_revision"]
    assert revision["body"]["body_format"] == "template_data_v2"
    assert any(
        "입력 데이터에서 진행 요약을 작성합니다." in v
        for v in revision["body"]["data"]["authored"].values()
        if isinstance(v, str)
    )
