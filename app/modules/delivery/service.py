from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import TYPE_CHECKING

from app.core.contracts import digest, dto, page
from app.core.exceptions import AppError, require
from app.modules.auth import (
    active_user_by_email,
    active_user_by_id,
    integration,
    integration_by_id,
    provider_integrations_by_account,
    user_by_id,
    users_by_ids,
)
from app.modules.document import version_by_id
from app.modules.report import revision_by_id
from app.modules.review import approval_by_id, approval_files_for_audience
from app.modules.workflow import (
    access,
    invalidate_job,
    job_attempts_for_jobs,
    job_by_id,
    target_jobs,
)
from app.platform.database.store import UnitOfWork, utc
from app.platform.storage.files import (
    ObjectStorage,
    file_access,
    file_dto,
    file_ref_by_id,
    grant,
    read_snapshot,
    ref_snapshot,
    sha,
)
from app.platform.storage.files import read_ref as read_ref

if TYPE_CHECKING:
    from app.bootstrap import Runtime

Row = dict[str, object]
FileSnapshot = tuple[str, str, str, str, str, int]


def register_approved_delivery(
    u: UnitOfWork,
    approval_id: str,
    revision: Row,
    recipient: Row,
    audience_key: str,
    integration_id: str | None,
    *,
    sender_id: str | None = None,
    test_delivery_only: bool = False,
) -> None:
    from app.modules.workflow import register_job

    message = u.add(
        "delivery_messages",
        approval_id=approval_id,
        audience_key=audience_key,
        message_key=audience_key,
        sender_integration_id=integration_id,
        sender_user_id=sender_id,
        ownership_company_id=revision.get("owner_company_id"),
        status="pending",
    )
    u.add(
        "delivery_recipients",
        message_id=message["id"],
        email=recipient["email"],
        address_kind=recipient["address_kind"],
        audience_key=audience_key,
        delivery_roles={
            "recipient_role": recipient["recipient_role"],
            "required_recipient": recipient.get("required_recipient", False),
        },
    )
    register_job(
        u,
        "send_message",
        message["id"],
        sender_id or revision["owner_id"],
        workflow_id=revision["workflow_id"],
        run_id=revision["run_id"] if sender_id else None,
        input_ref={"test_delivery_only": True} if test_delivery_only else None,
    )


def register_approved_storage(
    u: UnitOfWork,
    approval_id: str,
    revision: Row,
    source_id: str,
    *,
    sender_id: str | None = None,
) -> None:
    from app.modules.settings import owned_source
    from app.modules.workflow import register_job

    actor = sender_id or revision["owner_id"]
    source = owned_source(u, actor, source_id)
    require(source["purpose"] == "output")
    require(source["kind"] == "pc" if sender_id else source["status"] == "active")
    task = u.add(
        "storage_tasks",
        approval_id=approval_id,
        source_id=source_id,
        status="pending",
        destination_key=source_id,
    )
    register_job(
        u,
        "store_backup",
        task["id"],
        actor,
        workflow_id=revision["workflow_id"],
        run_id=revision["run_id"] if sender_id else None,
        input_ref={"test_pc_delivery_only": True} if sender_id else None,
    )


def withdraw_recipient(u: UnitOfWork, actor: str) -> None:
    for recipient in u.rows(
        "delivery_recipients", user_id_at_delivery=actor, live=False
    ):
        for receipt in u.rows("receipts", recipient_id=recipient["id"], live=False):
            u.remove("receipts", id=receipt["id"])
        u.change(
            "delivery_recipients",
            {"id": recipient["id"]},
            email=None,
            user_id_at_delivery=None,
            access_state="inaccessible",
        )


def approval_access(u: UnitOfWork, id: str, a: str) -> tuple[Row, Row]:
    ap = approval_by_id(u, id)
    v = revision_by_id(u, ap["revision_id"])
    access(u, v["workflow_id"], a)
    return ap, v


