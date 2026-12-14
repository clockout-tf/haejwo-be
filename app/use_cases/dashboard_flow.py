"""대시보드와 동기화에 필요한 업무 정보를 모은다."""

from typing import Any

from app.core.contracts import page
from app.modules import auth, reminder, review, settings, workflow
from app.platform.database.store import UnitOfWork
from app.use_cases.input_flow import run_dto


def _current_work(u: UnitOfWork, actor: str) -> dict[str, Any]:
    slot = workflow.active_slot_for_owner(u, actor)
    run = workflow.run_if_exists(u, slot["run_id"]) if slot else None
    return {
        "active_run": run_dto(u, run, actor=actor) if run else None,
        "checklist": reminder.open_requests_for_user(u, actor),
        "review_pending": page(review.pending_reviews_for_user(u, actor), {})["items"],
    }


def dashboard(
    u: UnitOfWork,
    actor: str,
    *,
    include_company_contexts: bool = False,
    enforce_catalog: bool = False,
) -> dict[str, Any]:
    data = {
        **_current_work(u, actor),
        "defaults": settings.settings(u, actor)["defaults"],
        "templates": settings.enabled_templates(
            u,
            actor,
            include_company=include_company_contexts,
            enforce_catalog=enforce_catalog,
        ),
    }
    if include_company_contexts:
        from app.modules.auth.companies import my_companies

        data["company_contexts"] = my_companies(u, actor, {"limit": 100})["items"]
    return data


def sync(u: UnitOfWork, actor: str) -> dict[str, Any]:
    current = _current_work(u, actor)
    # Preserve the dashboard's existing settings initialization side effect.
    settings.settings(u, actor)
    return {
        "state_version": auth.user_by_id(u, actor)["state_version"],
        "server_time": u.timestamp,
        "active_run": current["active_run"],
        "requests": current["checklist"],
        "review_pending": current["review_pending"],
        "pending_pc_commands": workflow.pending_commands(u, actor),
    }
