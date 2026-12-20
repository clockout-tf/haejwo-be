"""서버 관계 데이터의 보존/삭제 조율.

RESTRICT 자식의 독립 기한을 유지한다. 명시 삭제에서만 선택한 범위의
파생 관계를 포함한다. 저장소별 물리 백업 삭제는 인프라 검증 대상이다.
"""

from typing import Any

from app.core.exceptions import require
from app.modules.lifecycle.ownership import retention_owners
from app.platform.database.maintenance import record_minimum_audit
from app.platform.database.retention import MINIMUM_TABLES
from app.platform.database.schema import SPEC
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import (
    mark_unreferenced_blobs,
    recalculate_usage,
    revoke_file_grants,
)
from app.platform.storage.files import purge_pending_blobs as purge_pending_blobs

KINDS = {
    "document": "documents",
    "document_version": "document_versions",
    "report": "reports",
    "report_revision": "report_revisions",
    "report_output": "report_outputs",
    "backup_package": "backup_packages",
    "file_ref": "file_refs",
    "account": "users",
}
# HTTP DeleteResource.kind은 자유 문자열이며 확장 계획도 동일 식별자를 사용한다.
KINDS.update(
    {
        "report_check": "report_checks",
        "edit_session": "edit_sessions",
        "review_request": "review_requests",
        "review_request_output": "review_request_outputs",
        "approval": "approvals",
        "approval_file": "approval_files",
        "delivery_message": "delivery_messages",
        "delivery_recipient": "delivery_recipients",
        "receipt": "receipts",
        "storage_task": "storage_tasks",
        "storage_item": "storage_items",
        "evidence_task": "evidence_tasks",
        "evidence_submission": "evidence_submissions",
        "evidence_decision": "evidence_decisions",
        "request": "requests",
        "notification_delivery": "notification_deliveries",
        "confirmation_record": "confirmation_records",
        "confirmation_correction": "confirmation_corrections",
        "job": "jobs",
        "job_attempt": "job_attempts",
        "pc_command": "pc_commands",
        "resource_grant": "resource_grants",
        "backup_preservation_choice": "backup_preservation_choices",
        "backup_check": "backup_checks",
        "workflow": "workflows",
        "workflow_run": "workflow_runs",
        "input_item": "input_items",
        "recording": "recordings",
        "audio_chunk": "audio_chunks",
        "transcript": "transcripts",
        "upload_reservation": "upload_reservations",
        "review_assignment": "review_assignments",
        "schedule": "schedules",
        "schedule_occurrence": "schedule_occurrences",
        "device": "devices",
        "channel_destination": "channel_destinations",
        "absence_period": "absence_periods",
        "report_template": "report_templates",
        "report_template_asset": "report_template_assets",
        "support_ticket": "support_tickets",
        "support_message": "support_messages",
        "support_email_delivery": "support_email_deliveries",
        "org_membership": "org_memberships",
        "settings_change_record": "settings_change_records",
    }
)


def identity(u: UnitOfWork, table: str, row: dict) -> tuple:
    return table, tuple(
        (c.name, row[c.name]) for c in u.table(table).primary_key.columns
    )


def restrict_children(u: UnitOfWork, table: str, row: dict) -> list:
    result = []
    for name, spec in SPEC.items():
        for col, f in spec["columns"].items():
            fk = f.get("fk")
            if fk and fk[0] == table and fk[2] == "RESTRICT" and row[fk[1]] is not None:
                result.extend(
                    (name, r) for r in u.rows(name, live=False, **{col: row[fk[1]]})
                )
    return result


def expand(u: UnitOfWork, roots: list) -> dict:
    """명시 삭제 범위의 RESTRICT 자식 및 실제 파생 자원만 확장한다."""
    found = {}
    pending = list(roots)
    while pending:
        table, row = pending.pop()
        key = identity(u, table, row)
        if key in found:
            continue
        found[key] = row
        pending.extend(restrict_children(u, table, row))
        rid = row.get("id")
        if not rid:
            continue
        if table == "report_revisions":
            pending.extend(
                ("backup_packages", r)
                for r in u.rows("backup_packages", revision_id=rid, live=False)
            )
        if table in {
            "document_versions",
            "report_outputs",
            "audio_chunks",
            "recordings",
            "backup_packages",
            "report_template_assets",
        }:
            from app.platform.storage.files import file_ref_record

            # 승인 첨부는 기존 원본 참조일 수 있으므로 approval_files에서 바이트를 연쇄 삭제하지 않는다.
            for col in ("file_ref_id", "pdf_ref_id", "json_ref_id", "manifest_ref_id"):
                if row.get(col):
                    ref = file_ref_record(u, row[col], live=False)
                    if ref:
                        # backup PDF는 보고서 출력 참조를 재사용한다. 별도 백업만 삭제할 때는 보존한다.
                        if table == "backup_packages" and col == "pdf_ref_id":
                            from app.modules.report import has_file_ref

                            if has_file_ref(u, ref["id"], live=False):
                                continue
                        pending.append(("file_refs", ref))
        if table == "file_refs":
            from app.platform.storage.files import grants_for_resource

            pending.extend(
                ("resource_grants", r)
                for r in grants_for_resource(u, "file_ref", rid, live=False)
            )
        if table == "schedules":
            from app.modules.workflow import schedule_occurrences_for_schedule

            pending.extend(
                ("schedule_occurrences", r)
                for r in schedule_occurrences_for_schedule(u, rid, live=False)
            )
        if table not in {
            "jobs",
            "job_attempts",
            "deletion_tasks",
            "deletion_items",
            "command_keys",
        }:
            from app.modules.reminder import requests_for_subject
            from app.modules.workflow import target_jobs

            pending.extend(("jobs", r) for r in target_jobs(u, rid, live=False))
            pending.extend(
                ("requests", r) for r in requests_for_subject(u, rid, live=False)
            )
    return found