def _approved_snapshot_for_job(
    u: UnitOfWork, job: Row
) -> tuple[Row, Row, str, list[Row]]:
    """Resolve a job to its immutable approval and current sender context."""
    message = None
    if job["kind"] == "send_message":
        message = u.get("delivery_messages", job["target_id"])
        approval = approval_by_id(u, message["approval_id"])
    elif job["kind"] == "store_backup":
        task = storage_task_by_id(u, job["target_id"])
        approval = approval_by_id(u, task["approval_id"])
    else:
        require(False, "INVALID_STATE")
    revision = revision_by_id(u, approval["revision_id"])
    config = approval["snapshot"].get("delivery_config")
    require(
        isinstance(config, dict)
        and config == revision["delivery_config"]
        and approval["snapshot"].get("revision_id") == revision["id"],
        "APPROVAL_OUTPUT_MISMATCH",
    )
    require(
        digest(approval["snapshot"]) == approval["snapshot_sha256"],
        "APPROVAL_OUTPUT_MISMATCH",
    )
    actor = (
        message.get("sender_user_id")
        if message
        else job.get("actor_user_id") or job["owner_id"]
    ) or revision["owner_id"]
    require(
        (
            (message or {}).get("ownership_company_id")
            or job.get("owner_company_id")
            or None
        )
        == (revision.get("owner_company_id") or None),
        "APPROVAL_OUTPUT_MISMATCH",
    )
    access(u, revision["workflow_id"], actor, write=True)
    return (
        approval,
        revision,
        actor,
        u.rows("delivery_messages", approval_id=approval["id"]),
    )


def _approved_recipient_ids(
    u: UnitOfWork, recipients: list[Row], messages: list[Row]
) -> tuple[list[str | None], dict[str, list[str | None]]]:
    """Match persisted recipient rows to the approved audience configuration."""
    from app.modules.report import audience

    pinned_recipient_rows = sorted(
        (audience(rec), rec["address_kind"], rec["email"]) for rec in recipients
    )
    actual_recipient_rows = sorted(
        (row["audience_key"], row["address_kind"], row["email"])
        for current_message in messages
        for row in u.rows("delivery_recipients", message_id=current_message["id"])
    )
    require(
        actual_recipient_rows == pinned_recipient_rows,
        "APPROVAL_OUTPUT_MISMATCH",
    )
    recipient_ids_by_audience: dict[str, list[str | None]] = {}
    all_recipient_ids: list[str | None] = []
    for recipient in recipients:
        user = active_user_by_email(u, recipient["email"])
        recipient_id = user["id"] if user else None
        all_recipient_ids.append(recipient_id)
        recipient_ids_by_audience.setdefault(audience(recipient), []).append(
            recipient_id
        )
    return all_recipient_ids, recipient_ids_by_audience


def _authorize_snapshot_files(
    u: UnitOfWork,
    actor: str,
    approval: Row,
    messages: list[Row],
    recipient_ids_by_audience: dict[str, list[str | None]],
) -> None:
    """Check current sender ACL and recipient boundary for every frozen file."""
    from app.modules.classification import authorize_delivery_boundary

    audience_keys = {row["audience_key"] for row in messages}
    for audience_key in audience_keys:
        for file_row, ref, _ in frozen_file_refs(u, approval["id"], audience_key):
            file_access(u, actor, ref["id"])
            if file_row["role"] != "attachment":
                continue
            require(ref["kind"] == "source", "ATTACHMENT_UNAVAILABLE", 409)
            version = version_by_id(u, file_row["source_version_id"])
            require(version["file_ref_id"] == ref["id"], "ATTACHMENT_UNAVAILABLE", 409)
            authorize_delivery_boundary(
                u,
                actor,
                "document",
                version["document_id"],
                recipient_ids_by_audience.get(audience_key, []),
                recipient_can_read=lambda recipient_id, ref_id=ref["id"]: (
                    _recipient_can_read_file(u, recipient_id, ref_id)
                ),
            )


def _recipient_can_read_file(
    u: UnitOfWork, recipient_id: str, file_ref_id: str
) -> bool:
    file_access(u, recipient_id, file_ref_id)
    return True


def _recipient_can_read_report(
    u: UnitOfWork, recipient_id: str, report_id: str
) -> bool:
    from app.modules.report import report_access, report_by_id
    from app.modules.review import can_review_workflow

    report = report_by_id(u, report_id)
    report_access(
        u,
        report_id,
        recipient_id,
        reviewer_assigned=can_review_workflow(u, report["workflow_id"], recipient_id),
    )
    return True


