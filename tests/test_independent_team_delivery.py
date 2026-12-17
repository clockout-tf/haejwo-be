"""독립 조직 L2 전달은 현재 조직·자원 권한을 함께 확인한다."""

from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.classification import authorize_delivery_boundary, initialize_policy
from app.modules.document import service as document_service
from app.modules.document.extraction import ExtractedDocument
from app.modules.report import service as report_service
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import file_access
from app.use_cases.review_flow import commit_edit
from app.workers.engine import execute
from tests.test_classification_team_context import (
    _add_file_grant,
    _add_team_document,
    _set_team_context,
)
from tests.test_company_workflows import _start_company_run
from tests.test_report_sensitive_delivery import _approve, _request

pytest_plugins = [
    "tests.test_input_readiness",
    "tests.test_report_edit_conflicts",
    "tests.test_company_workflows",
]


def test_독립조직_L2_수신자는_현재조직과_고정원본의_파일권한이_모두_있어야한다(
    input_case,
):
    case = input_case
    team_id = _set_team_context(case)
    document, version = _add_team_document(case, team_id)
    recipient_id = case["ids"]["reviewer"]

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        _add_file_grant(u, recipient_id, version["file_ref_id"])
        policy = authorize_delivery_boundary(
            u,
            case["ids"]["author"],
            "document",
            document["id"],
            [recipient_id],
            recipient_can_read=lambda actor: _can_read_file(
                u, actor, version["file_ref_id"]
            ),
        )

    assert policy.classification == "L2"


def _can_read_file(u, recipient_id: str, file_ref_id: str) -> bool:
    file_access(u, recipient_id, file_ref_id)
    return True