def disable_reference(u: UnitOfWork, table: str, row: dict) -> None:
    """삭제될 참조의 상태를 먼저 무효화한다(독립 성공 기록은 변경하지 않음)."""
    from app.modules.reminder import cancel_notifications, close_request

    rid = row.get("id")
    if table in {"workflow_runs", "input_items"}:
        from app.platform.storage.files import release_related_reservations

        release_related_reservations(
            u, "run_id" if table == "workflow_runs" else "input_id", rid
        )
    if table in {"document_versions", "transcripts"}:
        from app.modules.document import invalidate_source_version

        invalidate_source_version(u, table, rid)
    elif table == "reports":
        if row.get("workflow_id"):
            from app.modules.workflow import end_report_runs

            end_report_runs(u, row["workflow_id"])
    elif table == "report_revisions":
        from app.modules.report import invalidate_revision
        from app.modules.review import cancel_expiring_revision_reviews

        close_request(u, "deletion_warning", rid)
        invalidate_revision(u, rid)
        for review_id in cancel_expiring_revision_reviews(u, rid):
            close_request(u, "review", review_id)
            close_request(u, "revision", review_id)
    elif table == "workflow_runs":
        from app.modules.workflow import release_run_slot

        release_run_slot(u, rid)
        close_request(u, "input_recovery", rid)
    elif table == "file_refs":
        from app.modules.settings import disable_personal_templates_for_file_ref

        disable_personal_templates_for_file_ref(u, rid)
        revoke_file_grants(u, rid)
    elif table == "report_templates":
        from app.modules.workflow import invalidate_template_overrides

        invalidate_template_overrides(u, rid)
    elif table == "review_requests":
        close_request(u, "review", rid)
        close_request(u, "revision", rid)
    elif table == "evidence_tasks":
        close_request(u, "evidence", rid)
    elif table == "delivery_recipients":
        close_request(u, "receipt", rid)
    elif table == "requests":
        cancel_notifications(u, rid)
    if (
        table not in {"jobs", "job_attempts", "deletion_tasks", "deletion_items"}
        and rid
    ):
        from app.modules.workflow import invalidate_job, target_jobs

        for job in target_jobs(u, rid, live=True, lock=True):
            invalidate_job(u, job)


def block_rows(u: UnitOfWork, selected: dict) -> None:
    for (table, pk), row in selected.items():
        disable_reference(u, table, row)
        if "access_state" in u.table(table).c and row.get("access_state") == "active":
            retention_owners()[table].block(u, table, dict(pk))
        for field in ("owner_id", "user_id", "target_user_id", "reviewer_id"):
            if row.get(field):
                u.bump(row[field])


