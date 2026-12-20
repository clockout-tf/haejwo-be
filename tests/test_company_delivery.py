"""Exercise company approval and old sender fencing with the local mail adapter."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import uuid4

from app.core.exceptions import AppError
from app.modules.classification import initialize_policy
from app.platform.database.store import UnitOfWork
from app.use_cases.template_candidate import DOCX, sample_body
from app.workers.engine import execute
from tests.test_company_registration import ORIGINAL, _change_member, _data
from tests.test_company_workflows import company_case
from tests.test_flow_recipient_projection import _recipient

__all__ = ["company_case"]


def _company_form(request, runtime, company_id):
    owner = {"kind": "company", "company_id": company_id}
    content = ORIGINAL.read_bytes()
    upload = _data(
        request(
            "alice",
            "POST",
            "/uploads",
            json={
                "purpose": "template_registration",
                "owner": owner,
                "size_bytes": len(content),
                "filename": ORIGINAL.name,
                "media_type": DOCX,
            },
        ),
        201,
    )["id"]
    _data(request("alice", "PUT", f"/uploads/{upload}/content", content=content), 200)
    draft = _data(
        request(
            "alice",
            "POST",
            "/template-registrations",
            json={
                "owner": owner,
                "source_upload_id": upload,
                "title": "회사 전달 검증",
                "previous_template_id": None,
                "example_upload_ids": [],
            },
        ),
        201,
    )
    assert execute(runtime, draft["job_id"])
    path = f"/template-registrations/{draft['id']}"
    draft = _data(request("alice", "GET", path), 200)
    definition = draft["candidate"]
    answers = {
        question["id"]: question["options"][0] for question in draft["questions"]
    }
    draft = _data(
        request(
            "alice",
            "PATCH",
            path,
            json={
                "expected_revision": draft["revision"],
                "candidate": definition,
                "answers": answers,
            },
        ),
        200,
    )
    checking = _data(
        request(
            "alice",
            "POST",
            path + "/validate",
            json={
                "expected_revision": draft["revision"],
                "candidate_digest": draft["candidate_digest"],
            },
        ),
        202,
    )
    assert execute(runtime, checking["job_id"])
    ready = _data(request("alice", "GET", path), 200)
    template = _data(
        request(
            "alice",
            "POST",
            path + "/activate",
            json={
                "expected_revision": ready["revision"],
                "validated_digest": ready["validated_digest"],
            },
        ),
        201,
    )
    return template["id"], definition


def _connect(runtime, actor):
    with runtime.engine.begin() as connection:
        return UnitOfWork(connection).add(
            "integrations",
            user_id=actor,
            provider="google",
            account_ref=str(uuid4()),
            granted_scopes=["gmail_send"],
            encrypted_credentials={"fixture": True},
            status="active",
            expires_at=None,
        )["id"]


def _approve(
    company_case,
    company_id,
    template,
    definition,
    addresses,
    *,
    actor="alice",
    reviewer="bob",
    output_source_ids=(),
):
    request, users, runtime = company_case
    work = _data(
        request(
            actor,
            "POST",
            "/workflows",
            json={
                "template_id": template,
                "input_modes": ["direct"],
                "source_ids": [],
                "work_context": {
                    "kind": "company",
                    "company_id": company_id,
                    "org_id": None,
                },
            },
        ),
        201,
    )
    run, workflow = work["run"]["id"], work["workflow"]["id"]
    group = definition["document_spec"]["groups"][0]["id"]
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        store.change("workflow_runs", {"id": run}, status="editing")
        owner = {
            "owner_kind": "company",
            "owner_company_id": company_id,
            "work_context": {
                "kind": "company",
                "company_id": company_id,
                "org_id": None,
            },
        }
        report = store.add(
            "reports",
            **owner,
            workflow_id=workflow,
            known_max_version=1,
            state_version=1,
        )
        initialize_policy(store, "report", report["id"], "L1", users[actor])
        body = sample_body(definition)
        for field, value in body["data"]["authored"].items():
            if isinstance(value, str):
                body["data"]["authored"][field] = "회사의 전달 시험"
        row = store.add(
            "report_revisions",
            **owner,
            workflow_id=workflow,
            run_id=run,
            report_id=report["id"],
            title="Company delivery",
            body=body,
            source_refs=[],
            template_id=template,
            version_no=1,
            contributor_ids=[users[actor]],
            created_by=users[actor],
            completion_policy="independent_review",
            delivery_config={
                "recipients": [],
                "attachment_ref_ids": [],
                "output_source_ids": [],
                "output_format": "pdf",
            },
        )
        store.change("reports", {"id": report["id"]}, latest_revision_id=row["id"])
    report_path = f"/reports/{report['id']}"
    edit = _data(
        request(
            actor,
            "POST",
            report_path + "/edits",
            json={
                "expected_revision_id": row["id"],
                "observed_review_id": None,
                "observed_approval_id": None,
            },
        ),
        201,
    )
    edit["draft"]["delivery_config"]["recipients"] = [
        _recipient(address, group) for address in addresses
    ]
    edit["draft"]["delivery_config"]["output_source_ids"] = list(output_source_ids)
    edit_path = f"/edits/{edit['id']}"
    saved = _data(
        request(
            actor,
            "PUT",
            edit_path + "/draft",
            json={
                "expected_revision_id": row["id"],
                "expected_draft_version": edit["draft_version"],
                "draft": edit["draft"],
            },
        ),
        200,
    )
    ref = _data(
        request(
            actor,
            "POST",
            edit_path + "/commit",
            json={
                "expected_revision_id": row["id"],
                "expected_draft_version": saved["draft_version"],
            },
        ),
        201,
    )["id"]
    _data(
        request(
            actor,
            "PUT",
            report_path + "/reviewer",
            json={"reviewer_id": users[reviewer], "expected_revision_id": ref},
        ),
        200,
    )
    rendered = _data(
        request(
            actor,
            "POST",
            f"/report-revisions/{ref}/outputs",
            json={"expected_revision_id": ref},
        ),
        202,
    )
    assert execute(runtime, rendered["job_id"])
    outputs = _data(request(actor, "GET", f"/report-revisions/{ref}/outputs"), 200)[
        "items"
    ]
    assert len(outputs) == len(addresses) + 1
    review = _data(
        request(
            actor,
            "POST",
            report_path + "/review-requests",
            json={
                "expected_revision_id": ref,
                "output_ids": [item["id"] for item in outputs],
            },
        ),
        201,
    )
    assert (
        request(
            actor,
            "POST",
            f"/review-requests/{review['id']}/approve",
            json={
                "expected_revision_id": ref,
                "expected_config_digest": review["config_digest"],
            },
        ).status_code
        == 403
    )
    approval = _data(
        request(
            reviewer,
            "POST",
            f"/review-requests/{review['id']}/approve",
            json={
                "expected_revision_id": ref,
                "expected_config_digest": review["config_digest"],
            },
        ),
        201,
    )
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        approval["snapshot_sha256"] = store.get("approvals", approval["id"])[
            "snapshot_sha256"
        ]
        messages = {}
        for message_id in approval["delivery_message_ids"]:
            message = store.get("delivery_messages", message_id)
            recipient = store.one("delivery_recipients", message_id=message_id)
            job = store.one("jobs", kind="send_message", target_id=message_id)
            assert (
                job["owner_company_id"] == company_id
                and job["actor_user_id"] == users[actor]
            )
            messages[recipient["email"]] = message, job
        assert set(messages) == set(addresses)
        assert {
            key: value["file"]["sha256"]
            for key, value in ((o["audience_key"], o) for o in outputs)
        } == {
            row["audience_key"]: row["frozen_sha256"]
            for row in store.rows("approval_files", approval_id=approval["id"])
        }
    return approval, messages


def test_회사_발송자_연결해제와_퇴사는_미실행만_차단하고_기존_승인과_효과를_유지한다(
    company_case,
):
    request, users, runtime = company_case
    company_id = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": users["alice"],
                "name": "회사 발송",
                "quota_bytes": 10_000_000,
            },
        ),
        201,
    )["id"]
    _change_member(request, users, company_id, "bob", revision=1, admin=True)
    template, definition = _company_form(request, runtime, company_id)
    integration = _connect(runtime, users["alice"])
    accepted_address, unknown_address, untouched_address = [
        f"{key}@example.test" for key in ("accepted", "unknown", "untouched")
    ]
    first, messages = _approve(
        company_case,
        company_id,
        template,
        definition,
        [accepted_address, unknown_address, untouched_address],
    )
    accepted, accepted_job = messages[accepted_address]
    unknown, unknown_job = messages[unknown_address]
    untouched, untouched_job = messages[untouched_address]
    assert execute(runtime, accepted_job["id"])
    runtime.adapters.send_failure = AppError(
        "RESULT_UNKNOWN", external_result="unknown"
    )
    assert not execute(runtime, unknown_job["id"])
    runtime.adapters.send_failure = None
    _data(
        request(
            "alice",
            "POST",
            f"/integrations/{integration}/disconnect",
            json={"delete_collected_data": False},
        ),
        202,
    )
    assert not execute(runtime, untouched_job["id"])
    assert _connect(runtime, users["alice"]) != integration
    assert not execute(runtime, accepted_job["id"])
    assert not execute(runtime, unknown_job["id"])
    assert not execute(runtime, untouched_job["id"])
    assert sorted(path.name for path in runtime.adapters.root.glob("*.eml")) == [
        accepted["id"] + ".eml"
    ]

    second, new_messages = _approve(
        company_case, company_id, template, definition, [untouched_address]
    )
    later, later_job = new_messages[untouched_address]
    assert first["id"] != second["id"] and later["id"] != untouched["id"]
    _data(
        request(
            "bob",
            "PUT",
            f"/admin/companies/{company_id}/members/{users['alice']}",
            json={
                "active": False,
                "is_admin": False,
                "expected_company_revision": 2,
                "expected_member_revision": 1,
            },
        ),
        200,
    )
    assert not execute(runtime, later_job["id"])
    _data(
        request(
            "bob",
            "PUT",
            f"/admin/companies/{company_id}/members/{users['charlie']}",
            json={
                "active": True,
                "is_admin": False,
                "expected_company_revision": 3,
                "expected_member_revision": None,
            },
        ),
        200,
    )
    assert request(
        "charlie", "POST", f"/jobs/{later_job['id']}/retry", json={}
    ).status_code in {404, 409}
    new_connection = _connect(runtime, users["charlie"])
    replacement, recipient_messages = _approve(
        company_case,
        company_id,
        template,
        definition,
        [untouched_address],
        actor="charlie",
    )
    new_message, new_job = recipient_messages[untouched_address]
    assert new_message["sender_integration_id"] == new_connection
    assert execute(runtime, new_job["id"])
    assert not execute(runtime, later_job["id"])
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        for message, state in (
            (accepted, "accepted"),
            (unknown, "unknown"),
            (untouched, "blocked"),
            (later, "blocked"),
        ):
            assert store.get("delivery_messages", message["id"])["status"] == state
        for approval in (first, second, replacement):
            retained = store.get("approvals", approval["id"])
            assert retained["snapshot_sha256"] == approval["snapshot_sha256"]


def test_최초대조후_늦게저장된_회사발송접수증거가_같은_epoch에서_재대조를예약한다(
    company_case, monkeypatch
):
    request, users, runtime = company_case
    company_id = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": users["alice"],
                "name": "접수 대조",
                "quota_bytes": 10_000_000,
            },
        ),
        201,
    )["id"]
    _change_member(request, users, company_id, "bob", revision=1, admin=True)
    template, definition = _company_form(request, runtime, company_id)
    _connect(runtime, users["alice"])
    address = "accepted-lock@example.test"
    _, messages = _approve(company_case, company_id, template, definition, [address])
    message, job = messages[address]

    provider_refs = []
    provider_accepted = Event()
    receipt_write_started = Event()
    allow_receipt_write = Event()
    receipt_write_completed = Event()
    send = runtime.adapters.send
    from app.modules.workflow.jobs import recover_expired_jobs
    from app.workers import engine as worker_engine
    from app.workers.engine import update_failure_target
    from app.workers.reconciliation import reconcile_due

    record_receipt = worker_engine.record_external_receipt

    def send_then_wait(*args):
        provider_ref = send(*args)
        provider_refs.append(provider_ref)
        provider_accepted.set()
        return provider_ref

    def record_receipt_after_first_check(*args):
        receipt_write_started.set()
        assert allow_receipt_write.wait(timeout=30)
        record_receipt(*args)
        receipt_write_completed.set()

    monkeypatch.setattr(runtime.adapters, "send", send_then_wait)
    monkeypatch.setattr(
        worker_engine, "record_external_receipt", record_receipt_after_first_check
    )
    with ThreadPoolExecutor(max_workers=1) as workers:
        execution = workers.submit(execute, runtime, job["id"])
        assert provider_accepted.wait(timeout=10)
        assert receipt_write_started.wait(timeout=10)
        assert len(provider_refs) == 1
        monkeypatch.setattr(
            runtime,
            "config",
            runtime.config.model_copy(update={"use_test_adapters": False}),
        )
        receipt_path = runtime.adapters.root / f"{job['target_id']}.eml"
        assert receipt_path.is_file()
        receipt_path.unlink()
        with runtime.engine.begin() as connection:
            store = UnitOfWork(connection)
            current_job = store.get("jobs", job["id"])
            attempt = store.one(
                "job_attempts",
                job_id=job["id"],
                lease_epoch=current_job["lease_epoch"],
            )
            store.change(
                "job_attempts",
                {"id": attempt["id"]},
                started_at=store.timestamp - timedelta(seconds=91),
            )
            expired = recover_expired_jobs(store)
            assert any(row[0]["id"] == job["id"] for row in expired)
            for failure in expired:
                update_failure_target(store, *failure)
            store.change("jobs", {"id": job["id"]}, next_reconcile_at=store.timestamp)

        reconcile_due(runtime)
        with runtime.engine.begin() as connection:
            store = UnitOfWork(connection)
            current_job = store.get("jobs", job["id"])
            assert current_job["status"] == "unknown"
            assert current_job["next_reconcile_at"] is None
            epoch = current_job["lease_epoch"]

        with runtime.engine.begin() as connection:
            store = UnitOfWork(connection)
            attempt = store.one("job_attempts", job_id=job["id"], lease_epoch=epoch)
            store.change("jobs", {"id": job["id"]}, lease_epoch=epoch + 1)
            record_receipt(store, attempt["id"], "stale-epoch-provider-id")
            assert store.get("jobs", job["id"])["next_reconcile_at"] is None
            store.change("jobs", {"id": job["id"]}, lease_epoch=epoch)
            store.change(
                "job_attempts", {"id": attempt["id"]}, provider_result_ref=None
            )

        allow_receipt_write.set()

        assert not execution.result(timeout=10)
        assert receipt_write_completed.is_set()

    assert len(provider_refs) == 1
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        current_job = store.get("jobs", job["id"])
        attempt = store.one("job_attempts", job_id=job["id"])
        delivery = store.get("delivery_messages", message["id"])
        assert current_job["status"] == "unknown"
        assert attempt["outcome"] == "unknown"
        assert attempt["provider_result_ref"] == provider_refs[0]
        assert delivery["status"] == "unknown"
        assert current_job["lease_epoch"] == epoch
        assert current_job["next_reconcile_at"] <= store.timestamp

    assert not execute(runtime, job["id"])
    assert len(provider_refs) == 1
    reconcile_due(runtime)

    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        current_job = store.get("jobs", job["id"])
        attempt = store.one("job_attempts", job_id=job["id"])
        delivery = store.get("delivery_messages", message["id"])
        assert current_job["status"] == "succeeded", (
            current_job["reconcile_count"],
            current_job["next_reconcile_at"],
            attempt["provider_result_ref"],
            attempt["recipient_membership_snapshot"],
            delivery["status"],
        )
        assert attempt["outcome"] == "succeeded"
        assert delivery["status"] == "accepted"
        assert delivery["provider_message_id"] == provider_refs[0]

    assert len(provider_refs) == 1
    assert not execute(runtime, job["id"])


def test_회사_수신자는_본인에게_전달한_pdf만_조회한다(company_case):
    import pytest

    from app.modules.delivery.service import received
    from app.platform.storage.files import file_access

    request, users, runtime = company_case
    company_id = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": users["alice"],
                "name": "회사 발송",
                "quota_bytes": 10_000_000,
            },
        ),
        201,
    )["id"]
    _change_member(request, users, company_id, "bob", revision=1, admin=True)
    _change_member(request, users, company_id, "charlie", revision=2)
    template, definition = _company_form(request, runtime, company_id)
    _connect(runtime, users["alice"])
    address = "charlie@example.test"
    _, messages = _approve(company_case, company_id, template, definition, [address])
    message, job = messages[address]
    assert execute(runtime, job["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        recipient = u.one("delivery_recipients", message_id=message["id"])
        actor = users["charlie"]
        received(u, actor, recipient["id"])
        with pytest.raises(AppError):
            received(u, users["bob"], recipient["id"])
        role = "recipient:" + recipient["id"]
        grant = u.one("resource_grants", user_id=actor, role=role)
        file_access(u, actor, grant["resource_id"])
        with pytest.raises(AppError):
            file_access(
                u, actor, grant["resource_id"], required_role=f"recipient:{uuid4()}"
            )
        u.change("resource_grants", {"id": grant["id"]}, revoked_at=u.timestamp)
        with pytest.raises(AppError):
            received(u, actor, recipient["id"])
        with pytest.raises(AppError):
            file_access(u, actor, grant["resource_id"])