def _prepare_team_report(runtime, seeded, outputs, post, *, output_destination=False):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        team = u.add("organizations", name=f"가상 전달 조직 {uuid4()}")
        context = {"kind": "team", "org_id": team["id"]}
        for user_id in (seeded["owner_id"], seeded["reviewer_id"]):
            u.add(
                "org_memberships",
                org_id=team["id"],
                user_id=user_id,
                is_admin=user_id == seeded["owner_id"],
                active=True,
            )
        u.change("workflows", {"id": seeded["workflow_id"]}, work_context=context)
        u.change("workflow_runs", {"id": seeded["run_id"]}, work_context=context)
        run = u.get("workflow_runs", seeded["run_id"])
        text = "가상 팀 공유 원본"
        input_item = u.add(
            "input_items",
            run_id=seeded["run_id"],
            input_key=f"team-delivery-input-{uuid4()}",
            source_kind="direct",
            client_filename="team-source.txt",
            status="acquiring",
        )
        version = document_service.persist_document(
            u,
            runtime,
            input_item,
            run,
            text.encode(),
            "team-source.txt",
            "text/plain",
            prepared_text=ExtractedDocument(text, [], []),
            initial_classification="L1",
        )
        document = u.get("documents", version["document_id"])
        document_policy = u.one(
            "classification_policies",
            resource_type="document",
            resource_id=document["id"],
        )
        u.change(
            "classification_policies",
            {"id": document_policy["id"]},
            classification="L2",
            confirmation_state="confirmed",
        )
        file_ref_id = version["file_ref_id"]
        source_ref = {
            "kind": "document",
            "version_id": version["id"],
            "locator": "본문",
        }
        revision_row = u.get("report_revisions", seeded["revision_id"])
        body = revision_row["body"]
        body["sections"][0]["source_refs"] = [source_ref]
        u.change(
            "report_revisions",
            {"id": seeded["revision_id"]},
            source_refs=[source_ref],
            body=body,
        )
        u.add(
            "resource_grants",
            resource_kind="file_ref",
            resource_id=file_ref_id,
            user_id=seeded["reviewer_id"],
            role="reader",
            scope={},
            valid_until=u.timestamp.replace(year=u.timestamp.year + 1),
            revoked_at=None,
        )
        edit = u.get("edit_sessions", seeded["edit_id"])
        draft = edit["draft_body"]
        draft["delivery_config"]["recipients"][0]["email"] = u.get(
            "users", seeded["reviewer_id"]
        )["email"]
        draft["delivery_config"]["attachment_ref_ids"] = [file_ref_id]
        draft["delivery_config"]["recipients"][0]["attachment_ref_ids"] = [file_ref_id]
        if output_destination:
            integration = u.add(
                "integrations",
                user_id=seeded["owner_id"],
                provider="google",
                account_ref=f"team-delivery-{uuid4()}",
                granted_scopes=["https://www.googleapis.com/auth/drive.file"],
                encrypted_credentials={"fixture": True},
                status="active",
            )
            source = u.add(
                "sources",
                user_id=seeded["owner_id"],
                kind="drive",
                purpose="output",
                integration_id=integration["id"],
                device_id=None,
                locator=f"team-output-{uuid4()}",
                status="active",
            )
            draft["delivery_config"]["output_source_ids"] = [source["id"]]
        saved = report_service.save_draft(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": edit["draft_version"],
                "draft": draft,
            },
            {"edit_id": seeded["edit_id"]},
            {},
            runtime,
        )
        revision = commit_edit(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": saved["draft_version"],
            },
            {"edit_id": seeded["edit_id"]},
            {},
            runtime,
        )
        output_job = report_service.prepare_outputs(
            u,
            seeded["owner_id"],
            {"expected_revision_id": revision["id"]},
            {"revision_id": revision["id"]},
            {},
            runtime,
        )
    assert execute(runtime, output_job["job_id"])
    current_seed = {**seeded, "revision_id": revision["id"]}
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current_outputs = u.rows("report_outputs", revision_id=revision["id"])
    summary = _request(runtime, current_seed, current_outputs)
    approved = _approve(post, current_seed, summary, f"approve-team-{uuid4()}")
    assert approved.status_code == 201, approved.json()
    approval_id = approved.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        policy = u.one(
            "classification_policies",
            resource_type="report",
            resource_id=seeded["report_id"],
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L2",
            confirmation_state="confirmed",
        )
        [message] = u.rows("delivery_messages", approval_id=approval_id)
        attachment_rows = u.rows("approval_files", approval_id=approval_id)
        assert any(row["file_ref_id"] == file_ref_id for row in attachment_rows)
        [send_job] = u.rows("jobs", kind="send_message", target_id=message["id"])
        storage_tasks = u.rows("storage_tasks", approval_id=approval_id)
        store_jobs = (
            u.rows("jobs", kind="store_backup", target_id=storage_tasks[0]["id"])
            if storage_tasks
            else []
        )
    return (
        current_seed,
        team["id"],
        send_job,
        store_jobs[0] if store_jobs else None,
        file_ref_id,
    )


def test_독립조직_L2_현재검토배정과_조직권한이_있는_수신자에게_전달한다(
    review_http_case, monkeypatch
):
    runtime, seeded, outputs, _, post = review_http_case
    _, team_id, send_job, _, _ = _prepare_team_report(runtime, seeded, outputs, post)
    from app.modules.delivery.service import authorize_approved_snapshot

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one(
            "org_memberships",
            org_id=team_id,
            user_id=seeded["reviewer_id"],
            active=True,
        )
        assert _can_read_report(u, seeded["reviewer_id"], seeded["report_id"])
        authorize_approved_snapshot(u, u.get("jobs", send_job["id"]))
    calls = []
    actual_send = runtime.adapters.send

    def send(*args):
        calls.append(args)
        return actual_send(*args)

    monkeypatch.setattr(runtime.adapters, "send", send)
    result = execute(runtime, send_job["id"])
    if not result:
        with runtime.engine.begin() as connection:
            failure = UnitOfWork(connection).get("jobs", send_job["id"])
        pytest.fail(f"team delivery blocked: {failure.get('error_info')}")
    assert len(calls) == 1
    assert list((runtime.config.storage_dir.parent / "mailbox").glob("*.eml"))


