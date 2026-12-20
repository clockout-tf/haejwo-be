from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable, TypedDict

from app.core.contracts import dto, page
from app.core.exceptions import require
from app.modules.auth import (
    active_member_user_ids,
    membership_for_user_org,
    team_resource_admin,
)
from app.modules.report import all_revisions, has_output
from app.modules.settings import (
    absences_for_user,
    current_exclusion_reason,
    enabled_channel_destinations,
    excluded,
    exclusion_changes_for_user,
    settings,
    sources_for_user,
)
from app.platform.database.store import UnitOfWork, utc

if TYPE_CHECKING:
    from app.bootstrap import Runtime


def create_request(
    u: UnitOfWork,
    target: str,
    workflow: str | None,
    kind: str,
    subject: str,
    deadline: datetime | None = None,
    warning: str | None = None,
) -> dict[str, Any]:
    key = f"{kind}:{subject}:{warning or ''}"
    existing = u.one("requests", request_key=key, target_user_id=target, live=False)
    if existing:
        return existing
    r = u.add(
        "requests",
        target_user_id=target,
        workflow_id=workflow,
        kind=kind,
        subject_id=subject,
        request_key=key,
        status="open",
        deadline_at=deadline,
        next_notify_at=u.timestamp,
        warning_kind=warning,
    )
    exclusion_reason = current_exclusion_reason(u, target)
    u.add(
        "confirmation_records",
        request_id=r["id"],
        user_id=target,
        classification="excluded" if exclusion_reason else "unavailable",
        exclusion_reason=exclusion_reason,
    )
    u.bump(target)
    return r


def requests_for_subject(
    u: UnitOfWork, subject_id: str, *, live: bool = False
) -> list[dict]:
    """삭제 영향 관계 확장에 필요한 요청을 반환한다."""
    return u.rows("requests", subject_id=subject_id, live=live)


def cancel_notifications(
    u: UnitOfWork, request_id: str, status: str = "cancelled"
) -> None:
    for row in u.rows("notification_deliveries", request_id=request_id):
        if row["status"] in {"pending", "retry_wait"}:
            u.change("notification_deliveries", {"id": row["id"]}, status=status)
            from app.modules.workflow import cancel_unstarted_notification

            cancel_unstarted_notification(u, row["id"])


def complete(u: UnitOfWork, kind: str, subject: str) -> None:
    for r in u.rows("requests", kind=kind, subject_id=subject, status="open"):
        u.change(
            "requests",
            {"id": r["id"]},
            status="completed",
            completed_at=u.timestamp,
            next_notify_at=None,
        )
        c = u.one(
            "confirmation_records", request_id=r["id"], user_id=r["target_user_id"]
        )
        if c and c["confirmed_at"] is None:
            u.change(
                "confirmation_records",
                {"id": c["id"]},
                classification="confirmed",
                opportunity_at=c["opportunity_at"] or u.timestamp,
                confirmed_at=u.timestamp,
                confirmation_kind="domain_action",
            )
        cancel_notifications(u, r["id"])
        u.bump(r["target_user_id"])


def close_request(u: UnitOfWork, kind: str, subject: str) -> None:
    for r in u.rows("requests", kind=kind, subject_id=subject, status="open"):
        u.change("requests", {"id": r["id"]}, status="closed", next_notify_at=None)
        cancel_notifications(u, r["id"])
        u.bump(r["target_user_id"])


def request_dto(u: UnitOfWork, r: dict[str, Any]) -> dict[str, Any]:
    c = u.one("confirmation_records", request_id=r["id"], user_id=r["target_user_id"])
    return dto(
        "Request",
        r,
        allowed_action=r["kind"],
        acknowledged_at=c["confirmed_at"] if c else None,
    )


def open_requests_for_user(u: UnitOfWork, user_id: str) -> list[dict[str, Any]]:
    return [
        request_dto(u, request)
        for request in u.rows("requests", target_user_id=user_id, status="open")
    ]