def _authorize_snapshot_storage(
    u: UnitOfWork, actor: str, approval: Row, revision: Row, config: dict
) -> None:
    """Check current policy and access for every approved storage destination."""
    output_source_ids = config.get("output_source_ids") or []
    if output_source_ids:
        from app.modules.classification import authorize_resource_access

        authorize_resource_access(u, actor, "report", revision["report_id"], "export")
        from app.modules.settings import owned_source

        company_id = revision.get("owner_company_id")
        pinned_sender = approval["snapshot"].get("pc_sender", {})
        if company_id:
            require(
                pinned_sender.get("user_id") == actor
                and pinned_sender.get("source_ids") == output_source_ids,
                "APPROVAL_OUTPUT_MISMATCH",
            )
        for source_id in output_source_ids:
            source = owned_source(u, actor, source_id)
            require(
                source["purpose"] == "output" and source["status"] == "active",
                "SOURCE_ACCESS_FAILED",
                422,
            )
            if company_id:
                require(source["kind"] == "pc", "APPROVAL_OUTPUT_MISMATCH")
            if source["kind"] != "pc":
                current_integration = integration(u, actor, "drive_write")
                require(
                    source["integration_id"] == current_integration["id"],
                    "OAUTH_SCOPE_REQUIRED",
                    403,
                )


def authorize_approved_snapshot(u: UnitOfWork, job: Row) -> None:
    """Recheck every pinned recipient, attachment, and storage target before an effect."""
    approval, revision, actor, messages = _approved_snapshot_for_job(u, job)
    config = approval["snapshot"]["delivery_config"]
    recipients = config.get("recipients") or []
    all_recipient_ids, recipient_ids_by_audience = _approved_recipient_ids(
        u, recipients, messages
    )

    from app.modules.classification import authorize_delivery_boundary

    authorize_delivery_boundary(
        u,
        actor,
        "report",
        revision["report_id"],
        all_recipient_ids,
        recipient_can_read=lambda recipient_id: _recipient_can_read_report(
            u, recipient_id, revision["report_id"]
        ),
    )
    _authorize_snapshot_files(u, actor, approval, messages, recipient_ids_by_audience)
    _authorize_snapshot_storage(u, actor, approval, revision, config)


def recipient_dto(u: UnitOfWork, r: Row) -> Row:
    receipt = u.one("receipts", recipient_id=r["id"])
    msg = u.get("delivery_messages", r["message_id"])
    return dto(
        "RecipientResult",
        r,
        delivery_roles=[r["delivery_roles"]["recipient_role"]],
        registered_at_delivery=bool(r["user_id_at_delivery"]),
        receipt_id=receipt["id"] if receipt else None,
        accepted_at=msg["accepted_at"],
        viewed_at=receipt["viewed_at"] if receipt else None,
        confirmed_at=receipt["confirmed_at"] if receipt else None,
    )


def message_dto(u: UnitOfWork, m: Row) -> Row:
    return dto(
        "Message",
        m,
        recipients=[
            recipient_dto(u, r)
            for r in u.rows("delivery_recipients", message_id=m["id"])
        ],
    )


def owned_effect_job(u: UnitOfWork, actor: str, kind: str, target: str) -> str | None:
    job = next(
        (row for row in target_jobs(u, target, kind=kind, owner_id=actor, live=True)),
        None,
    )
    return job["id"] if job else None


def accepted_messages_for_approval(u: UnitOfWork, approval_id: str) -> list[Row]:
    return u.rows("delivery_messages", approval_id=approval_id, status="accepted")


def first_external_effect_started_at(
    u: UnitOfWork, review_request_id: str
) -> datetime | None:
    """Return the first recorded send or storage effect for this review."""
    approval = u.one("approvals", review_request_id=review_request_id, live=False)
    if not approval:
        return None
    started = []
    targets = [
        ("delivery_messages", "send_message"),
        ("storage_tasks", "store_backup"),
    ]
    for table, kind in targets:
        for target in u.rows(table, approval_id=approval["id"], live=False):
            jobs = target_jobs(u, target["id"], kind=kind, live=False)
            attempts = job_attempts_for_jobs(u, {job["id"] for job in jobs}, live=False)
            started.extend(
                attempt["effect_started_at"]
                for attempt in attempts
                if attempt["effect_started_at"] is not None
            )
            if table == "delivery_messages" and target["accepted_at"]:
                started.append(target["accepted_at"])
            if table == "storage_tasks":
                started.extend(
                    item["written_at"]
                    for item in u.rows(
                        "storage_items", storage_task_id=target["id"], live=False
                    )
                    if item["written_at"] is not None
                )
    return min(started) if started else None


