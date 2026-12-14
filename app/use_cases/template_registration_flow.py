"""Template registration request entry points and replay authorization."""

from app.bootstrap import Runtime
from app.core.exceptions import require
from app.platform.database.store import UnitOfWork
from app.use_cases import revision_template_fork
from app.use_cases import template_registrations as drafts


def list_for_owner(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return drafts.list_registrations(u, actor, query)


def create(
    u: UnitOfWork,
    actor: str,
    body: dict,
    path: dict,
    query: dict,
    app: Runtime,
    *,
    verified: drafts.SourceUpload | None = None,
) -> dict:
    require(verified is not None)
    return drafts.create(u, app, actor, body, verified)


def get(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return drafts.registration(u, actor, path["registration_id"])


def update(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return drafts.update(u, actor, path["registration_id"], body)


def analyze(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return drafts.repeat_analysis(u, actor, path["registration_id"], body)


def validate(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return drafts.request_validation(u, actor, path["registration_id"], body)


def cancel(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return drafts.cancel(u, actor, path["registration_id"], body)


def activate(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: Runtime
) -> dict:
    return drafts.activate(u, actor, path["registration_id"], body)


def replay(
    u: UnitOfWork, actor: str, operation: str, result_id: str, path: dict
) -> dict:
    if operation == "activateTemplateRegistration":
        return drafts.activated_template(u, actor, path["registration_id"], result_id)
    return drafts.registration(u, actor, path.get("registration_id", result_id))


OPERATIONS = {
    "forkTemplateFromRevision": revision_template_fork.fork,
    "listTemplateRegistrations": list_for_owner,
    "createTemplateRegistration": create,
    "getTemplateRegistration": get,
    "updateTemplateRegistration": update,
    "retryTemplateAnalysis": analyze,
    "validateTemplateRegistration": validate,
    "cancelTemplateRegistration": cancel,
    "activateTemplateRegistration": activate,
}
