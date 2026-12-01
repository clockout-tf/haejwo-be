from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.core.contracts import dto, page
from app.core.exceptions import require
from app.modules.auth.service import admin
from app.modules.settings.service import current_exclusion_reason, excluded, settings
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


def cancel_notifications(
    u: UnitOfWork, request_id: str, status: str = "cancelled"
) -> None:
    for row in u.rows("notification_deliveries", request_id=request_id):
        if row["status"] in {"pending", "retry_wait"}:
            u.change("notification_deliveries", {"id": row["id"]}, status=status)
            from app.modules.workflow.service import cancel_unstarted_notification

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


def list_requests(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    return page([request_dto(u, r) for r in u.rows("requests", target_user_id=a)], q)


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
            for r in u.rows("absence_periods", user_id=a)
        )
        # Reconstruct the policy applicable over this particular opportunity.
        history = sorted(
            u.rows("settings_change_records", user_id=a, kind="alert_exclusion"),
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
            {"id": c["id"]},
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
        for absence in u.rows("absence_periods", user_id=c["user_id"])
    )
    if not ended_absence:
        return
    u.change(
        "confirmation_records",
        {"id": c["id"]},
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
        for absence in u.rows("absence_periods", user_id=user_id)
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
                    {"id": c["id"]},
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
    return page(
        [dto("Confirmation", r) for r in u.rows("confirmation_records", user_id=a)], q
    )


def admin_confirmations(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    admin(u, a, p["org_id"])
    users = [
        m["user_id"] for m in u.rows("org_memberships", org_id=p["org_id"], active=True)
    ]
    return page(
        [
            dto("Confirmation", c)
            for user in users
            for c in u.rows("confirmation_records", user_id=user)
        ],
        q,
    )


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
    c = u.get("confirmation_records", p["confirmation_id"])
    admin(u, a, p["org_id"], c["user_id"])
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


def workflow_allowed(u: UnitOfWork, a: str, w: str) -> None:
    from app.modules.workflow.service import access

    if u.one("requests", workflow_id=w, target_user_id=a):
        return
    access(u, w, a)


def preference(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    w = p["workflow_id"]
    workflow_allowed(u, a, w)
    row = u.one("workflow_notification_preferences", user_id=a, workflow_id=w)
    default = settings(u, a)["alarm_interval_min"]
    return {
        "workflow_id": w,
        "user_id": a,
        "interval_min": row["interval_min"] if row else None,
        "default_interval_min": default,
        "effective_interval_min": row["interval_min"] if row else default,
    }


def set_preference(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    w = p["workflow_id"]
    workflow_allowed(u, a, w)
    key = {"user_id": a, "workflow_id": w}
    row = u.one("workflow_notification_preferences", **key, live=False)
    if b["interval_min"] is None:
        if row:
            u.remove("workflow_notification_preferences", **key)
    elif row:
        u.change(
            "workflow_notification_preferences", key, interval_min=b["interval_min"]
        )
    else:
        u.add(
            "workflow_notification_preferences", **key, interval_min=b["interval_min"]
        )
    return preference(u, a, b, p, q, app)


def interval_seconds(deadline: datetime | None, now: datetime, minutes: int) -> int:
    if deadline:
        remain = (utc(deadline) - now).total_seconds()
        for upper, interval in [(30, 4), (60, 8), (180, 15), (300, 30), (600, 60)]:
            if 0 < remain <= upper:
                return interval
    return minutes * 60


def retention_warnings(u: UnitOfWork) -> None:
    from app.modules.workflow.service import register_job

    for v in u.rows("report_revisions"):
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
            for r in u.rows(
                "sources", user_id=v["owner_id"], purpose="output", status="active"
            )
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
        if sources and u.one(
            "report_outputs", revision_id=v["id"], audience_key="full"
        ):
            register_job(
                u,
                "check_backup",
                v["id"],
                v["owner_id"],
                workflow_id=v["workflow_id"],
                input_ref={"source_ids": sources},
                effect_key=f"retention:{v['id']}:{int(stage.total_seconds())}",
            )
        latest = {}
        for row in sorted(
            u.rows("backup_checks", revision_id=v["id"], owner_id=v["owner_id"]),
            key=lambda x: x["checked_at"],
        ):
            if row["source_id"] in sources and row["checked_at"] >= boundary:
                latest[row["source_id"]] = row
        pdf = any(
            c["pdf_presence"] == "present" and c["byte_match"] == "match"
            for c in latest.values()
        )
        full = any(c["restorability"] == "restorable" for c in latest.values())
        pdf_only = bool(
            u.one(
                "backup_preservation_choices",
                revision_id=v["id"],
                owner_id=v["owner_id"],
            )
        )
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


def tick(u: UnitOfWork) -> None:
    retention_warnings(u)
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
                    {"id": c["id"]},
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
                {"id": c["id"]},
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
        from app.modules.workflow.service import register_job

        for dest in u.rows("channel_destinations", user_id=a, enabled=True):
            existing = u.rows(
                "notification_deliveries", request_id=r["id"], destination_id=dest["id"]
            )
            recent = [
                n
                for n in existing
                if n["planned_at"] > u.timestamp - timedelta(hours=1)
            ]
            if (
                any(
                    n["status"] in {"pending", "sending", "retry_wait", "unknown"}
                    for n in existing
                )
                or len(recent) >= 12
                or any(
                    n["planned_at"] > u.timestamp - timedelta(minutes=5)
                    for n in existing
                )
            ):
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
    "getWorkflowNotificationPreference": preference,
    "updateWorkflowNotificationPreference": set_preference,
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