def resume_warning_blocked(u: UnitOfWork, job: Row) -> bool:
    """Restore the target status for a same-job, ack-only dispatcher resume."""
    if job["kind"] == "send_message":
        message = u.one("delivery_messages", id=job["target_id"], live=False)
        if not message or message["status"] != "blocked":
            return False
        require(message["error_code"] == "SENSITIVE_WARNING_ACK_REQUIRED")
        u.change(
            "delivery_messages",
            {"id": message["id"]},
            status="pending",
            error_code=None,
        )
        return True
    if job["kind"] == "store_backup":
        task = u.one("storage_tasks", id=job["target_id"], live=False)
        if not task or task["status"] != "blocked":
            return False
        require(task["error_code"] == "SENSITIVE_WARNING_ACK_REQUIRED")
        u.change("storage_tasks", {"id": task["id"]}, status="pending", error_code=None)
        for item in u.rows(
            "storage_items", storage_task_id=task["id"], status="blocked", live=False
        ):
            u.change("storage_items", {"id": item["id"]}, status="pending")
        return True
    return False


def warning_blocked_job_ready(u: UnitOfWork, job: Row) -> bool:
    """검토 확인으로 막힌 기존 Job만 현재 상태를 재검사해 재개한다."""
    if (
        job["status"] != "blocked"
        or job["error_code"] != "SENSITIVE_WARNING_ACK_REQUIRED"
        or job["kind"] not in {"send_message", "store_backup"}
    ):
        return False
    table = "delivery_messages" if job["kind"] == "send_message" else "storage_tasks"
    target = u.one(table, id=job["target_id"], status="blocked", lock=True)
    if not target or target["error_code"] != "SENSITIVE_WARNING_ACK_REQUIRED":
        return False
    approval = approval_by_id(u, target["approval_id"])
    from app.modules.review import warning_acknowledgement_ready_to_resume

    return warning_acknowledgement_ready_to_resume(
        u, approval["review_request_id"], approval["revision_id"]
    )


def recheck_send_warning(u: UnitOfWork, job: Row) -> None:
    """발송 어댑터 호출 직전 현재 Revision의 민감 경고를 다시 확인한다."""
    message = u.get("delivery_messages", job["target_id"])
    approval = approval_by_id(u, message["approval_id"])
    revision = revision_by_id(u, approval["revision_id"])
    from app.modules.review import require_warning_acknowledgement

    require_warning_acknowledgement(
        u, approval["review_request_id"], revision, point="send"
    )


def storage_task_by_id(u: UnitOfWork, task_id: str) -> Row:
    """승인된 저장 작업의 대조 대상을 반환한다."""
    return u.get("storage_tasks", task_id)


def storage_task_if_exists(u: UnitOfWork, task_id: str) -> Row | None:
    """대조 대상 저장 작업이 있으면 반환한다."""
    return u.one("storage_tasks", id=task_id)


def storage_items_for_task(
    u: UnitOfWork,
    task_id: str,
    *,
    live: bool = True,
) -> list[Row]:
    """저장 작업에 포함된 파일의 저장 상태를 조회한다."""
    return u.rows("storage_items", storage_task_id=task_id, live=live)


def recipients_for_message(u: UnitOfWork, message_id: str) -> list[Row]:
    return u.rows("delivery_recipients", message_id=message_id)


def receipt_for_recipient(u: UnitOfWork, recipient_id: str) -> Row | None:
    return u.one("receipts", recipient_id=recipient_id)


def delivery(
    u: UnitOfWork,
    a: str,
    b: dict[str, object] | bytes,
    p: dict[str, str],
    q: dict[str, str | int],
    app: Runtime,
) -> Row:
    ap, v = approval_access(u, p["approval_id"], a)
    messages = u.rows("delivery_messages", approval_id=ap["id"])
    statuses = {m["status"] for m in messages}
    status = (
        "accepted"
        if statuses == {"accepted"}
        else "partial"
        if "accepted" in statuses
        else "unknown"
        if "unknown" in statuses
        else "failed"
        if statuses == {"failed"}
        else "blocked"
        if statuses == {"blocked"}
        else "pending"
    )
    return {
        "approval_id": ap["id"],
        "aggregate_status": status,
        "messages": [
            {
                **message_dto(u, m),
                **(
                    {"job_id": job_id}
                    if (job_id := owned_effect_job(u, a, "send_message", m["id"]))
                    else {}
                ),
            }
            for m in messages
        ],
        "storage": [
            dto(
                "StorageTask",
                s,
                destination_id=s["source_id"],
                job_id=owned_effect_job(u, a, "store_backup", s["id"]),
                items=[
                    dto("StorageItem", x, sha256=x["verified_sha256"])
                    for x in u.rows("storage_items", storage_task_id=s["id"])
                ],
            )
            for s in u.rows("storage_tasks", approval_id=ap["id"])
        ],
    }


