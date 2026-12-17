"""Company report generation uses an explicitly granted company original."""

import json
from datetime import timedelta
from pathlib import Path

import pytest

from app.modules.auth.service import SCOPES, begin_withdrawal
from app.modules.lifecycle import service as backup_service
from app.modules.settings.service import initialize
from app.modules.settings.templates import register_template
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute, recover
from tests.test_company_purge import _import
from tests.test_company_workflows import _create, company_case

__all__ = ["company_case"]

NATIVE = Path(__file__).parents[1] / "docs" / "approved_report_templates"


@pytest.mark.parametrize("revoke_starter", [False, True])
def test_명시_권한이_있는_회사_자료로_회사_보고서를_생성하고_내부_직원과_타사를_격리한다(
    company_case, monkeypatch, revoke_starter
):
    request, ids, runtime = company_case
    created_company = request(
        "operator",
        "POST",
        "/ops/companies",
        json={
            "initial_admin_id": ids["alice"],
            "name": "검증 회사",
            "quota_bytes": 10 * 1024 * 1024,
        },
    )
    assert created_company.status_code == 201, created_company.text
    company_id = created_company.json()["data"]["id"]
    _create(request, ids["charlie"], "타사")
    base = f"/admin/companies/{company_id}"
    member = request(
        "alice",
        "PUT",
        f"{base}/members/{ids['bob']}",
        json={
            "active": True,
            "is_admin": False,
            "expected_company_revision": 1,
            "expected_member_revision": None,
        },
    )
    assert member.status_code == 200, member.text
    raw = "회사 자료에서 주간 업무 결과를 확인합니다.".encode()
    company_doc = _import(request, company_id, raw, revision=2)
    definition = json.loads(
        (NATIVE / "definitions" / "weekly_report.json").read_bytes()
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        # This case tests explicit file grants; an unconfirmed L2 source is
        # correctly blocked at export, so the synthetic source is confirmed L1.
        u.change(
            "classification_policies",
            {"resource_type": "document", "resource_id": company_doc["document_id"]},
            classification="L1",
            confirmation_state="confirmed",
        )
        for person in ("alice", "bob", "charlie"):
            initialize(u, ids[person])
        template = register_template(
            u,
            definition["template_key"],
            definition["version"],
            definition["schema"],
            markdown_data=(NATIVE / "01_weekly_report.md").read_bytes(),
            docx_data=(NATIVE / "01_weekly_report.docx").read_bytes(),
            storage=runtime.storage,
        )
        ref_id = u.get("document_versions", company_doc["version_id"])["file_ref_id"]
    started = request(
        "bob",
        "POST",
        "/workflows",
        json={
            "work_context": {
                "kind": "company",
                "company_id": company_id,
                "org_id": None,
            },
            "template_id": template["id"],
            "input_modes": ["direct"],
            "source_ids": [],
        },
    )
    assert started.status_code == 201, started.text
    work = started.json()["data"]
    run_id = work["run"]["id"]
    selection = {
        "source_kind": "company_library",
        "company_document_version_id": company_doc["version_id"],
    }
    assert request("bob", "GET", f"/files/{ref_id}").status_code == 404
    assert (
        request("bob", "POST", f"/runs/{run_id}/inputs", json=selection).status_code
        == 404
    )
    granted = request(
        "alice",
        "PUT",
        f"{base}/grants",
        json={
            "expected_company_revision": 3,
            "resource_kind": "document",
            "resource_id": company_doc["document_id"],
            "user_id": ids["bob"],
            "role": "reader",
            "active": True,
        },
    )
    assert granted.status_code == 200, granted.text
    included = request("bob", "POST", f"/runs/{run_id}/inputs", json=selection)
    assert included.status_code == 201, included.text
    assert request("bob", "GET", f"/files/{ref_id}").content == raw
    assert request("charlie", "GET", f"/files/{ref_id}").status_code == 404
    closed = request(
        "bob",
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )
    assert closed.status_code == 200, closed.text
    for kind in ("generate_report", "check_report"):
        with runtime.engine.begin() as connection:
            job = UnitOfWork(connection).one("jobs", run_id=run_id, kind=kind)
        assert job["owner_company_id"] == company_id and job["owner_id"] is None
        assert job["actor_user_id"] == ids["bob"]
        assert execute(runtime, job["id"]), kind
        assert request("bob", "GET", f"/jobs/{job['id']}").status_code == 200
        assert request("charlie", "GET", f"/jobs/{job['id']}").status_code == 404
    loaded = request("bob", "GET", f"/workflows/{work['workflow']['id']}")
    report_id = loaded.json()["data"]["latest_report_id"]
    report = request("bob", "GET", f"/reports/{report_id}")
    assert report.status_code == 200, report.text
    revision = report.json()["data"]["current_revision"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        for name, identity in (
            ("reports", report_id),
            ("report_revisions", revision["id"]),
        ):
            row = u.get(name, identity)
            assert row["owner_company_id"] == company_id and row["owner_id"] is None
        assert (
            u.get("input_items", included.json()["data"]["id"])["ownership_company_id"]
            == company_id
        )
    assert request("charlie", "GET", f"/reports/{report_id}").status_code == 404
    reports_path = f"/companies/{company_id}/assets"
    assets = request("charlie", "GET", reports_path, params={"kind": "report"})
    assert assets.status_code == 404
    assert (
        request(
            "charlie", "GET", f"/report-revisions/{revision['id']}/backups"
        ).status_code
        == 404
    )
    backup_path = f"/report-revisions/{revision['id']}/backups"
    if not revoke_starter:
        denied_prepare = request("bob", "POST", backup_path, json={})
        assert denied_prepare.status_code == 403, denied_prepare.text
        assert denied_prepare.json()["error"]["code"] == "ACCESS_DENIED"
    else:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            company = u.get("companies", company_id)
            member = u.one(
                "company_memberships", company_id=company_id, user_id=ids["bob"]
            )
        promoted = request(
            "alice",
            "PUT",
            f"{base}/members/{ids['bob']}",
            json={
                "active": True,
                "is_admin": True,
                "expected_company_revision": company["revision"],
                "expected_member_revision": member["revision"],
            },
        )
        assert promoted.status_code == 200, promoted.text
    prepared = request("alice", "POST", backup_path, json={})
    assert prepared.status_code == 202, prepared.text

    if revoke_starter:
        original_prepare = backup_service.prepare_object
        prepared_keys = []

        def prepare_then_revoke_admin(storage, data):
            result = original_prepare(storage, data)
            prepared_keys.append(result.key)
            if len(prepared_keys) == 2:
                with runtime.engine.begin() as connection:
                    u = UnitOfWork(connection)
                    company = u.get("companies", company_id)
                    member = u.one(
                        "company_memberships",
                        company_id=company_id,
                        user_id=ids["alice"],
                    )
                    response = request(
                        "bob",
                        "PUT",
                        f"{base}/members/{ids['alice']}",
                        json={
                            "active": False,
                            "is_admin": False,
                            "expected_company_revision": company["revision"],
                            "expected_member_revision": member["revision"],
                        },
                    )
                    assert response.status_code == 200, response.text
            return result

        monkeypatch.setattr(backup_service, "prepare_object", prepare_then_revoke_admin)
        assert not execute(runtime, prepared.json()["data"]["job_id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert not u.rows("backup_packages", revision_id=revision["id"])
            assert not u.rows(
                "file_refs", resource_id=revision["id"], kind="backup_json"
            )
            assert not u.rows(
                "file_refs", resource_id=revision["id"], kind="backup_manifest"
            )
            pending = {row["object_key"] for row in u.rows("pending_object_deletions")}
            assert set(prepared_keys) <= pending
        return

    test_config = runtime.config
    # Keep the test signer/adapter, while exercising the production policy branch.
    production_worker_config = test_config.model_copy(update={"app_env": "production"})
    runtime.config = production_worker_config
    try:
        assert execute(runtime, prepared.json()["data"]["job_id"])
    finally:
        runtime.config = test_config
    prepared_job = request("alice", "GET", f"/jobs/{prepared.json()['data']['job_id']}")
    assert prepared_job.status_code == 200, prepared_job.text
    assert prepared_job.json()["data"]["status"] == "succeeded"

    backups = request("alice", "GET", backup_path)
    assert backups.status_code == 200, backups.text
    [package] = backups.json()["data"]["items"]
    assert package["pdf"] is not None
    assert package["json_file"] is not None
    assert package["manifest"] is not None
    assert request("charlie", "GET", f"/backups/{package['id']}").status_code == 404

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        output_integration = u.add(
            "integrations",
            user_id=ids["bob"],
            provider="google",
            account_ref=f"backup-drive-{company_id}",
            granted_scopes=[SCOPES["drive_write"]],
            encrypted_credentials={"fixture": True},
            status="active",
            expires_at=None,
        )
        output_source = u.add(
            "sources",
            user_id=ids["bob"],
            kind="drive",
            purpose="output",
            integration_id=output_integration["id"],
            device_id=None,
            locator="test-folder",
            status="active",
        )
    check_path = "/backup-checks"
    check_body = {
        "revision_id": revision["id"],
        "source_ids": [output_source["id"]],
    }
    denied_check = request("charlie", "POST", check_path, json=check_body)
    assert denied_check.status_code == 404, denied_check.text
    checked = request("bob", "POST", check_path, json=check_body)
    assert checked.status_code == 202, checked.text
    runtime.config = production_worker_config
    try:
        assert execute(runtime, checked.json()["data"]["job_id"])
    finally:
        runtime.config = test_config
    checked_job = request("bob", "GET", f"/jobs/{checked.json()['data']['job_id']}")
    assert checked_job.status_code == 200, checked_job.text
    assert checked_job.json()["data"]["status"] == "succeeded"

    checks_path = f"/report-revisions/{revision['id']}/backup-checks"
    checks = request("bob", "GET", checks_path)
    assert checks.status_code == 200, checks.text
    [check] = checks.json()["data"]["items"]
    assert check["source_id"] == output_source["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", checked.json()["data"]["job_id"])
        stored_package = u.get("backup_packages", package["id"])
        stored_check = u.one("backup_checks", id=check["id"])
        assert stored_package["owner_id"] is None
        assert stored_package["owner_company_id"] == company_id
        assert stored_package["owner_kind"] == "company"
        assert job["owner_id"] is None
        assert job["owner_company_id"] == company_id
        assert job["actor_user_id"] == ids["bob"]
        assert stored_check["owner_id"] is None
        assert stored_check["owner_company_id"] == company_id
        assert stored_check["owner_kind"] == "company"

    added = request(
        "alice",
        "PUT",
        f"{base}/members/{ids['charlie']}",
        json={
            "active": True,
            "is_admin": False,
            "expected_company_revision": 4,
            "expected_member_revision": None,
        },
    )
    assert added.status_code == 200, added.text
    assert request("charlie", "GET", f"/reports/{report_id}").status_code == 404
    assets = request("charlie", "GET", reports_path, params={"kind": "report"})
    assert assets.status_code == 200 and assets.json()["data"]["items"] == []
    grant = {
        "resource_kind": "report",
        "resource_id": report_id,
        "user_id": ids["charlie"],
        "role": "reader",
    }
    granted_report = request(
        "alice",
        "PUT",
        f"{base}/grants",
        json={
            **grant,
            "expected_company_revision": 5,
            "active": True,
        },
    )
    assert granted_report.status_code == 200, granted_report.text
    viewer_report = request("charlie", "GET", f"/reports/{report_id}")
    assert viewer_report.status_code == 200, viewer_report.text
    viewer_scope = viewer_report.json()["data"]["current_revision"]["actor_scope"]
    assert viewer_scope["owner"] == {"kind": "company", "company_id": company_id}
    assert viewer_scope["assignee_user_id"] == ids["bob"]
    assert request("charlie", "GET", f"/files/{ref_id}").status_code == 404
    for query in ({"kind": "report"}, {}):
        assets = request("charlie", "GET", reports_path, params=query)
        assert assets.status_code == 200, assets.text
        [asset] = assets.json()["data"]["items"]
        assert (asset["kind"], asset["id"], asset["version_id"]) == (
            "report",
            report_id,
            revision["id"],
        )
    revoked = request(
        "alice",
        "PUT",
        f"{base}/grants",
        json={
            **grant,
            "expected_company_revision": 6,
            "active": False,
        },
    )
    assert revoked.status_code == 200, revoked.text
    assert request("charlie", "GET", f"/reports/{report_id}").status_code == 404
    assets = request("charlie", "GET", reports_path, params={"kind": "report"})
    assert assets.status_code == 200 and assets.json()["data"]["items"] == []
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        for kind, state in (
            ("generate_report", "confirmed"),
            ("check_report", "unknown"),
        ):
            job = store.one("jobs", run_id=run_id, kind=kind)
            attempt = store.one("job_attempts", job_id=job["id"])
            assert attempt["usage_company_id"] == company_id
            assert attempt["usage_actor_user_id"] == ids["bob"]
            assert attempt["usage_user_id"] is None
            store.change(
                "job_attempts",
                {"id": attempt["id"]},
                usage_state=state,
                pricing_snapshot={},
                input_token_estimate=10,
                output_token_limit=10,
                reserved_cost_microusd=15,
                actual_input_tokens=7 if state == "confirmed" else None,
                actual_output_tokens=4 if state == "confirmed" else None,
                actual_cost_microusd=9 if state == "confirmed" else None,
            )
        start_at = (store.timestamp - timedelta(days=1)).isoformat()
        end_at = store.timestamp.isoformat()

    def company_usage():
        usage = request(
            "operator",
            "GET",
            f"/ops/companies/{company_id}/usage",
            params={"start_at": start_at, "end_at": end_at},
        )
        assert usage.status_code == 200, usage.text
        return usage.json()["data"]

    before = company_usage()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        expected_used_bytes = sum(
            u.get("file_blobs", ref["blob_id"])["size_bytes"]
            for ref in u.rows("file_refs", owner_company_id=company_id)
        )
    assert before["storage"] == {
        "used_bytes": expected_used_bytes,
        "reserved_bytes": 0,
        "quota_bytes": 10 * 1024 * 1024,
    }
    assert before["ai"] == {
        "start_at": start_at,
        "end_at": end_at,
        "confirmed_input_tokens": 7,
        "confirmed_output_tokens": 4,
        "confirmed_cost_microusd": 9,
        "reserved_cost_microusd": 15,
        "unknown_attempt_count": 1,
        "coverage": "complete",
    }
    personal = request(
        "operator",
        "GET",
        f"/ops/users/{ids['bob']}/ai-usage",
        params={"period_start": start_at, "period_end": end_at},
    )
    assert personal.status_code == 200, personal.text
    assert personal.json()["data"]["coverage"] == "complete"
    assert not any(personal.json()["data"]["ai"].values())
    source_before_revoke = request("bob", "GET", f"/files/{ref_id}")
    assert source_before_revoke.status_code == 200
    assert source_before_revoke.content == raw
    with runtime.engine.begin() as connection:
        current_company = UnitOfWork(connection).get("companies", company_id)
    source_grant_revoked = request(
        "alice",
        "PUT",
        f"{base}/grants",
        json={
            "expected_company_revision": current_company["revision"],
            "resource_kind": "document",
            "resource_id": company_doc["document_id"],
            "user_id": ids["bob"],
            "role": "reader",
            "active": False,
        },
    )
    assert source_grant_revoked.status_code == 200, source_grant_revoked.text
    assert request("bob", "GET", f"/files/{ref_id}").status_code == 404
    with runtime.engine.begin() as connection:
        begin_withdrawal(UnitOfWork(connection), ids["bob"])
    recover(runtime)
    assert company_usage()["ai"] == before["ai"]
    seen = request("alice", "GET", f"/reports/{report_id}")
    assert seen.status_code == 200, seen.text
    assert seen.json()["data"]["current_revision"]["id"] == revision["id"]
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        assert store.one("file_refs", id=ref_id) is not None
        assert (
            store.get("report_revisions", revision["id"])["owner_company_id"]
            == company_id
        )
