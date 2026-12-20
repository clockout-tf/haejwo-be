"""Coordinate request-specific verification before the business transaction."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.bootstrap import Runtime
from app.core.exceptions import AppError, require
from app.modules import document, lifecycle, review, transcription
from app.modules.document import company_documents
from app.modules.settings import personal_templates
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import (
    PreparedObject,
    fetch_refs,
    prepare_object,
    read_snapshot,
    release_staged_uploads,
    validate_stage,
    verify_snapshot,
)
from app.use_cases import (
    input_flow,
    owner_backups,
    pc_flow,
    settings_flow,
    template_registrations,
)

VERIFICATION_OPERATIONS = {
    "importBackup",
    "importOwnerBackup",
    "uploadContent",
    "putAudioChunk",
    "requestReview",
    "approveReport",
    "restoreDocument",
    "submitPcResult",
    "createMyTemplate",
    "createMyTemplateVersion",
    "createTemplateRegistration",
    "replaceInputRoleSelection",
    "resolveInput",
} | company_documents.COMMANDS


def needs_verification(op: str) -> bool:
    return op in VERIFICATION_OPERATIONS or op in settings_flow.REMOTE_OPERATIONS


@dataclass(frozen=True)
class RequestPreparation:
    backup: dict | None = None
    owner_backup: owner_backups.VerifiedOwnerBackup | None = None
    settings: dict | None = None
    upload: PreparedObject | None = None
    review: dict | None = None
    pc: tuple[dict, bytes, str, dict] | pc_flow.FailedPcRead | None = None
    document: tuple | None = None
    pc_write: bool = False
    personal_template: personal_templates.VerifiedPersonalTemplate | None = None
    template_source: template_registrations.SourceUpload | None = None
    company_document: company_documents.VerifiedDocument | None = None
    recording_chunks: list[dict] | None = None
    role_selection: input_flow.VerifiedRoleSelection | None = None


def verification_context(
    u: UnitOfWork,
    op: str,
    actor: str,
    body: Any,
    path: dict,
    query: dict,
    app: Runtime,
) -> Any:
    """Read and validate database-owned context before remote file work."""
    if op in company_documents.COMMANDS:
        _, source = company_documents.prepare_context(
            u, op, actor, path["company_id"], body
        )
        return source
    if op == "createTemplateRegistration":
        require("source_upload_id" in body and not body["example_upload_ids"])
        return template_registrations.original_upload(
            u, actor, body["source_upload_id"], body["owner"]
        )
    if op == "uploadContent":
        validate_stage(u, actor, path["upload_id"], body)
        return None
    if op == "resolveInput":
        return (
            None
            if body["action"] == "exclude"
            else document.recording_retry_snapshot(u, actor, path["input_id"])
        )
    if op == "replaceInputRoleSelection":
        return input_flow.role_selection_verification_context(u, actor, body, path)
    if op == "putAudioChunk":
        _, old_chunk = transcription.chunk_context(u, actor, body, path)
        return old_chunk is None
    if op == "restoreDocument":
        return document.restore_context(u, actor, body, path)[-1]
    if op == "submitPcResult":
        return pc_flow.read_context(u, actor, body, path, query, app)
    if op in {"requestReview", "approveReport"}:
        return review.file_verification_context(u, actor, body, path, app, op)
    if op == "importBackup":
        return lifecycle.backup_uploads(u, actor, body)
    if op == "importOwnerBackup":
        return owner_backups.backup_uploads(u, actor, body)
    if op in {"createMyTemplate", "createMyTemplateVersion"}:
        if op == "createMyTemplateVersion":
            personal_templates.owned_personal_template(u, actor, path["template_id"])
        personal_templates.check_personal_template_capacity(
            u, actor, len(body["markdown"]) + len(body["docx"])
        )
        return None
    return settings_flow.verification_context(u, op, actor, body)


def verify_request(
    app: Runtime,
    op: str,
    actor: str,
    body: Any,
    context: Any,
) -> RequestPreparation:
    """Perform external file verification without holding a DB transaction."""
    if op in company_documents.COMMANDS:
        return RequestPreparation(
            company_document=company_documents.verify(app, context)
        )
    if op in {"importBackup", "importOwnerBackup"}:
        try:
            if op == "importBackup":
                return RequestPreparation(
                    backup=lifecycle.verify_backup_uploads(app, actor, context)
                )
            return RequestPreparation(owner_backup=owner_backups.verify(app, context))
        except AppError as error:
            if error.status == 422:
                uploads = context if op == "importBackup" else context.files
                with app.engine.begin() as connection:
                    release_staged_uploads(UnitOfWork(connection), app.storage, uploads)
            raise
    if op == "createTemplateRegistration":
        return RequestPreparation(
            template_source=template_registrations.verify_upload(app.storage, context)
        )
    if op == "uploadContent":
        return RequestPreparation(upload=prepare_object(app.storage, body))
    if op == "resolveInput":
        for chunk in context or ():
            verify_snapshot(app.storage, chunk["file_snapshot"])
        return RequestPreparation(recording_chunks=context)
    if op == "replaceInputRoleSelection":
        return RequestPreparation(
            role_selection=input_flow.verify_role_selection(app.storage, context)
        )
    if op == "putAudioChunk":
        return RequestPreparation(
            upload=prepare_object(app.storage, body["file"]) if context else None
        )
    if op == "restoreDocument":
        raw = read_snapshot(app.storage, context)
        return RequestPreparation(
            document=(context, raw, prepare_object(app.storage, raw))
        )
    if op == "submitPcResult":
        return RequestPreparation(pc=pc_flow.perform_read(app, context))
    if op in {"createMyTemplate", "createMyTemplateVersion"}:
        return RequestPreparation(
            personal_template=personal_templates.verify_personal_template(
                app.storage, body["metadata"], body["markdown"], body["docx"]
            )
        )
    if op in {"requestReview", "approveReport"}:
        return RequestPreparation(review=fetch_refs(app.storage, context))
    if op in settings_flow.REMOTE_OPERATIONS:
        return RequestPreparation(
            settings=settings_flow.verify_remote(app, op, actor, body, context)
        )
    require(False, "INVALID_STATE")


def execute_prepared(
    u: UnitOfWork,
    app: Runtime,
    op: str,
    actor: str,
    body: Any,
    path: dict,
    query: dict,
    operation: Callable[..., Any],
    prepared: RequestPreparation,
) -> tuple[bool, Any]:
    """Run operations that need verified external files or PC results."""
    if op in company_documents.COMMANDS:
        require(prepared.company_document is not None)
        return True, operation(
            u,
            actor,
            body,
            path,
            query,
            app,
            operation_id=op,
            verified=prepared.company_document,
        )
    if op == "importBackup":
        return True, lifecycle.import_backup(
            u,
            actor,
            body,
            path,
            query,
            app,
            verified=prepared.backup,
        )
    if op == "importOwnerBackup":
        require(prepared.owner_backup is not None)
        return True, operation(
            u, actor, body, path, query, app, verified=prepared.owner_backup
        )
    if op == "uploadContent":
        require(prepared.upload is not None)
        return True, document.upload_content(
            u, actor, body, path, query, app, prepared=prepared.upload
        )
    if op == "resolveInput":
        return True, operation(
            u, actor, body, path, query, app, verified_chunks=prepared.recording_chunks
        )
    if op == "replaceInputRoleSelection":
        require(prepared.role_selection is not None)
        return True, operation(
            u,
            actor,
            body,
            path,
            query,
            app,
            verified=prepared.role_selection,
        )
    if op == "putAudioChunk":
        return True, transcription.chunk(
            u, actor, body, path, query, app, prepared=prepared.upload
        )
    if op == "downloadFile" and prepared.pc_write:
        return True, operation(
            u, actor, body, path, query, app, verified=prepared.document, pc_write=True
        )
    if op in {"restoreDocument", "downloadFile"}:
        return True, operation(
            u, actor, body, path, query, app, verified=prepared.document
        )
    if op == "submitPcResult":
        return True, pc_flow.result(
            u, actor, body, path, query, app, prepared=prepared.pc
        )
    if op == "createTemplateRegistration":
        return True, operation(
            u, actor, body, path, query, app, verified=prepared.template_source
        )
    if op in {"createMyTemplate", "createMyTemplateVersion"}:
        return True, operation(
            u, actor, body, path, query, app, verified=prepared.personal_template
        )
    if op in {"requestReview", "approveReport"}:
        require(prepared.review is not None)
        return True, operation(
            u, actor, body, path, query, app, verified=prepared.review
        )
    if op in settings_flow.REMOTE_OPERATIONS:
        return True, operation(
            u, actor, body, path, query, app, verified=prepared.settings
        )
    return False, None