def frozen_file_refs(
    u: UnitOfWork, approval_id: str, key: str, *, strict: bool = True
) -> list[tuple[Row, Row, FileSnapshot]]:
    """Return current metadata for the approved immutable references, not bytes."""
    files: list[tuple[Row, Row, FileSnapshot]] = []
    rows = approval_files_for_audience(u, approval_id, key, include_expired=strict)
    for row in rows:
        try:
            require(
                row["access_state"] == "active" and row["expires_at"] > u.timestamp,
                "ATTACHMENT_UNAVAILABLE",
            )
            ref = file_ref_by_id(u, row["file_ref_id"])
            snapshot = ref_snapshot(u, ref)
            require(
                snapshot[4] == row["frozen_sha256"]
                and snapshot[5] == row["frozen_size"],
                "ATTACHMENT_UNAVAILABLE",
            )
            if row["role"] == "attachment":
                source = version_by_id(u, row["source_version_id"])
                require(
                    source["file_ref_id"] == ref["id"]
                    and source["owner_id"] == ref["owner_id"],
                    "ATTACHMENT_UNAVAILABLE",
                )
        except AppError:
            if strict:
                raise AppError("ATTACHMENT_UNAVAILABLE", 409) from None
            continue
        files.append((row, ref, snapshot))
    if strict:
        require(
            sum(row["role"] == "pdf" for row, _, _ in files) == 1,
            "ATTACHMENT_UNAVAILABLE",
        )
    return files


def block_company_deliveries(
    u: UnitOfWork,
    actor: str,
    *,
    company_id: str | None = None,
    integration_id: str | None = None,
) -> None:
    require(company_id or integration_id)
    scope = {"sender_user_id": actor}
    if company_id:
        scope["ownership_company_id"] = company_id
    if integration_id:
        scope["sender_integration_id"] = integration_id
    for message in u.rows("delivery_messages", lock=True, **scope):
        if not message["ownership_company_id"] or message["status"] not in {
            "pending",
            "retry_wait",
            "sending",
            "unknown",
        }:
            continue
        for job in target_jobs(u, message["id"], kind="send_message", lock=True):
            invalidate_job(u, job)
            status = job_by_id(u, job["id"])["status"]
            if status == "cancelled":
                record_send_failure(
                    u,
                    message["id"],
                    "blocked",
                    "OAUTH_SCOPE_REQUIRED" if integration_id else "ACCESS_DENIED",
                )
            elif status == "unknown":
                record_send_failure(u, message["id"], "unknown", "RESULT_UNKNOWN")


def send_snapshot(u: UnitOfWork, job: Row) -> Row:
    message = u.get("delivery_messages", job["target_id"])
    require(message["status"] in {"pending", "retry_wait", "sending"})
    authorize_approved_snapshot(u, job)
    approval = approval_by_id(u, message["approval_id"])
    revision = revision_by_id(u, approval["revision_id"])
    from app.modules.review import require_warning_acknowledgement

    # 승인 출력·현재 경고 확인을 렌더 전에 재검사한다.
    require_warning_acknowledgement(
        u, approval["review_request_id"], revision, point="send"
    )
    owner = revision["owner_id"]
    if company_id := message["ownership_company_id"]:
        owner = message["sender_user_id"]
        require(
            owner is not None
            and owner == job["actor_user_id"]
            and company_id == revision["owner_company_id"] == job["owner_company_id"]
            and approval["snapshot"].get("sender")
            == {"user_id": owner, "integration_id": message["sender_integration_id"]},
            "APPROVAL_OUTPUT_MISMATCH",
        )
        require(
            message["sender_integration_id"] is not None, "OAUTH_SCOPE_REQUIRED", 403
        )
    else:
        require(owner == job["owner_id"], "ACCESS_DENIED", 403)
    sender = user_by_id(u, owner)
    require(sender["status"] == "active", "ACCESS_DENIED", 403)
    it = integration(u, owner, "gmail_send")
    require(
        not message["sender_integration_id"]
        or message["sender_integration_id"] == it["id"],
        "OAUTH_SCOPE_REQUIRED",
        403,
    )
    recipients = u.rows("delivery_recipients", message_id=message["id"])
    require(recipients and all(r["email"] for r in recipients), "INVALID_STATE")
    files = frozen_file_refs(u, approval["id"], message["audience_key"])
    if company_id:
        require(
            all(ref["owner_company_id"] == company_id for _, ref, _ in files),
            "APPROVAL_OUTPUT_MISMATCH",
        )
    # A deleted approval_file row is not permission to omit an attachment.
    from app.modules.report import audience

    approved_recipients = [
        recipient
        for recipient in approval["snapshot"]["delivery_config"]["recipients"]
        if audience(recipient) == message["audience_key"]
    ]
    require(
        sorted((r["address_kind"], r["email"]) for r in approved_recipients)
        == sorted((r["address_kind"], r["email"]) for r in recipients),
        "APPROVAL_OUTPUT_MISMATCH",
    )

    expected = {
        ref_id
        for rec in approval["snapshot"]["delivery_config"]["recipients"]
        if audience(rec) == message["audience_key"]
        for ref_id in rec["attachment_ref_ids"]
    }
    require(
        expected == {ref["id"] for row, ref, _ in files if row["role"] == "attachment"},
        "ATTACHMENT_UNAVAILABLE",
    )
    require(
        sum(f["frozen_size"] for f, _, _ in files if f["role"] == "attachment")
        <= 20_000_000,
        "ATTACHMENT_UNAVAILABLE",
    )
    return {
        "message_id": message["id"],
        "approval_id": approval["id"],
        "report_id": revision["report_id"],
        "snapshot_sha256": approval["snapshot_sha256"],
        "integration": it,
        "sender_email": sender["email"],
        "recipients": recipients,
        "files": files,
    }


