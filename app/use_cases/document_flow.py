"""Document API orchestration across document, report, and review owners."""

from app.bootstrap import Runtime
from app.modules import document, report, review
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import review_file_grants_for_user


def _review_context(
    u: UnitOfWork, actor: str
) -> tuple[list[dict], dict[str, list[dict]]]:
    assignments = review.assignments_for_reviewer(u, actor)
    grants = {
        f"review:{assignment['workflow_id']}": review_file_grants_for_user(
            u, actor, assignment["workflow_id"]
        )
        for assignment in assignments
    }
    return assignments, grants


def list_documents(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    assignments, grants = _review_context(u, a)
    from functools import cache

    @cache
    def load_revisions() -> list[dict]:
        return report.revisions_for_owner(u, a)

    return document.list_documents(
        u,
        a,
        b,
        p,
        q,
        app,
        reviewer_assignments=assignments,
        grants_by_role=grants,
        load_revisions=load_revisions,
        include_company_copy=True,
    )


def list_versions(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    assignments, grants = _review_context(u, a)
    return document.list_versions(
        u, a, b, p, q, app, reviewer_assignments=assignments, grants_by_role=grants
    )


def diff_document(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    assignments, grants = _review_context(u, a)
    return document.diff_document(
        u, a, b, p, q, app, reviewer_assignments=assignments, grants_by_role=grants
    )


OPERATIONS = {
    "listDocuments": list_documents,
    "listDocumentVersions": list_versions,
    "diffDocument": diff_document,
}
