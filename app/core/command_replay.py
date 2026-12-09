"""기존 결과 참조를 재인가하여 조회한다. 원문/토큰 응답을 중복키 테이블에 보관하지 않는다."""

from typing import Mapping

from app.bootstrap import Runtime
from app.core.contracts import dto
from app.core.exceptions import AppError, require
from app.modules import (
    auth,
    delivery,
    document,
    evidence,
    reminder,
    report,
    review,
    service_ops,
    settings,
    transcription,
    workflow,
)
from app.modules.lifecycle import deletion, pdf_only_preservation_choice
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import upload_dto
from app.use_cases.input_flow import run_dto as _run_dto


def replay(
    u: UnitOfWork,
    a: str,
    op: str,
    record: Mapping[str, object],
    b: Mapping[str, object],
    p: Mapping[str, object],
    q: Mapping[str, object],
    app: Runtime,
) -> object:
    id = record["result_ref"]
    if op == "adminAddTeamMember":
        return auth.team_member_result(u, a, p["org_id"], p["user_id"])
    if op in {"createSupportTicket", "createOpsSupportReply"}:
        from app.use_cases import support_flow

        return support_flow.replay(u, a, op, id, p, q, app)
    if op == "startWorkflow" and id:
        row = u.owner("workflows", id, a)
        run = u.one("workflow_runs", workflow_id=row["id"], kind="initial")
        require(run is not None, "RESOURCE_NOT_FOUND", 404)
        from app.use_cases.workflow_flow import get_workflow

        return {
            "workflow": get_workflow(u, a, {}, {"workflow_id": row["id"]}, {}, app),
            "run": _run_dto(u, run),
        }
    if op == "approveReport" and id:
        review.review_access(u, p["review_id"], a, True)
        from app.use_cases.review_flow import approval_dto

        return approval_dto(u, u.get("approvals", id))
    if op in {"reserveUpload", "uploadContent"} and id:
        return upload_dto(u.owner("upload_reservations", id, a))
    if op == "updateMyNickname":
        return {"nickname": auth.normalize_nickname(b["nickname"])[0]}
    if (
        op in {"createMyTemplate", "createMyTemplateVersion", "setMyTemplateEnabled"}
        and id
    ):
        from app.modules.settings.personal_templates import personal_template_response

        return personal_template_response(
            u,
            a,
            id,
            require_originals=op == "setMyTemplateEnabled" and b.get("enabled") is True,
        )
    if (
        op
        in {"startRecording", "putAudioChunk", "finishRecording", "interruptRecording"}
        and id
    ):
        return transcription.recording_dto(u, u.owner("recordings", id, a))
    if (
        op in {"selectInput", "attachInputUpload", "resolveInput", "reportInputFailure"}
        and id
    ):
        item = u.get("input_items", id)
        workflow.run_access(u, item["run_id"], a, True)
        return document.input_dto(item)
    if op == "updateSettings":
        return settings.get_settings(u, a, b, p, q, app)
    if op in {"createSchedule", "updateSchedule"}:
        return workflow.schedule_dto(u.owner("schedules", id, a))
    if op == "cancelOccurrence":
        r = u.get("schedule_occurrences", id)
        u.owner("schedules", r["schedule_id"], a)
        return workflow.occurrence_dto(u, r)
    if op in {"endRun", "completeInputSelection"}:
        return _run_dto(u, workflow.run_access(u, p["run_id"], a, True))
    if op in {"retryJob", "reconcileUnknown"}:
        return workflow.job_dto(u.owner("jobs", id or p["job_id"], a))
    if op in {"prepareOutputs", "requestRecheck", "prepareBackup", "checkBackup"}:
        r = u.owner("jobs", id, a)
        return {"job_id": r["id"], "status": r["status"]}
    if op == "saveGuideProgress":
        return settings.settings(u, a)["guide_progress"]
    if op in {"createAbsence", "updateAbsence", "adminCorrectAbsence"}:
        target = p.get("user_id", a)
        if "org_id" in p:
            auth.admin(u, a, p["org_id"], target)
        return dto("Absence", u.owner("absence_periods", id, target, "user_id"))
    if op == "registerSource":
        return dto("Source", u.owner("sources", id, a, "user_id"))
    if op == "connectChannel":
        row = u.owner("channel_destinations", id, a, "user_id")
        return dto(
            "Channel", row, status="active" if row["enabled"] else "disconnected"
        )
    if op in {"startChannelConnection", "completeChannelConnection"} and id:
        row = u.owner("integrations", id, a, "user_id")
        require(row["status"] == "active")
        return {"status": "connected", "authorization_url": None, "integration_id": id}
    if op == "setTracking":
        row = u.owner("documents", p["document_id"], a)
        return dto("Document", row, **document.document_tracking_fields(u, row))
    if op == "restoreDocument":
        return document.doc_version_dto(u, u.owner("document_versions", id, a))
    if op in {"restoreReport", "commitEdit"}:
        return report.revision_dto(u, report.revision_access(u, id, a, True), a)
    if op in {"startEdit", "saveDraft", "chooseAfterApproval", "cancelEdit"}:
        return report.edit_dto(report.edit_access(u, id or p["edit_id"], a))
    if op == "setReviewer":
        parent = report.report_access(u, p["report_id"], a, True)
        value = review.workflow_assignment(
            u, parent["workflow_id"], parent["id"], parent["latest_revision_id"]
        )
        require(value is not None)
        return value
    if op in {"requestReview", "rejectReport"}:
        return review.summary(u, review.review_access(u, id or p["review_id"], a)[0])
    if op in {"recordReceiptView", "confirmReceipt"}:
        delivery.received(u, a, p["recipient_id"])
        return dto("Receipt", u.get("receipts", id))
    if op == "submitEvidence":
        t = evidence.access(u, p["task_id"], a)
        require(t["assignee_id"] == a)
        return dto(
            "EvidenceSubmission", u.owner("evidence_submissions", id, a, "submitted_by")
        )
    if op == "judgeEvidence":
        t = evidence.access(u, p["task_id"], a)
        require(t["judge_id"] == a)
        return dto(
            "EvidenceDecision", u.owner("evidence_decisions", id, a, "decided_by")
        )
    if op == "requestCorrection":
        return dto(
            "CorrectionRequest",
            u.owner("confirmation_corrections", id, a, "requested_by"),
        )
    if op == "adminCorrectConfirmation":
        row = u.get("confirmation_records", id)
        auth.admin(u, a, p["org_id"], row["user_id"])
        return dto("Confirmation", row)
    if op == "acknowledgeRequest":
        r = u.owner("requests", p["request_id"], a, "target_user_id")
        return dto("Confirmation", u.get("confirmation_records", id))
    if op == "acknowledgeDeletion":
        return reminder.get_request(u, a, b, p, q, app)
    if op == "updateWorkflowNotificationPreference":
        from app.use_cases.reminder_flow import get_preference

        return get_preference(u, a, b, p, q, app)
    if op in {"createDictionary", "updateDictionary"}:
        auth.admin(u, a, p["org_id"])
        row = u.get("dictionaries", id)
        require(row["org_id"] == p["org_id"], "RESOURCE_NOT_FOUND", 404)
        return transcription.dict_dto(u, row)
    if op == "choosePdfOnlyPreservation":
        version = report.revision_access(u, p["revision_id"], a, True)
        choice = pdf_only_preservation_choice(u, a, version["id"])
        require(choice is not None, "RESOURCE_NOT_FOUND", 404)
        return dto("BackupPreservationChoice", choice)
    if op in {"createOpsTeam", "retireOpsTeam", "setOpsMembership"} and id:
        return service_ops.replay_mutation(u, a, op, id, p, q)
    if op in {"confirmDeletion", "disconnectIntegration", "disconnectSource"}:
        return deletion.deletion_dto(u, u.owner("deletion_tasks", id, a))
    if op == "previewDeletion":
        return deletion.preview_response(u, u.owner("deletion_tasks", id, a))
    if op == "submitPcResult":
        return dto("PcCommand", u.owner("pc_commands", id, a))
    if op in {"removeAbsence", "releaseUpload", "disconnectChannel"}:
        return {}
    if op == "adminExclude":
        auth.admin(u, a, p["org_id"], b["user_id"])
        return {}
    if op == "importBackup" and record.get("result_context"):
        result = record["result_context"]
        # Replay only the original reference-only outcome, under current authorization.
        for revision_id in (
            [result["revision_id"]] if result["revision_id"] else []
        ) + result["conflicting_revision_ids"]:
            revision = report.revision_access(u, revision_id, a, True)
            require(
                revision["report_id"] == result["report_id"], "RESOURCE_NOT_FOUND", 404
            )
        return result
    # 비밀 실행권/일회용 OAuth state 및 충돌 선택은 원문 재생 금지.
    raise AppError(
        "INVALID_STATE", 409, "이미 처리한 요청입니다. 현재 상태를 조회하세요."
    )
