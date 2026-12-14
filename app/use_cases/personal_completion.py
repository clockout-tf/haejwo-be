"""개인 보고서의 확정은 승인 또는 전달을 만들지 않는다."""

from app.core.contracts import digest, dto
from app.core.exceptions import require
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
from app.modules.workflow import active_slot_for_run, release, run_access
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


def replay_finalize(
    u: UnitOfWork, actor: str, report_id: str, finalization_id: str
) -> dict:
    parent = report_access(u, report_id, actor)
    record = u.owner("personal_finalizations", finalization_id, actor)
    require(record["revision_id"] == parent["latest_revision_id"], "REVISION_CONFLICT")
    return dto("PersonalFinalization", record)
