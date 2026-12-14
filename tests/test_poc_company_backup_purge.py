"""Company backup checks are removed with only their owning scope."""

from uuid import uuid4

from app.modules.auth.service import SCOPES
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute, recover
from tests.test_poc_company_delivery import _approve, _company_form, _connect
from tests.test_poc_company_registration import _change_member

pytest_plugins = ("tests.test_poc_company",)


def _make_company_report_check(
    company_case, company_id, template, definition, source_id
):
    request, users, runtime = company_case
    approval, _ = _approve(
        company_case,
        company_id,
        template,
        definition,
        addresses=["backup-purge@example.test"],
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        approval_row = u.get("approvals", approval["id"])
        revision = u.get("report_revisions", approval_row["revision_id"])

    backup_path = f"/report-revisions/{revision['id']}/backups"
    prepared = request("alice", "POST", backup_path, json={})
    assert prepared.status_code == 202, prepared.text
    test_config = runtime.config
    runtime.config = test_config.model_copy(update={"app_env": "production"})
    try:
        assert execute(runtime, prepared.json()["data"]["job_id"])
    finally:
        runtime.config = test_config

    checked = request(
        "alice",
        "POST",
        "/backup-checks",
        json={"revision_id": revision["id"], "source_ids": [source_id]},
    )
    assert checked.status_code == 202, checked.text
    runtime.config = test_config.model_copy(update={"app_env": "production"})
    try:
        assert execute(runtime, checked.json()["data"]["job_id"])
    finally:
        runtime.config = test_config
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        check = u.one(
            "backup_checks",
            revision_id=revision["id"],
            owner_company_id=company_id,
        )
        assert check is not None
        approval_files = u.rows("approval_files", approval_id=approval["id"])
    return {
        "approval": approval_row,
        "approval_files": approval_files,
        "check": check,
        "report_id": revision["report_id"],
        "revision_id": revision["id"],
    }


def _make_company_backup_check(company_case, revision_id, source_id):
    request, _, runtime = company_case
    with runtime.engine.begin() as connection:
        before = {
            row["id"]
            for row in UnitOfWork(connection).rows(
                "backup_checks", revision_id=revision_id, live=False
            )
        }
    response = request(
        "alice",
        "POST",
        "/backup-checks",
        json={"revision_id": revision_id, "source_ids": [source_id]},
    )
    assert response.status_code == 202, response.text
    test_config = runtime.config
    runtime.config = test_config.model_copy(update={"app_env": "production"})
    try:
        assert execute(runtime, response.json()["data"]["job_id"])
    finally:
        runtime.config = test_config
    with runtime.engine.begin() as connection:
        checks = UnitOfWork(connection).rows(
            "backup_checks", revision_id=revision_id, live=False
        )
    created = [row for row in checks if row["id"] not in before]
    assert len(created) == 1, created
    return created[0]


def _setup_checked_company(company_case):
    request, users, runtime = company_case
    response = request(
        "operator",
        "POST",
        "/ops/companies",
        json={
            "initial_admin_id": users["alice"],
            "name": "백업 검사 정리",
            "quota_bytes": 10 * 1024 * 1024,
        },
    )
    assert response.status_code == 201, response.text
    company_id = response.json()["data"]["id"]
    _change_member(request, users, company_id, "bob", revision=1, admin=True)
    template, definition = _company_form(request, runtime, company_id)
    mail_integration_id = _connect(runtime, users["alice"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        integration = u.add(
            "integrations",
            user_id=users["alice"],
            provider="google",
            account_ref=f"backup-purge-{company_id}",
            granted_scopes=[SCOPES["drive_write"]],
            encrypted_credentials={"fixture": True},
            status="active",
            expires_at=None,
        )
        source = u.add(
            "sources",
            user_id=users["alice"],
            kind="drive",
            purpose="output",
            integration_id=integration["id"],
            device_id=None,
            locator="test-folder",
            status="active",
        )
    first = _make_company_report_check(
        company_case, company_id, template, definition, source["id"]
    )
    second = _make_company_report_check(
        company_case, company_id, template, definition, source["id"]
    )
    return {
        "company_id": company_id,
        "first": first,
        "integration_id": integration["id"],
        "mail_integration_id": mail_integration_id,
        "source_id": source["id"],
        "second": second,
    }


def _add_unrelated_checks(company_case, company_id, check):
    request, users, runtime = company_case
    foreign_response = request(
        "operator",
        "POST",
        "/ops/companies",
        json={
            "initial_admin_id": users["charlie"],
            "name": "다른 회사 검사 보존",
            "quota_bytes": 10 * 1024 * 1024,
        },
    )
    assert foreign_response.status_code == 201, foreign_response.text
    foreign_company_id = foreign_response.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        facts = {
            key: check[key]
            for key in (
                "pdf_presence",
                "byte_match",
                "json_presence",
                "manifest_presence",
                "integrity",
                "restorability",
            )
        }
        foreign = u.add(
            "backup_checks",
            package_id=None,
            owner_id=None,
            owner_company_id=foreign_company_id,
            source_id=None,
            document_id=uuid4(),
            revision_id=uuid4(),
            checked_at=u.timestamp,
            **facts,
        )
        personal = u.add(
            "backup_checks",
            package_id=None,
            owner_id=users["charlie"],
            owner_company_id=None,
            source_id=None,
            document_id=uuid4(),
            revision_id=uuid4(),
            checked_at=u.timestamp,
            **facts,
        )
    return {"foreign": foreign, "personal": personal}


def _purge_report_asset(company_case, setup):
    request, _, runtime = company_case
    company_id = setup["company_id"]
    report_id = setup["first"]["report_id"]
    path = f"/admin/companies/{company_id}/assets"
    resource = {"kind": "report", "id": report_id}
    preview = request("alice", "POST", path + "/delete-preview", json=resource)
    assert preview.status_code == 200, preview.text
    original_impact = preview.json()["data"]
    added_check = _make_company_backup_check(
        company_case,
        setup["first"]["revision_id"],
        setup["source_id"],
    )
    stale = request(
        "alice",
        "POST",
        path + "/delete",
        json={
            key: original_impact[key]
            for key in (
                "resource",
                "impact_digest",
                "expected_company_revision",
            )
        },
    )
    assert stale.status_code == 409, stale.text
    preview = request("alice", "POST", path + "/delete-preview", json=resource)
    assert preview.status_code == 200, preview.text
    impact = preview.json()["data"]
    assert impact["impact_digest"] != original_impact["impact_digest"]
    assert impact["affected_items"] > original_impact["affected_items"]
    deleted = request(
        "alice",
        "POST",
        path + "/delete",
        json={
            key: impact[key]
            for key in ("resource", "impact_digest", "expected_company_revision")
        },
    )
    assert deleted.status_code == 202, deleted.text
    for _ in range(3):
        recover(runtime)
    with runtime.engine.begin() as connection:
        task = UnitOfWork(connection).get(
            "company_purge_tasks", deleted.json()["data"]["deletion_id"]
        )
    assert task["status"] == "succeeded", task
    return added_check["id"]


def test_회사_보고서_자산_정리가_해당_실제_검사만_삭제하고_다른_검사와_승인을_보존한다(
    company_case,
):
    request, _, runtime = company_case
    setup = _setup_checked_company(company_case)
    others = _add_unrelated_checks(
        company_case, setup["company_id"], setup["first"]["check"]
    )
    second_pdf_ids = {
        row["file_ref_id"]
        for row in setup["second"]["approval_files"]
        if row["file_ref_id"]
    }
    second_pdf_bytes = {
        file_id: request("alice", "GET", f"/files/{file_id}").content
        for file_id in second_pdf_ids
    }

    added_check_id = _purge_report_asset(company_case, setup)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            u.one("backup_checks", id=setup["first"]["check"]["id"], live=False) is None
        )
        assert u.one("backup_checks", id=added_check_id, live=False) is None
        assert (
            u.get("backup_checks", setup["second"]["check"]["id"])
            == setup["second"]["check"]
        )
        assert u.get("backup_checks", others["foreign"]["id"]) == others["foreign"]
        assert u.get("backup_checks", others["personal"]["id"]) == others["personal"]
        approval = u.get("approvals", setup["second"]["approval"]["id"])
        assert (
            approval["snapshot_sha256"]
            == setup["second"]["approval"]["snapshot_sha256"]
        )
        assert u.get("sources", setup["source_id"])["status"] == "active"
        assert u.get("integrations", setup["integration_id"])["status"] == "active"
        assert u.get("integrations", setup["mail_integration_id"])["status"] == "active"
    for file_id, content in second_pdf_bytes.items():
        assert request("alice", "GET", f"/files/{file_id}").content == content


def test_회사_delete_now가_실제_회사_검사만_삭제하고_개인_타사_검사와_출력연결은_보존한다(
    company_case,
):
    request, _, runtime = company_case
    setup = _setup_checked_company(company_case)
    others = _add_unrelated_checks(
        company_case, setup["company_id"], setup["first"]["check"]
    )
    path = f"/ops/companies/{setup['company_id']}"
    with runtime.engine.begin() as connection:
        revision = UnitOfWork(connection).get("companies", setup["company_id"])[
            "revision"
        ]
    preview = request(
        "operator",
        "POST",
        path + "/retire-preview",
        json={"expected_revision": revision},
    )
    assert preview.status_code == 200, preview.text
    queued = request(
        "operator",
        "POST",
        path + "/retire",
        json={
            "expected_company_revision": revision,
            "impact_digest": preview.json()["data"]["impact_digest"],
            "disposition": "delete_now",
        },
    )
    assert queued.status_code == 202, queued.text
    recover(runtime)
    task_path = path + f"/purge/{queued.json()['data']['id']}"
    assert request("operator", "GET", task_path).json()["data"]["status"] == "succeeded"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            u.one("backup_checks", owner_company_id=setup["company_id"], live=False)
            is None
        )
        assert u.get("backup_checks", others["foreign"]["id"]) == others["foreign"]
        assert u.get("backup_checks", others["personal"]["id"]) == others["personal"]
        assert u.get("sources", setup["source_id"])["status"] == "active"
        assert u.get("integrations", setup["integration_id"])["status"] == "active"
        assert u.get("integrations", setup["mail_integration_id"])["status"] == "active"