@pytest.mark.parametrize(
    ("deny", "expected_code"),
    [
        ("nonmember", "CLASSIFICATION_DENIED"),
        ("revoked_grant", "RESOURCE_NOT_FOUND"),
        ("revoked_assignment", "RESOURCE_NOT_FOUND"),
        ("inactive_user", "CLASSIFICATION_DENIED"),
    ],
)
def test_독립조직_L2_현재수신권한이_없으면_외부발송하지_않는다(
    review_http_case, monkeypatch, deny: str, expected_code: str
):
    runtime, seeded, outputs, _, post = review_http_case
    _, team_id, send_job, _, file_ref_id = _prepare_team_report(
        runtime, seeded, outputs, post
    )
    recipient_id = seeded["reviewer_id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        if deny == "nonmember":
            u.change(
                "org_memberships",
                {"org_id": team_id, "user_id": recipient_id},
                active=False,
            )
        elif deny == "revoked_assignment":
            u.remove("review_assignments", workflow_id=seeded["workflow_id"])
        elif deny == "revoked_grant":
            grants = u.rows(
                "resource_grants", user_id=recipient_id, resource_id=file_ref_id
            )
            assert grants
            for grant in grants:
                u.change(
                    "resource_grants",
                    {"id": grant["id"]},
                    revoked_at=u.timestamp,
                )
            with pytest.raises(AppError):
                file_access(u, recipient_id, file_ref_id)
        else:
            u.change("users", {"id": recipient_id}, status="inactive")
    calls = []
    monkeypatch.setattr(runtime.adapters, "send", lambda *args: calls.append(args))

    assert not execute(runtime, send_job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", send_job["id"])["error_code"] == expected_code
        assert u.get("delivery_messages", send_job["target_id"])["status"] != "accepted"
    assert calls == []
    assert not list((runtime.config.storage_dir.parent / "mailbox").glob("*.eml"))


@pytest.mark.parametrize("first_effect", ["send", "store"])
def test_독립조직_L2_외부저장목적지가_하나라도_있으면_전달과_저장을_모두_보류한다(
    review_http_case, first_effect, monkeypatch
):
    runtime, seeded, outputs, _, post = review_http_case
    current_seed, team_id, send_job, store_job, _ = _prepare_team_report(
        runtime, seeded, outputs, post, output_destination=True
    )
    assert store_job is not None
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert _can_read_report(u, seeded["reviewer_id"], seeded["report_id"])
        assert u.one(
            "org_memberships",
            org_id=team_id,
            user_id=seeded["reviewer_id"],
            active=True,
        )
    calls = []
    monkeypatch.setattr(
        runtime.adapters, "send", lambda *args: calls.append(("send", args))
    )
    monkeypatch.setattr(
        runtime.adapters,
        "allocate_backup_id",
        lambda *args: calls.append(("allocate", args)) or "remote-id",
    )
    monkeypatch.setattr(
        runtime.adapters,
        "write_backup_file",
        lambda *args: calls.append(("write", args)) or args[-1],
    )

    ordered_jobs = (
        (send_job, store_job) if first_effect == "send" else (store_job, send_job)
    )
    for job in ordered_jobs:
        assert not execute(runtime, job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", send_job["id"])["status"] == "failed"
        assert u.get("jobs", store_job["id"])["status"] == "failed"
        assert u.get("jobs", send_job["id"])["error_code"] == "CLASSIFICATION_DENIED"
        assert u.get("jobs", store_job["id"])["error_code"] == "CLASSIFICATION_DENIED"
        task = u.get("storage_tasks", store_job["target_id"])
        assert u.rows("storage_items", storage_task_id=task["id"]) == []
        assert u.rows("backup_packages", revision_id=current_seed["revision_id"]) == []
    assert calls == []
    assert not list((runtime.config.storage_dir.parent / "mailbox").glob("*.eml"))


@pytest.mark.parametrize(
    ("deny", "expected_code"),
    [
        ("nonmember", "CLASSIFICATION_DENIED"),
        ("revoked_grant", "RESOURCE_NOT_FOUND"),
        ("inactive_user", "CLASSIFICATION_DENIED"),
    ],
)
def test_독립조직_L2_수신권한이_철회되거나_없으면_전달을_거부한다(
    input_case, deny: str, expected_code: str
):
    case = input_case
    team_id = _set_team_context(case)
    document, version = _add_team_document(case, team_id)
    recipient_id = case["ids"]["reviewer"]

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        _add_file_grant(u, recipient_id, version["file_ref_id"])
        if deny == "nonmember":
            u.change(
                "org_memberships",
                {"org_id": team_id, "user_id": recipient_id},
                active=False,
            )
        elif deny == "revoked_grant":
            grant = u.one(
                "resource_grants",
                user_id=recipient_id,
                resource_id=version["file_ref_id"],
            )
            u.change("resource_grants", {"id": grant["id"]}, revoked_at=u.timestamp)
        else:
            u.change("users", {"id": recipient_id}, status="inactive")

        with pytest.raises(AppError) as error:
            authorize_delivery_boundary(
                u,
                case["ids"]["author"],
                "document",
                document["id"],
                [recipient_id],
                recipient_can_read=lambda actor: _can_read_file(
                    u, actor, version["file_ref_id"]
                ),
            )

    assert error.value.info["code"] == expected_code


def test_독립조직_L2_수신목록에_불명확한_수신자가_섞이면_전체를_거부한다(input_case):
    case = input_case
    team_id = _set_team_context(case)
    document, version = _add_team_document(case, team_id)
    recipient_id = case["ids"]["reviewer"]
    outsider_id = str(uuid4())

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        _add_file_grant(u, recipient_id, version["file_ref_id"])
        u.add(
            "users",
            id=outsider_id,
            google_sub=f"independent-delivery-{outsider_id}",
            email=f"{outsider_id}@example.test",
            display_name="외부 수신자",
            status="active",
            state_version=1,
        )
        with pytest.raises(AppError) as error:
            authorize_delivery_boundary(
                u,
                case["ids"]["author"],
                "document",
                document["id"],
                [recipient_id, outsider_id],
                recipient_can_read=lambda actor: _can_read_file(
                    u, actor, version["file_ref_id"]
                ),
            )

    assert error.value.status == 403


@pytest.mark.parametrize("actor", ["alice", "bob"])
def test_회사_L2_수신자는_기존관리자와_담당자_보고서권한으로_허용한다(
    company_case, actor: str
):
    request, users, runtime = company_case
    company, _template, work = _start_company_run(request, users, runtime)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        workflow = u.get("workflows", work["workflow"]["id"])
        u.change("workflow_runs", {"id": work["run"]["id"]}, status="editing")
        report = u.add(
            "reports",
            owner_kind="company",
            owner_company_id=company["id"],
            work_context={
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            workflow_id=workflow["id"],
            known_max_version=1,
            state_version=1,
        )
        initialize_policy(u, "report", report["id"], "L2", users["alice"])
        policy = authorize_delivery_boundary(
            u,
            users["alice"],
            "report",
            report["id"],
            [users[actor]],
            recipient_can_read=lambda recipient_id: _can_read_report(
                u, recipient_id, report["id"]
            ),
        )
        assert policy.classification == "L2"


def _can_read_report(u, recipient_id: str, report_id: str) -> bool:
    from app.modules.report import report_access, report_by_id
    from app.modules.review import can_review_workflow

    report = report_by_id(u, report_id)
    report_access(
        u,
        report_id,
        recipient_id,
        reviewer_assigned=can_review_workflow(u, report["workflow_id"], recipient_id),
    )
    return True