def purge_rows(
    u: UnitOfWork, runtime: Any, selected: dict, *, independent: bool
) -> set[str]:
    """삭제 가능한 자식부터 반복 정리. 독립 유효 자식이 있을 때만 최소 행 유지."""
    # 양식 선택은 사용자 → 양식 순서로 잠근다. 만료 정리도 같은 순서를
    # 사용해야 양식 참조 FK 검사와 사용자 상태 갱신이 서로 기다리지 않는다.
    u.lock_users(
        *(
            row["owner_id"]
            for (table, _), row in selected.items()
            if table == "file_refs" and row["kind"] == "report_template"
        )
    )
    affected_blobs = {
        row["blob_id"] for (table, _), row in selected.items() if table == "file_refs"
    }
    # FK SET NULL 전에 업무상 상태 제약을 해소한다.
    for (table, pk), row in selected.items():
        if row.get("access_state") != "purged":
            disable_reference(u, table, row)
    remaining = dict(selected)
    while remaining:
        progressed = False
        for key, old in list(remaining.items()):
            table, pk = key
            row = u.one(table, live=False, lock=True, **dict(pk))
            if not row:
                del remaining[key]
                progressed = True
                continue
            children = restrict_children(u, table, row)
            if children:
                # 만료된 부모의 필수 내용은 NULL로 지운다. 아직 삭제할 자식이 있다면 먼저 처리.
                if any(identity(u, t, r) in remaining for t, r in children):
                    continue
                if independent and table in MINIMUM_TABLES:
                    if row["access_state"] != "purged":
                        retention_owners()[table].minimize(
                            u, table, dict(pk), independent=independent
                        )
                    del remaining[key]
                    progressed = True
                continue
            if table == "upload_reservations" and row["staged_object_key"]:
                from app.platform.storage.files import queue_object_deletion

                queue_object_deletion(u, row["staged_object_key"])
            if table == "report_template_assets" and row["object_key"]:
                from app.platform.storage.files import queue_object_deletion

                queue_object_deletion(u, row["object_key"])
            retention_owners()[table].remove(u, table, dict(pk))
            del remaining[key]
            progressed = True
        if not progressed:
            # 예상하지 않은 RESTRICT 관계를 성공으로 숨기지 않는다.
            require(
                False,
                "INVALID_STATE",
                409,
                "삭제 대상 관계를 안전하게 정리할 수 없습니다.",
            )
    # 참조가 제거된 뒤 blob을 잠그고 검사한다. 다른 유효 논리 참조가 있으면 보존한다.
    pending = mark_unreferenced_blobs(u, affected_blobs)
    recalculate_usage(
        u,
        {
            row["owner_company_id"]
            for (table, _), row in selected.items()
            if table in {"file_refs", "upload_reservations"}
            and row.get("owner_company_id")
        },
    )
    return pending


def expire_due(u: UnitOfWork, runtime: Any) -> None:
    selected = {}
    for table, spec in SPEC.items():
        if "access_state" not in spec["columns"]:
            continue
        for row in u.rows(table, live=False):
            if row["expires_at"] <= u.timestamp and row["access_state"] in {
                "active",
                "inaccessible",
                "purge_pending",
                "purged",
            }:
                selected[identity(u, table, row)] = row
    # 답변 등록이 먼저 시작됐다면 완료를 기다린 후 자식 관계를 다시 읽는다.
    u.lock_users(
        *(
            row["owner_id"]
            for (table, _), row in selected.items()
            if table == "support_tickets"
        )
    )
    # 임시 편집 및 슬롯은 부모 기한을 넘어 실행할 수 없다.
    for (table, _), row in list(selected.items()):
        if table == "support_tickets":
            # 문의에 종속된 답변과 발송 정보는 남은 기한과 관계없이 함께 삭제한다.
            current = u.one(table, id=row["id"], live=False, lock=True)
            if current and current["expires_at"] <= u.timestamp:
                selected.update(expand(u, [(table, current)]))
            else:
                selected.pop(identity(u, table, row), None)
        if table in {"report_revisions", "reports", "workflow_runs"}:
            from app.modules.report import expiring_edit_sessions

            for edit in expiring_edit_sessions(u, table, row["id"]):
                selected[identity(u, "edit_sessions", edit)] = edit
        if table == "file_refs":
            from app.modules.settings import template_assets_for_file_ref
            from app.platform.storage.files import grants_for_resource

            for grant in grants_for_resource(u, "file_ref", row["id"], live=False):
                selected[identity(u, "resource_grants", grant)] = grant
            for asset in template_assets_for_file_ref(u, row["id"]):
                selected[identity(u, "report_template_assets", asset)] = asset
    if selected:
        purge_rows(u, runtime, selected, independent=True)
    from app.modules.settings import expire_absences

    expire_absences(u)


def withdraw(u: UnitOfWork, runtime: Any, actor: str) -> None:
    from app.modules.auth import (
        deletion_root,
        disconnect_integration,
        user_integration_ids,
    )

    user = deletion_root(u, actor, lock=True)
    if not user:
        return
    if user["status"] != "withdrawing":
        return
    detach_account_participation(u, actor)
    for integration_id in user_integration_ids(u, actor):
        disconnect_integration(u, integration_id, actor)
    from app.modules.service_ops import anonymize_user_audit

    anonymize_user_audit(u, actor)
    selected = expand(u, [("users", user)])
    purge_rows(u, runtime, selected, independent=False)
    record_minimum_audit(u, "account_withdrawal", "succeeded")


def detach_account_participation(u: UnitOfWork, actor: str) -> None:
    # 타인의 독립 업무의 검토/증빙 배정은 취소하거나 명시적으로 재배정해야 한다.
    from app.modules.review import withdraw_reviewer

    withdraw_reviewer(u, actor)
    from app.modules.evidence import withdraw_participant
    from app.modules.reminder import close_request

    for task_id in withdraw_participant(u, actor):
        close_request(u, "evidence", task_id)
    # 수신자/검토자 등 타인의 독립 소유 데이터는 actor FK만 해제한다.
    from app.modules.delivery import withdraw_recipient

    withdraw_recipient(u, actor)
    from app.modules.workflow import remove_membership_identity

    remove_membership_identity(u, actor)
