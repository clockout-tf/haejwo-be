"""개인 보고서의 확정은 승인 또는 전달을 만들지 않는다."""

from app.core.contracts import digest, dto
from app.core.exceptions import require
from app.modules import report
from app.modules.report import flow_body
from app.modules.report.service import (
    cancel_run_edits,
    flow_definition,
    has_dirty_edit_session,
    report_access,
    revision_by_id,
    validate_body,
)
from app.modules.report.template_body import require_confirmed_template_fields
from app.modules.settings import template_by_id
from app.modules.workflow import active_slot_for_run, job_by_id, release, run_access
from app.platform.database.store import UnitOfWork


def finalize(u: UnitOfWork, actor: str, report_id: str, body: dict) -> dict:
    parent = report_access(u, report_id, actor, True)
    require(parent["owner_id"] == actor, "RESOURCE_NOT_FOUND", 404)
    require(
        parent["latest_revision_id"] == body["expected_revision_id"],
        "REVISION_CONFLICT",
    )
    revision = revision_by_id(u, parent["latest_revision_id"])
    run = run_access(u, body["run_id"], actor, True)
    require(revision["run_id"] == run["id"], "REVISION_CONFLICT")
    require(run["state_version"] == body["expected_state_version"], "REVISION_CONFLICT")
    require(
        run["completion_policy"] == "private_finalize"
        and run["work_context"] == {"kind": "personal"}
        and run["status"] == "editing"
        and active_slot_for_run(u, actor, run["id"]),
    )
    if run["kind"] == "initial":
        require(_has_successful_initial_check(u, report_id, revision, run["id"]))
    require(not has_dirty_edit_session(u, report_id), "UNCOMMITTED_CHANGES")
    require(not u.one("approvals", revision_id=revision["id"]))
    require(not u.one("review_requests", revision_id=revision["id"], status="pending"))
    if flow_body.is_flow(revision["body"]):
        flow_body.validate_body(
            revision["body"], flow_definition(u, revision), completing=True
        )
    else:
        validate_body(revision["body"], revision["source_refs"])
        if revision["template_id"]:
            template = template_by_id(u, revision["template_id"], actor)
            require_confirmed_template_fields(revision["body"], template["schema"])
    record = u.add(
        "personal_finalizations",
        run_id=run["id"],
        revision_id=revision["id"],
        owner_id=actor,
        finalized_by=actor,
        finalized_at=u.timestamp,
        expires_at=revision["expires_at"],
        snapshot_sha256=digest(
            {
                "revision_id": revision["id"],
                "body": revision["body"],
                "title": revision["title"],
            }
        ),
    )
    cancel_run_edits(u, run["id"])
    u.change(
        "workflow_runs",
        {"id": run["id"]},
        status="finalized",
        state_version=run["state_version"] + 1,
    )
    release(u, actor, run["id"])
    return dto("PersonalFinalization", record)


def _has_successful_initial_check(
    u: UnitOfWork, report_id: str, latest_revision: dict, run_id: str
) -> bool:
    """현재 실행의 최초 검수 성공이 같은 보고서 버전 계보에 있는지 확인한다."""
    revisions = report.revisions_for_report(u, report_id)
    revisions_by_id = {row["id"]: row for row in revisions}
    if len(revisions_by_id) != len(revisions):
        return False

    revision_id: str | None = latest_revision["id"]
    visited: set[str] = set()
    ancestry: list[dict] = []
    while revision_id:
        if revision_id in visited:
            return False
        visited.add(revision_id)
        revision = revisions_by_id.get(revision_id)
        if revision is None or revision["report_id"] != report_id:
            return False
        ancestry.append(revision)
        revision_id = revision["parent_revision_id"]

    for revision in ancestry:
        if revision["run_id"] != run_id:
            continue
        for check in report.checks_for_revision(u, revision["id"]):
            if check["status"] != "succeeded" or not check["job_id"]:
                continue
            job = job_by_id(u, check["job_id"])
            if (
                job
                and job["kind"] == "check_report"
                and job["status"] == "succeeded"
                and job["run_id"] == run_id
                and job["target_id"] == revision["id"]
                and job["input_ref"] == {}
            ):
                return True
    return False


def replay_finalize(
    u: UnitOfWork, actor: str, report_id: str, finalization_id: str
) -> dict:
    parent = report_access(u, report_id, actor)
    record = u.owner("personal_finalizations", finalization_id, actor)
    require(record["revision_id"] == parent["latest_revision_id"], "REVISION_CONFLICT")
    return dto("PersonalFinalization", record)
