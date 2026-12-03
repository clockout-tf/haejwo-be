"""Settings mutations and their reminder projection share the request transaction."""

from app.bootstrap import Runtime
from app.core.exceptions import require
from app.modules import settings
from app.modules.reminder import refresh_confirmations
from app.modules.settings import personal_templates
from app.platform.database.store import UnitOfWork


def create_absence(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    result = settings.create_absence(u, a, b, p, q, app)
    refresh_confirmations(u, a)
    return result


def update_absence(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    result = settings.update_absence(u, a, b, p, q, app)
    refresh_confirmations(u, p.get("user_id", a))
    return result


def delete_absence(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    result = settings.delete_absence(u, a, b, p, q, app)
    refresh_confirmations(u, a)
    return result


def admin_exclude(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    target = b["user_id"]
    result = settings.admin_exclude(u, a, b, p, q, app)
    exclusion_released = result.pop("_alert_exclusion_released")
    refresh_confirmations(u, target, alert_exclusion_released=exclusion_released)
    return result


def list_my_templates(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return personal_templates.list_personal_templates(u, a, q)


def create_my_template(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    verified: personal_templates.VerifiedPersonalTemplate | None = None,
) -> dict:
    require(verified is not None, "INVALID_STATE")
    return personal_templates.register_personal_template(
        u, a, app.storage, verified, previous_id=p.get("template_id")
    )


def set_my_template_enabled(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return personal_templates.set_personal_template_enabled(
        u, a, p["template_id"], b["enabled"]
    )


OPERATIONS = {
    "createAbsence": create_absence,
    "updateAbsence": update_absence,
    "removeAbsence": delete_absence,
    "adminCorrectAbsence": update_absence,
    "adminExclude": admin_exclude,
    "listMyTemplates": list_my_templates,
    "createMyTemplate": create_my_template,
    "createMyTemplateVersion": create_my_template,
    "setMyTemplateEnabled": set_my_template_enabled,
}


REMOTE_OPERATIONS = {
    "registerSource",
    "connectChannel",
    "startChannelConnection",
    "completeChannelConnection",
}


def verification_context(
    u: UnitOfWork, operation: str, actor: str, body: dict
) -> dict | None:
    if operation == "registerSource" and body["kind"] == "drive":
        return settings.source_integration(u, actor, body)
    if operation == "connectChannel":
        return settings.channel_integration(u, actor, body)
    return None


def verify_remote(
    app: Runtime, operation: str, actor: str, body: dict, context: dict | None
) -> dict | None:
    if operation == "registerSource":
        if body["kind"] == "drive":
            app.adapters.verify_folder(context, body["locator"], body["purpose"])
        return context
    if operation == "connectChannel":
        app.adapters.verify_destination(context, body["target_ref"])
        return context
    return settings.verify_connection(
        actor, body, app, complete=operation == "completeChannelConnection"
    )