def render_send(storage: ObjectStorage, snapshot: Row) -> bytes:
    from app.modules.report import validate_recipients

    recipients = snapshot["recipients"]
    validate_recipients(recipients)
    email = EmailMessage()
    email["From"] = snapshot["sender_email"]
    email["Subject"] = "승인 보고서"
    email["Message-ID"] = f"<{snapshot['message_id']}@haejwo.local>"
    for kind in ("to", "cc"):
        addresses = [r["email"] for r in recipients if r["address_kind"] == kind]
        if addresses:
            email[kind] = ", ".join(addresses)
    email.set_content("승인된 보고서를 첨부합니다.")
    for _, ref, facts in snapshot["files"]:
        data = read_snapshot(storage, facts)
        typ, sub = ref["media_type"].split("/", 1)
        email.add_attachment(data, maintype=typ, subtype=sub, filename=ref["filename"])
    mime = email.as_bytes()
    require(len(mime) <= 25_000_000, "ATTACHMENT_UNAVAILABLE")
    return mime


def reserve_send_capacity(u: UnitOfWork, integration_row: Row, message_id: str) -> Row:
    """Serialize the 24-hour allowance for the sending Google account.

    Unknown/sending effects reserve capacity until their attempt is outside the
    window. Missing attempt evidence never creates a free send reservation.
    The caller persists sending + effect_started_at in the same transaction.
    """
    account_rows = provider_integrations_by_account(
        u, "google", integration_row["account_ref"]
    )
    locked = [
        integration_by_id(u, row["id"], lock=True)
        for row in sorted(account_rows, key=lambda r: r["id"])
    ]
    current = next((r for r in locked if r and r["id"] == integration_row["id"]), None)
    require(
        current
        and current["status"] == "active"
        and current["granted_scopes"] == integration_row["granted_scopes"],
        "OAUTH_SCOPE_REQUIRED",
        403,
    )
    cutoff = u.timestamp - timedelta(hours=24)
    used = 0
    for row in locked:
        if not row:
            continue
        for msg in u.rows(
            "delivery_messages", sender_integration_id=row["id"], live=False
        ):
            if msg["id"] == message_id:
                continue
            if msg["accepted_at"] and utc(msg["accepted_at"]) > cutoff:
                used += 1
                continue
            if msg["status"] not in {"sending", "unknown"}:
                continue
            attempts = [
                attempt
                for job in target_jobs(u, msg["id"], kind="send_message", live=False)
                for attempt in job_attempts_for_jobs(u, {job["id"]}, live=False)
                if attempt["effect_started_at"]
            ]
            if not attempts or any(
                utc(attempt["effect_started_at"]) > cutoff for attempt in attempts
            ):
                used += 1
    require(used < 100, "PROVIDER_RATE_LIMIT", 429)
    return current


