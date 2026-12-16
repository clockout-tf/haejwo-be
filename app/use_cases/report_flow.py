"""Report reads that combine report ownership with review assignment access."""

from app.bootstrap import Runtime
from app.modules import report, review
from app.platform.database.store import UnitOfWork
from app.use_cases import personal_completion


def _report_access_context(
    u: UnitOfWork, report_id: str, actor: str
) -> tuple[dict, bool]:
    row = report.report_by_id(u, report_id)
    assigned = row["owner_id"] != actor and review.can_review_workflow(
        u, row["workflow_id"], actor
    )
    return row, assigned and not row["owner_company_id"]


def _revision_access_context(
    u: UnitOfWork, revision_id: str, actor: str
) -> tuple[dict, bool]:
    row = report.revision_by_id(u, revision_id)
    assigned = row["owner_id"] != actor and review.can_review_workflow(
        u, row["workflow_id"], actor
    )
    if assigned and row["owner_company_id"]:
        assigned = review.has_revision_review(u, revision_id, actor)
    return row, assigned


def get_report(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    row, reviewer_assigned = _report_access_context(u, p["report_id"], a)
    assignment = review.workflow_assignment(
        u, row["workflow_id"], row["id"], row["latest_revision_id"]
    )
    return report.get_report(
        u,
        a,
        b,
        p,
        q,
        app,
        reviewer_assigned=reviewer_assigned,
        reviewer_assignment=assignment,
    )


def get_revision(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    row, reviewer_assigned = _revision_access_context(u, p["revision_id"], a)
    return report.get_revision(u, a, b, p, q, app, reviewer_assigned=reviewer_assigned)


def list_revisions(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    _, reviewer_assigned = _report_access_context(u, p["report_id"], a)
    return report.list_revisions(
        u, a, b, p, q, app, reviewer_assigned=reviewer_assigned
    )


def list_checks(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    _, reviewer_assigned = _revision_access_context(u, p["revision_id"], a)
    return report.list_checks(u, a, b, p, q, app, reviewer_assigned=reviewer_assigned)


def list_outputs(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    _, reviewer_assigned = _revision_access_context(u, p["revision_id"], a)
    return report.list_outputs(u, a, b, p, q, app, reviewer_assigned=reviewer_assigned)


def diff(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    _, reviewer_assigned = _report_access_context(u, p["report_id"], a)
    return report.diff(u, a, b, p, q, app, reviewer_assigned=reviewer_assigned)


def revision_access(u: UnitOfWork, revision_id: str, actor: str) -> dict:
    row, reviewer_assigned = _revision_access_context(u, revision_id, actor)
    return report.revision_access(
        u, revision_id, actor, reviewer_assigned=reviewer_assigned
    )


def start_edit(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    return report.start_edit(
        u, a, b, p, q, app, approval_for_revision=review.approval_for_revision
    )


def finalize_personal(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return personal_completion.finalize(u, a, p["report_id"], b)


OPERATIONS = {
    "finalizePersonalReport": finalize_personal,
    "getReport": get_report,
    "getRevision": get_revision,
    "listReportRevisions": list_revisions,
    "listChecks": list_checks,
    "listOutputs": list_outputs,
    "diffReport": diff,
    "startEdit": start_edit,
}