def list_requests(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    rows = sorted(u.rows("requests", target_user_id=a), key=lambda row: row["id"])
    result = page(rows, q)
    return {**result, "items": [request_dto(u, row) for row in result["items"]]}


def confirmation_deadline(request: dict[str, Any], opportunity: datetime) -> datetime:
    deadline = request["deadline_at"]
    return (
        deadline
        if deadline and deadline > opportunity
        else opportunity + timedelta(hours=24)
    )


def recompute_confirmation(
    u: UnitOfWork,
    c: dict[str, Any],
    request: dict[str, Any],
    *,
    explicit_correction: bool = False,
) -> None:
    if c["confirmed_at"]:
        return
    if c["exclusion_reason"] == "manual_correction" and not explicit_correction:
        return
    a = c["user_id"]
    opportunity = c["opportunity_at"]
    current_reason = current_exclusion_reason(u, a)
    if request["status"] == "open" and current_reason == "alert_policy":
        classification, reason = "excluded", "alert_policy"
    elif request["status"] == "open" and not opportunity and current_reason:
        classification, reason = "excluded", current_reason
    elif not opportunity:
        classification, reason = "unavailable", None
    else:
        deadline = confirmation_deadline(request, opportunity)
        overlap = any(
            r["start_at"] < deadline and r["end_at"] > opportunity
            for r in absences_for_user(u, a)
        )
        # Reconstruct the policy applicable over this particular opportunity.
        history = sorted(
            exclusion_changes_for_user(u, a),
            key=lambda r: r["created_at"],
        )
        active = False
        excluded_window = False
        for event in history:
            if event["created_at"] >= deadline:
                break
            if event["created_at"] > opportunity and active:
                excluded_window = True
            active = bool(event["change_summary"].get("excluded"))
        excluded_window = excluded_window or active
        if excluded_window or overlap:
            classification, reason = (
                "excluded",
                ("alert_policy_history" if excluded_window else "absence"),
            )
        elif u.timestamp >= deadline:
            classification, reason = "unconfirmed", None
        else:
            classification, reason = "unavailable", None
    if c["classification"] != classification or c["exclusion_reason"] != reason:
        u.change(
            "confirmation_records",
            {
                "id": c["id"],
                "confirmed_at": None,
                "classification": c["classification"],
                "exclusion_reason": c["exclusion_reason"],
            },
            classification=classification,
            exclusion_reason=reason,
        )
        u.bump(a)


def reopen_after_absence(
    u: UnitOfWork,
    c: dict[str, Any],
    request: dict[str, Any],
    *,
    previous: dict[str, Any] | None = None,
    alert_exclusion_released: bool = False,
) -> None:
    """Give an open request a fresh view opportunity after an absence ends.

    A past absence can overlap the old opportunity window forever. Once it has
    ended, that old window remains excluded, but it must not block a new one.
    A retroactive deletion/edit is handled by recompute_confirmation first; if
    that removes the overlap, its corrected classification is preserved.
    """
    if (
        previous
        and request["status"] == "open"
        and not c["confirmed_at"]
        and previous["classification"] == "excluded"
        and previous["exclusion_reason"] == "absence"
        and previous["opportunity_at"] is None
        and not excluded(u, c["user_id"])
    ):
        u.change("requests", {"id": request["id"]}, next_notify_at=u.timestamp)
        u.bump(c["user_id"])
        return
    if (
        request["status"] == "open"
        and not c["confirmed_at"]
        and (
            c["opportunity_at"] is None or c["exclusion_reason"] == "manual_correction"
        )
        and not excluded(u, c["user_id"])
        and (
            ended_absence_since_last_notice(u, c["user_id"], request)
            or (
                c["exclusion_reason"] == "manual_correction"
                and alert_exclusion_released
            )
        )
    ):
        if (
            request["next_notify_at"] is None
            or utc(request["next_notify_at"]) > u.timestamp
        ):
            u.change("requests", {"id": request["id"]}, next_notify_at=u.timestamp)
            u.bump(c["user_id"])
        return
    if (
        request["status"] != "open"
        or c["confirmed_at"]
        or c["classification"] != "excluded"
        or c["exclusion_reason"] != "absence"
        or not c["opportunity_at"]
        or excluded(u, c["user_id"])
    ):
        return
    opportunity = utc(c["opportunity_at"])
    deadline = confirmation_deadline(request, opportunity)
    ended_absence = any(
        utc(absence["start_at"]) < deadline
        and utc(absence["end_at"]) > opportunity
        and utc(absence["end_at"]) <= u.timestamp
        for absence in absences_for_user(u, c["user_id"])
    )
    if not ended_absence:
        return
    u.change(
        "confirmation_records",
        {
            "id": c["id"],
            "confirmed_at": None,
            "classification": c["classification"],
            "exclusion_reason": c["exclusion_reason"],
        },
        classification="unavailable",
        exclusion_reason=None,
        opportunity_at=None,
    )
    u.change("requests", {"id": request["id"]}, next_notify_at=u.timestamp)
    u.bump(c["user_id"])


def ended_absence_since_last_notice(
    u: UnitOfWork, user_id: str, request: dict[str, Any]
) -> bool:
    notices = u.rows("notification_deliveries", request_id=request["id"], channel="web")
    baseline = max(
        (utc(notice["planned_at"]) for notice in notices),
        default=utc(request["created_at"]),
    )
    return any(
        baseline < utc(absence["end_at"]) <= u.timestamp
        for absence in absences_for_user(u, user_id)
    )


def refresh_confirmations(
    u: UnitOfWork, actor: str, *, alert_exclusion_released: bool = False
) -> None:
    for c in u.rows("confirmation_records", user_id=actor):
        request = u.one("requests", id=c["request_id"])
        if not request:
            continue
        if request["status"] == "open":
            if excluded(u, actor):
                cancel_notifications(u, request["id"], "suppressed")
            elif (
                not c["confirmed_at"]
                and c["exclusion_reason"] == "alert_policy"
                and current_exclusion_reason(u, actor) is None
            ):
                u.change(
                    "confirmation_records",
                    {
                        "id": c["id"],
                        "confirmed_at": None,
                        "exclusion_reason": "alert_policy",
                    },
                    classification="unavailable",
                    exclusion_reason=None,
                    opportunity_at=None,
                )
                u.change("requests", {"id": request["id"]}, next_notify_at=u.timestamp)
                c = u.get("confirmation_records", c["id"])
        recompute_confirmation(u, c, request)
        reopen_after_absence(
            u,
            u.get("confirmation_records", c["id"]),
            request,
            previous=c,
            alert_exclusion_released=alert_exclusion_released,
        )


def get_request(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    r = u.owner("requests", p["request_id"], a, "target_user_id")
    if q.get("_verified_view") and r["status"] == "open" and not excluded(u, a):
        c = u.one("confirmation_records", request_id=r["id"], user_id=a, lock=True)
        if (
            c
            and not c["confirmed_at"]
            and (
                c["opportunity_at"] is None
                or c["classification"] == "excluded"
                or c["exclusion_reason"] == "manual_correction"
            )
        ):
            u.change(
                "confirmation_records",
                {"id": c["id"]},
                opportunity_at=u.timestamp,
                classification="unavailable",
                exclusion_reason=None,
            )
            u.bump(a)
    return request_dto(u, r)


def acknowledge(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    r = u.owner("requests", p["request_id"], a, "target_user_id", lock=True)
    c = u.one("confirmation_records", request_id=r["id"], user_id=a)
    if not c["confirmed_at"]:
        require(r["status"] == "open", "INVALID_STATE")
        u.change(
            "confirmation_records",
            {"id": c["id"]},
            classification="confirmed",
            opportunity_at=c["opportunity_at"] or u.timestamp,
            confirmed_at=u.timestamp,
            confirmation_kind="explicit",
        )
    return dto("Confirmation", u.get("confirmation_records", c["id"]))


def list_confirmations(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    rows = sorted(u.rows("confirmation_records", user_id=a), key=lambda row: row["id"])
    return page([dto("Confirmation", row) for row in rows], q)


def admin_confirmations(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    team = team_resource_admin(u, a, p["org_id"])
    users = active_member_user_ids(u, p["org_id"])
    return page(
        [
            dto("Confirmation", c)
            for user in sorted(users)
            for c in sorted(
                u.rows("confirmation_records", user_id=user), key=lambda row: row["id"]
            )
            if _confirmation_in_team(u, c, team)
        ],
        q,
    )


def _confirmation_in_team(u: UnitOfWork, confirmation: dict, team: dict) -> bool:
    from app.modules.workflow import existing_workflow

    request = u.one("requests", id=confirmation["request_id"])
    work = (
        existing_workflow(u, request["workflow_id"])
        if request and request["workflow_id"]
        else None
    )
    company_id = team["company_id"]
    if company_id is None:
        return not work or work["owner_kind"] != "company"
    return bool(
        work
        and work["owner_company_id"] == company_id
        and (work["work_context"] or {}).get("org_id") == team["id"]
    )


def team_confirmation_access(
    u: UnitOfWork, actor: str, org_id: str, confirmation_id: str, *, write: bool = False
) -> dict:
    team = team_resource_admin(u, actor, org_id, write=write)
    confirmation = u.get("confirmation_records", confirmation_id, lock=write)
    require(
        membership_for_user_org(u, confirmation["user_id"], org_id)
        and _confirmation_in_team(u, confirmation, team),
        "RESOURCE_NOT_FOUND",
        404,
    )
    return confirmation


def correction(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    c = u.owner("confirmation_records", p["confirmation_id"], a, "user_id")
    require(b["reason"].strip(), "VALIDATION_ERROR", 422)
    return dto(
        "CorrectionRequest",
        u.add(
            "confirmation_corrections",
            confirmation_id=c["id"],
            requested_by=a,
            reason=b["reason"],
            status="pending",
        ),
    )


def correct(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    c = team_confirmation_access(u, a, p["org_id"], p["confirmation_id"], write=True)
    require(b["reason"].strip(), "VALIDATION_ERROR", 422)
    if b["classification"] == "confirmed":
        require(c["confirmed_at"] is not None, "INVALID_STATE")
    if b["classification"] == "unconfirmed":
        request = u.get("requests", c["request_id"])
        recompute_confirmation(u, c, request, explicit_correction=True)
        require(
            u.get("confirmation_records", c["id"])["classification"] == "unconfirmed",
            "INVALID_STATE",
        )
    u.change(
        "confirmation_records",
        {"id": c["id"]},
        classification=b["classification"],
        exclusion_reason=(
            "manual_correction"
            if b["classification"] in {"excluded", "unavailable"}
            else None
        ),
        correction_reason=b["reason"],
        corrected_by=a,
        corrected_at=u.timestamp,
    )
    for r in u.rows(
        "confirmation_corrections", confirmation_id=c["id"], status="pending"
    ):
        u.change(
            "confirmation_corrections",
            {"id": r["id"]},
            status="resolved",
            decided_by=a,
            decided_at=u.timestamp,
            decision_reason=b["reason"],
            new_classification=b["classification"],
        )
    return dto("Confirmation", u.get("confirmation_records", c["id"]))


class WorkflowNotificationPreference(TypedDict):
    workflow_id: str
    user_id: str
    interval_min: int | None
    default_interval_min: int
    effective_interval_min: int


def workflow_allowed(
    unit_of_work: UnitOfWork,
    actor_id: str,
    workflow_id: str,
    *,
    reviewer_assigned: bool = False,
) -> None:
    from app.modules.workflow import access

    if unit_of_work.one("requests", workflow_id=workflow_id, target_user_id=actor_id):
        return
    access(unit_of_work, workflow_id, actor_id, reviewer_assigned=reviewer_assigned)


def preference(
    unit_of_work: UnitOfWork,
    actor_id: str,
    workflow_id: str,
    *,
    reviewer_assigned: bool = False,
) -> WorkflowNotificationPreference:
    workflow_allowed(
        unit_of_work, actor_id, workflow_id, reviewer_assigned=reviewer_assigned
    )
    row = unit_of_work.one(
        "workflow_notification_preferences", user_id=actor_id, workflow_id=workflow_id
    )
    default = settings(unit_of_work, actor_id)["alarm_interval_min"]
    return {
        "workflow_id": workflow_id,
        "user_id": actor_id,
        "interval_min": row["interval_min"] if row else None,
        "default_interval_min": default,
        "effective_interval_min": row["interval_min"] if row else default,
    }


def set_preference(
    unit_of_work: UnitOfWork,
    actor_id: str,
    workflow_id: str,
    interval_min: int | None,
    *,
    reviewer_assigned: bool = False,
) -> WorkflowNotificationPreference:
    workflow_allowed(
        unit_of_work, actor_id, workflow_id, reviewer_assigned=reviewer_assigned
    )
    key = {"user_id": actor_id, "workflow_id": workflow_id}
    row = unit_of_work.one("workflow_notification_preferences", **key, live=False)
    if interval_min is None:
        if row:
            unit_of_work.remove("workflow_notification_preferences", **key)
    elif row:
        unit_of_work.change(
            "workflow_notification_preferences", key, interval_min=interval_min
        )
    else:
        unit_of_work.add(
            "workflow_notification_preferences", **key, interval_min=interval_min
        )
    return preference(
        unit_of_work, actor_id, workflow_id, reviewer_assigned=reviewer_assigned
    )


def interval_seconds(deadline: datetime | None, now: datetime, minutes: int) -> int:
    if deadline:
        remain = (utc(deadline) - now).total_seconds()
        for upper, interval in [(30, 4), (60, 8), (180, 15), (300, 30), (600, 60)]:
            if 0 < remain <= upper:
                return interval
    return minutes * 60


def _is_channel_notification_throttled(
    deliveries: list[dict[str, Any]], now: datetime
) -> bool:
    active_statuses = {"pending", "sending", "retry_wait", "unknown"}
    has_active_delivery = any(
        delivery["status"] in active_statuses for delivery in deliveries
    )
    recent_deliveries = [
        delivery
        for delivery in deliveries
        if delivery["planned_at"] > now - timedelta(hours=1)
    ]
    has_recent_delivery = any(
        delivery["planned_at"] > now - timedelta(minutes=5) for delivery in deliveries
    )
    return has_active_delivery or len(recent_deliveries) >= 12 or has_recent_delivery


def retention_warnings(
    u: UnitOfWork,
    backup_retention_state: Callable[[UnitOfWork, str, str], tuple[list[dict], bool]],
) -> None:
    from app.modules.workflow import register_job

    for v in all_revisions(u):
        remaining = v["expires_at"] - u.timestamp
        if remaining > timedelta(days=7):
            continue
        # Each threshold is a new external verification opportunity, not an extension.
        stage = next(
            span
            for span in (
                timedelta(minutes=10),
                timedelta(days=1),
                timedelta(days=3),
                timedelta(days=7),
            )
            if remaining <= span
        )
        boundary = v["expires_at"] - stage
        sources = [
            r["id"]
            for r in sources_for_user(u, v["owner_id"], status="active")
            if r["purpose"] == "output"
        ]
        old_warnings = {
            r["warning_kind"]: r
            for r in u.rows(
                "requests",
                target_user_id=v["owner_id"],
                kind="deletion_warning",
                subject_id=v["id"],
            )
        }
        if old_warnings and any(
            r["close_reason"] == "deletion_acknowledged" for r in old_warnings.values()
        ):
            continue
        if sources and has_output(u, v["id"], "full"):
            register_job(
                u,
                "check_backup",
                v["id"],
                v["owner_id"],
                workflow_id=v["workflow_id"],
                input_ref={"source_ids": sources},
                effect_key=f"retention:{v['id']}:{int(stage.total_seconds())}",
            )
        checks, pdf_only = backup_retention_state(u, v["id"], v["owner_id"])
        latest = {}
        for row in sorted(
            checks,
            key=lambda x: x["checked_at"],
        ):
            if row["source_id"] in sources and row["checked_at"] >= boundary:
                latest[row["source_id"]] = row
        pdf = any(
            c["pdf_presence"] == "present" and c["byte_match"] == "match"
            for c in latest.values()
        )
        full = any(c["restorability"] == "restorable" for c in latest.values())
        for warning, done in [("pdf", pdf), ("recovery", full or (pdf and pdf_only))]:
            old = old_warnings.get(warning)
            if done:
                if old and old["status"] == "open":
                    u.change(
                        "requests",
                        {"id": old["id"]},
                        status="completed",
                        completed_at=u.timestamp,
                        next_notify_at=None,
                    )
                    cancel_notifications(u, old["id"])
                    u.bump(v["owner_id"])
            elif not old:
                create_request(
                    u,
                    v["owner_id"],
                    v["workflow_id"],
                    "deletion_warning",
                    v["id"],
                    v["expires_at"],
                    warning,
                )
            elif old["status"] == "completed":
                u.change(
                    "requests",
                    {"id": old["id"]},
                    status="open",
                    completed_at=None,
                    next_notify_at=u.timestamp,
                )
                u.bump(v["owner_id"])
            elif old["status"] == "open" and not any(
                n["planned_at"] >= boundary
                for n in u.rows(
                    "notification_deliveries", request_id=old["id"], channel="web"
                )
            ):
                u.change("requests", {"id": old["id"]}, next_notify_at=u.timestamp)


def tick(
    u: UnitOfWork,
    backup_retention_state: Callable[[UnitOfWork, str, str], tuple[list[dict], bool]],
) -> None:
    retention_warnings(u, backup_retention_state)
    for r in u.rows("requests", status="open"):
        a = r["target_user_id"]
        c = u.one("confirmation_records", request_id=r["id"], user_id=a)
        if excluded(u, a):
            cancel_notifications(u, r["id"], "suppressed")
            exclusion_reason = current_exclusion_reason(u, a)
            if (
                c
                and not c["confirmed_at"]
                and c["exclusion_reason"] != "manual_correction"
                and (
                    c["classification"] != "excluded"
                    or c["exclusion_reason"] != exclusion_reason
                )
            ):
                u.change(
                    "confirmation_records",
                    {
                        "id": c["id"],
                        "confirmed_at": None,
                        "classification": c["classification"],
                        "exclusion_reason": c["exclusion_reason"],
                    },
                    classification="excluded",
                    exclusion_reason=exclusion_reason,
                )
                u.bump(a)
            continue
        if (
            c
            and c["classification"] == "excluded"
            and c["exclusion_reason"] == "alert_policy"
            and not c["confirmed_at"]
        ):
            u.change(
                "confirmation_records",
                {
                    "id": c["id"],
                    "confirmed_at": None,
                    "exclusion_reason": "alert_policy",
                },
                classification="unavailable",
                exclusion_reason=None,
                opportunity_at=None,
            )
            u.change("requests", {"id": r["id"]}, next_notify_at=u.timestamp)
            r["next_notify_at"] = u.timestamp
            u.bump(a)
        if c:
            current = u.get("confirmation_records", c["id"])
            recompute_confirmation(u, current, r)
            reopen_after_absence(
                u, u.get("confirmation_records", c["id"]), r, previous=current
            )
            r = u.get("requests", r["id"])
        if r["next_notify_at"] is None or utc(r["next_notify_at"]) > u.timestamp:
            continue
        pref = (
            u.one(
                "workflow_notification_preferences",
                user_id=a,
                workflow_id=r["workflow_id"],
            )
            if r["workflow_id"]
            else None
        )
        seconds = interval_seconds(
            r["deadline_at"],
            u.timestamp,
            pref["interval_min"] if pref else settings(u, a)["alarm_interval_min"],
        )
        u.add(
            "notification_deliveries",
            request_id=r["id"],
            channel="web",
            notification_key=f"web:{r['id']}:{u.timestamp.isoformat()}",
            status="pending",
            planned_at=u.timestamp,
        )
        from app.modules.workflow import register_job

        for dest in enabled_channel_destinations(u, a):
            existing = u.rows(
                "notification_deliveries", request_id=r["id"], destination_id=dest["id"]
            )
            if _is_channel_notification_throttled(existing, u.timestamp):
                continue
            notice = u.add(
                "notification_deliveries",
                request_id=r["id"],
                destination_id=dest["id"],
                channel=dest["provider"],
                notification_key=f"{dest['id']}:{r['id']}:{u.timestamp.isoformat()}",
                status="pending",
                planned_at=u.timestamp,
            )
            register_job(u, "notify", notice["id"], a, workflow_id=r["workflow_id"])
        u.change(
            "requests",
            {"id": r["id"]},
            next_notify_at=u.timestamp + timedelta(seconds=seconds),
        )
        u.bump(a)


def acknowledge_deletion(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    r = u.owner("requests", p["request_id"], a, "target_user_id", lock=True)
    require(r["kind"] == "deletion_warning", "INVALID_STATE")
    for warning in u.rows(
        "requests",
        kind="deletion_warning",
        subject_id=r["subject_id"],
        target_user_id=a,
    ):
        u.change(
            "requests", {"id": warning["id"]}, close_reason="deletion_acknowledged"
        )
    complete(u, "deletion_warning", r["subject_id"])
    return request_dto(u, u.get("requests", r["id"]))


OPERATIONS = {
    "acknowledgeDeletion": acknowledge_deletion,
    "listRequests": list_requests,
    "getRequest": get_request,
    "acknowledgeRequest": acknowledge,
    "listConfirmations": list_confirmations,
    "adminConfirmations": admin_confirmations,
    "requestCorrection": correction,
    "adminCorrectConfirmation": correct,
}


def record_notification_failure(
    u: UnitOfWork, delivery_id: str, status: str, code: str
) -> None:
    u.change(
        "notification_deliveries",
        {"id": delivery_id},
        status="failed" if status == "blocked" else status,
        error_code=code,
    )


def record_reconciled_notification(
    u: UnitOfWork, delivery_id: str, provider_ref: str
) -> None:
    u.change(
        "notification_deliveries",
        {"id": delivery_id},
        status="sent",
        provider_ref=provider_ref,
        sent_at=u.timestamp,
        error_code=None,
    )