def prepare_send(
    u: UnitOfWork,
    job: Row,
    app: Runtime,
    *,
    snapshot: Row | None = None,
    mime: bytes | None = None,
) -> tuple[Row, bytes, dict[str, str | None]]:
    # The Worker passes pre-rendered, verified bytes. Legacy direct tests use
    # this same function without preflight; no product entrypoint does so.
    current = send_snapshot(u, job)
    if snapshot is not None:
        require(current == snapshot, "ATTACHMENT_UNAVAILABLE")
    members = {}
    for recipient in current["recipients"]:
        user = active_user_by_email(u, recipient["email"])
        members[recipient["id"]] = user["id"] if user else None

    from app.modules.classification import authorize_delivery_boundary

    authorize_delivery_boundary(
        u,
        job.get("actor_user_id") or job["owner_id"],
        "report",
        current["report_id"],
        list(members.values()),
        recipient_can_read=lambda recipient_id: _recipient_can_read_report(
            u, recipient_id, current["report_id"]
        ),
    )
    it = reserve_send_capacity(u, current["integration"], current["message_id"])
    if mime is None:
        mime = render_send(app.storage, current)
    u.change(
        "delivery_messages",
        {"id": current["message_id"]},
        status="sending",
        mime_digest=sha(mime),
        sender_integration_id=it["id"],
    )
    return it, mime, members


def finalize_send(
    u: UnitOfWork,
    job: Row,
    app: Runtime,
    provider_id: str,
    members: dict[str, str | None],
) -> tuple[str, Row, Row, bool, list[tuple[str, str]]]:
    m = u.get("delivery_messages", job["target_id"], lock=True)
    ap = approval_by_id(u, m["approval_id"])
    v = revision_by_id(u, ap["revision_id"])
    u.change(
        "delivery_messages",
        {"id": m["id"]},
        status="accepted",
        accepted_at=u.timestamp,
        provider_message_id=provider_id,
    )
    core_ids = {
        ap["reviewer_id"],
        *(f["assignee_id"] for f in ap["snapshot"]["body"]["followups"]),
    }
    core_emails = set(ap["snapshot"].get("core_recipient_emails", []))
    # 구형 승인 기록에는 고정 이메일이 없으므로 저장된 전체 대상 구성과 배정을 대조한다.
    if "core_recipient_emails" not in ap["snapshot"]:
        emails = {
            user["email"].casefold()
            for user in users_by_ids(u, core_ids)
            if user["id"] in core_ids
        }
        core_emails = {
            rec["email"].casefold()
            for rec in ap["snapshot"]["delivery_config"]["recipients"]
            if rec["recipient_role"] == "recipient"
            and rec["email"].casefold() in emails
        }
    core = False
    receipts = []
    files = frozen_file_refs(u, ap["id"], m["audience_key"], strict=False)
    readable_pdf = any(row["role"] == "pdf" for row, _, _ in files)
    for r in u.rows("delivery_recipients", message_id=m["id"]):
        user = members.get(r["id"])
        # The send-time membership snapshot may be stale after a provider
        # call. Do not grant access to a withdrawn account or a later signup.
        if user and active_user_by_id(u, user) is None:
            user = None
        u.change(
            "delivery_recipients",
            {"id": r["id"]},
            user_id_at_delivery=user,
            membership_fixed_at=u.timestamp,
        )
        role = r["delivery_roles"]
        if role["recipient_role"] == "recipient":
            if core_emails:
                core = core or r["email"].casefold() in core_emails
            else:
                core = core or role["required_recipient"]
        if user and readable_pdf:
            for _, ref, _ in files:
                grant(u, ref, user, f"recipient:{r['id']}")
            if not u.one("receipts", recipient_id=r["id"]):
                u.add("receipts", recipient_id=r["id"])
                receipts.append((user, r["id"]))
    return m["id"], ap, v, core, receipts


def received_access(u: UnitOfWork, a: str, id: str) -> tuple[Row, Row, Row, Row]:
    r = u.owner("delivery_recipients", id, a, "user_id_at_delivery")
    m = u.get("delivery_messages", r["message_id"])
    require(m["status"] == "accepted", "RESOURCE_NOT_FOUND", 404)
    ap = approval_by_id(u, m["approval_id"])
    v = revision_by_id(u, ap["revision_id"])
    company_id = v["owner_company_id"]
    sender = m["sender_user_id"] if company_id else v["owner_id"]
    require(
        m["ownership_company_id"] == company_id
        and sender is not None
        and active_user_by_id(u, sender) is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )
    from app.modules.classification import authorize_internal_output

    try:
        authorize_internal_output(u, a, "report", v["report_id"])
    except AppError as exc:
        if exc.info["code"] == "CLASSIFICATION_DENIED":
            raise AppError("RESOURCE_NOT_FOUND", 404) from None
        raise
    return r, m, ap, v


