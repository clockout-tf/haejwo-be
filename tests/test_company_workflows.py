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
