"""회사 종료 영향 확인과 접근 차단. 데이터 정리는 계정과 독립적이다."""

from datetime import datetime, timedelta

from app.core.contracts import digest, dto
from app.core.exceptions import require
from app.modules import delivery, reminder, report, review, workflow
from app.modules.auth import companies
from app.modules.lifecycle.team_purge import schedule_team_purge
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import release_company_actor_reservations

PREVIEW_SCOPE = "previewOpsCompanyRetirement"
PREVIEW_WINDOW = timedelta(minutes=10)


def pause_company_assignee(u: UnitOfWork, company_id: str, actor: str) -> None:
    delivery.block_company_deliveries(u, actor, company_id=company_id)
    delivery.block_company_pc_storage(u, actor, company_id=company_id)
    workflow.pause_company_assignee_schedules(u, company_id, actor)
    for run_id in workflow.pause_company_assignee_runs(u, company_id, actor):
        report.cancel_run_edits(u, run_id)
    for review_id in review.withdraw_company_reviewer(u, company_id, actor):
        reminder.close_request(u, "review", review_id)


def participants(u: UnitOfWork, company_id: str) -> set[str]:
    return {
        member["user_id"]
        for member in u.rows("company_memberships", company_id=company_id, active=True)
    }


def _impact(u: UnitOfWork, company: dict) -> dict:
    company_id = company["id"]
    teams = u.rows("organizations", company_id=company_id, retired_at=None)
    members = u.rows("company_memberships", company_id=company_id)
    workflows = u.rows("workflows", owner_company_id=company_id)
    all_runs = u.rows("workflow_runs", owner_company_id=company_id)
    documents = u.rows("documents", owner_company_id=company_id)
    reports = u.rows("reports", owner_company_id=company_id)
    schedules = u.rows("schedules", owner_company_id=company_id)
    reservations = [
        (row["id"], row["status"], row["sha256"])
        for row in u.rows("upload_reservations", owner_company_id=company_id)
        if row["status"] in {"reserved", "staged"}
    ]
    jobs = [
        job
        for workflow in workflows
        for job in u.rows("jobs", workflow_id=workflow["id"], status="unknown")
    ]
    return {
        "revision": company["revision"],
        "authz_revision": company["authz_revision"],
        "teams": sorted((item["id"], item["revision"]) for item in teams),
        "members": sorted((item["id"], item["revision"]) for item in members),
        "workflows": sorted(item["id"] for item in workflows),
        "runs": sorted((item["id"], item["state_version"]) for item in all_runs),
        "documents": sorted(
            (item["id"], item["latest_version_id"]) for item in documents
        ),
        "reports": sorted((item["id"], item["latest_revision_id"]) for item in reports),
        "schedules": sorted(
            (item["id"], item["schedule_version"]) for item in schedules
        ),
        "reservations": sorted(reservations),
        "unknown_jobs": sorted(item["id"] for item in jobs),
    }


def preview(u: UnitOfWork, company: dict, expected_revision: int) -> dict:
    companies.check_revision(company, expected_revision)
    require(company["status"] != "retired", "RESOURCE_NOT_FOUND", 404)
    impact = _impact(u, company)
    return {
        "company_id": company["id"],
        "expected_company_revision": company["revision"],
        "impact_digest": digest(impact),
        "team_ids": [item[0] for item in impact["teams"]],
        "affected_workflows": len(impact["workflows"]),
        "affected_assets": len(impact["documents"]) + len(impact["reports"]),
        "pending_unknown_effects": len(impact["unknown_jobs"]),
        "expires_at": u.timestamp + PREVIEW_WINDOW,
    }


def _verify_preview(
    u: UnitOfWork, actor: str, company: dict, confirmed_digest: str
) -> None:
    require(digest(_impact(u, company)) == confirmed_digest, "REVISION_CONFLICT")
    require(
        any(
            context.get("company_id") == company["id"]
            and context.get("impact_digest") == confirmed_digest
            and datetime.fromisoformat(context["expires_at"]) > u.timestamp
            for call in u.rows("command_keys", user_id=actor, scope=PREVIEW_SCOPE)
            if (context := call["result_context"])
        ),
        "REVISION_CONFLICT",
        409,
        "회사 종료 영향 미리보기를 다시 확인하세요.",
    )


def retire(u: UnitOfWork, actor: str, company: dict, body: dict) -> dict:
    require(company["status"] != "retired", "RESOURCE_NOT_FOUND", 404)
    companies.check_revision(company, body["expected_company_revision"])
    _verify_preview(u, actor, company, body["impact_digest"])
    company_id = company["id"]
    due = (
        u.timestamp
        if body["disposition"] == "delete_now"
        else u.timestamp + timedelta(days=90)
    )
    for member in u.rows(
        "company_memberships", company_id=company_id, active=True, lock=True
    ):
        pause_company_assignee(u, company_id, member["user_id"])
        release_company_actor_reservations(u, company_id, member["user_id"])
        u.change(
            "company_memberships",
            {"id": member["id"]},
            active=False,
            is_admin=False,
            revision=member["revision"] + 1,
        )
        u.bump(member["user_id"])
    for team in u.rows(
        "organizations", company_id=company_id, retired_at=None, lock=True
    ):
        u.change(
            "organizations",
            {"id": team["id"]},
            retired_at=u.timestamp,
            purge_due_at=due,
            revision=team["revision"] + 1,
        )
        u.change(
            "org_memberships", {"org_id": team["id"]}, active=False, is_admin=False
        )
        schedule_team_purge(u, team["id"], due)
    companies.bump_revision(
        u,
        company,
        permissions_changed=True,
        status="retired",
        retired_at=u.timestamp,
        purge_due_at=due,
    )
    task = u.add(
        "company_purge_tasks",
        company_id=company_id,
        status="pending",
        stage="scope",
        impact_digest=body["impact_digest"],
        purge_due_at=due,
        lease_epoch=0,
        attempt_count=0,
        expires_at=None,
    )
    return dto("CompanyPurge", task)


def get_task(u: UnitOfWork, company_id: str, task_id: str) -> dict:
    row = u.one("company_purge_tasks", id=task_id, company_id=company_id, live=False)
    require(row is not None, "RESOURCE_NOT_FOUND", 404)
    return dto("CompanyPurge", row)