def received(u: UnitOfWork, a: str, id: str) -> Row:
    r, m, ap, v = received_access(u, a, id)
    rec = u.one("receipts", recipient_id=id)
    files = approval_files_for_audience(u, ap["id"], m["audience_key"])
    pdf = None
    attachments = []
    for f in files:
        if not f["file_ref_id"]:
            continue
        try:
            if f["role"] == "attachment":
                ref_record = file_ref_by_id(u, f["file_ref_id"])
                require(ref_record["kind"] == "source", "RESOURCE_NOT_FOUND", 404)
                version = version_by_id(u, f["source_version_id"])
                require(
                    version["file_ref_id"] == ref_record["id"],
                    "RESOURCE_NOT_FOUND",
                    404,
                )
                from app.modules.classification import authorize_internal_output

                authorize_internal_output(u, a, "document", version["document_id"])
            ref = file_access(u, a, f["file_ref_id"], required_role=f"recipient:{id}")
        except AppError as exc:
            if exc.status != 404 and exc.info["code"] != "CLASSIFICATION_DENIED":
                raise
            continue
        if f["role"] == "pdf":
            pdf = file_dto(u, ref)
        else:
            attachments.append(file_dto(u, ref))
    require(pdf is not None, "RESOURCE_NOT_FOUND", 404)
    return dto(
        "ReceivedReport",
        {
            "recipient_id": id,
            "approval_id": ap["id"],
            "revision_id": v["id"],
            "title": v["title"],
            "pdf": pdf,
            "permitted_attachments": attachments,
            "expires_at": v["expires_at"],
            "viewed_at": rec["viewed_at"],
            "confirmed_at": rec["confirmed_at"],
        },
    )


def get_received(
    u: UnitOfWork,
    a: str,
    b: dict[str, object] | bytes,
    p: dict[str, str],
    q: dict[str, str | int],
    app: Runtime,
) -> Row:
    return received(u, a, p["recipient_id"])


def list_received(
    u: UnitOfWork,
    a: str,
    b: dict[str, object] | bytes,
    p: dict[str, str],
    q: dict[str, str | int],
    app: Runtime,
) -> Row:
    result = []
    for r in u.rows("delivery_recipients", user_id_at_delivery=a):
        try:
            result.append(received(u, a, r["id"]))
        except AppError as e:
            if e.status != 404:
                raise
    return page(
        sorted(result, key=lambda row: row["recipient_id"]), q, key="recipient_id"
    )


def record_view(
    u: UnitOfWork,
    a: str,
    b: dict[str, object] | bytes,
    p: dict[str, str],
    q: dict[str, str | int],
    app: Runtime,
) -> Row:
    received(u, a, p["recipient_id"])
    rec = u.one("receipts", recipient_id=p["recipient_id"], lock=True)
    if not rec["viewed_at"]:
        u.change("receipts", {"id": rec["id"]}, viewed_at=u.timestamp)
    return dto("Receipt", u.get("receipts", rec["id"]))


def confirm(
    u: UnitOfWork,
    a: str,
    b: dict[str, object] | bytes,
    p: dict[str, str],
    q: dict[str, str | int],
    app: Runtime,
) -> tuple[Row, str, bool]:
    received(u, a, p["recipient_id"])
    rec = u.one("receipts", recipient_id=p["recipient_id"], lock=True)
    first = rec["confirmed_at"] is None
    if first:
        u.change(
            "receipts",
            {"id": rec["id"]},
            viewed_at=rec["viewed_at"] or u.timestamp,
            confirmed_at=u.timestamp,
        )
    _, _, ap, _ = received_access(u, a, p["recipient_id"])
    return dto("Receipt", u.get("receipts", rec["id"])), ap["id"], first


OPERATIONS = {
    "getDelivery": delivery,
    "getReceivedReport": get_received,
    "listReceivedReports": list_received,
    "recordReceiptView": record_view,
}


def record_send_failure(u: UnitOfWork, message_id: str, status: str, code: str) -> None:
    u.change("delivery_messages", {"id": message_id}, status=status, error_code=code)


def approval_effect_ids(u: UnitOfWork, approval_id: str) -> tuple[list[str], list[str]]:
    return (
        [m["id"] for m in u.rows("delivery_messages", approval_id=approval_id)],
        [s["id"] for s in u.rows("storage_tasks", approval_id=approval_id)],
    )
