"""Restore signed v3 backups within their original live ownership scope."""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from app.core.contracts import digest
from app.core.exceptions import AppError, require
from app.modules import report, workflow
from app.modules.auth import authorize_company
from app.modules.lifecycle.signing import ManifestSigner
from app.modules.settings import public_template_schema, template_by_id
from app.platform.database.maintenance import record_minimum_audit
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import settle_reservation, sha, upload_reservation

if TYPE_CHECKING:
    from app.bootstrap import Runtime


@dataclass(frozen=True)
class BackupUploads:
    owner_id: str | None
    company_id: str | None
    json_file: dict
    manifest: dict
    pdf: dict | None

    @property
    def files(self) -> tuple[dict, ...]:
        return (
            (self.json_file, self.manifest, self.pdf)
            if self.pdf
            else (self.json_file, self.manifest)
        )


@dataclass(frozen=True)
class VerifiedOwnerBackup:
    uploads: BackupUploads
    payload: dict
    manifest: dict


def _authorize(
    u: UnitOfWork, actor: str, owner: dict, *, lock: bool = False
) -> tuple[str | None, str | None]:
    if owner["kind"] == "company":
        company_id = owner["company_id"]
        authorize_company(u, company_id, actor, admin=True, write=lock)
        return None, company_id
    require(owner == {"kind": "user", "user_id": actor}, "RESOURCE_NOT_FOUND", 404)
    return actor, None


def backup_uploads(
    u: UnitOfWork, actor: str, body: dict, *, lock: bool = False
) -> BackupUploads:
    owner_id, company_id = _authorize(u, actor, body["owner"], lock=lock)
    pdf_id = body["pdf_upload_id"]
    require(company_id is None or pdf_id is not None, "INVALID_CONTENT", 422)
    batch = BackupUploads(
        owner_id,
        company_id,
        upload_reservation(u, body["json_upload_id"], actor, lock=lock),
        upload_reservation(u, body["manifest_upload_id"], actor, lock=lock),
        upload_reservation(u, pdf_id, actor, lock=lock) if pdf_id is not None else None,
    )
    require(
        {row["owner_company_id"] for row in batch.files} == {company_id}
        and {row["owner_id"] for row in batch.files} == {owner_id},
        "RESOURCE_NOT_FOUND",
        404,
    )
    require(
        len({row["id"] for row in batch.files}) == len(batch.files)
        and all(
            row["purpose"] == "backup"
            and row["status"] == "staged"
            and row["staged_object_key"]
            and row["sha256"]
            for row in batch.files
        ),
        "INVALID_CONTENT",
        422,
    )
    return batch


def verify(runtime: "Runtime", uploads: BackupUploads) -> VerifiedOwnerBackup:
    try:
        data = [runtime.storage.read(row["staged_object_key"]) for row in uploads.files]
        require(
            all(
                len(raw) == row["declared_bytes"] == row["actual_bytes"]
                and sha(raw) == row["sha256"]
                for row, raw in zip(uploads.files, data)
            ),
            "INVALID_CONTENT",
            422,
        )
        json_raw, manifest_raw = data[:2]
        pdf_raw = data[2] if uploads.pdf else None
        envelope = json.loads(manifest_raw)
        payload = json.loads(json_raw)
        signature, manifest = envelope["signature"], envelope["manifest"]
        require(
            isinstance(signature, str)
            and isinstance(manifest, dict)
            and isinstance(payload, dict)
            and ManifestSigner(runtime.config).verify(manifest, signature),
            "INVALID_CONTENT",
            422,
        )
        require(
            manifest.get("owner_id") == uploads.owner_id
            and manifest.get("owner_company_id") == uploads.company_id,
            "RESOURCE_NOT_FOUND",
            404,
        )
        require(
            manifest["revision_id"] == payload["revision_id"]
            and manifest["template_id"] == payload["template_id"]
            and manifest["json_sha256"] == sha(json_raw)
            and manifest["pdf_sha256"]
            == (sha(pdf_raw) if pdf_raw is not None else None)
            and (pdf_raw is None or pdf_raw.startswith(b"%PDF-")),
            "INVALID_CONTENT",
            422,
        )
    except FileNotFoundError, KeyError, TypeError, ValueError, AttributeError:
        raise AppError("INVALID_CONTENT", 422) from None
    return VerifiedOwnerBackup(uploads, payload, manifest)


def _restore_version(
    u: UnitOfWork, actor: str, body: dict, verified: VerifiedOwnerBackup
) -> str:
    data, manifest, uploads = verified.payload, verified.manifest, verified.uploads
    parent = report.report_by_id(u, data["report_id"], lock=True)
    require(
        parent["owner_id"] == uploads.owner_id
        and parent["owner_company_id"] == uploads.company_id,
        "RESOURCE_NOT_FOUND",
        404,
    )
    original = report.revision_by_id(u, data["revision_id"])
    require(
        original["report_id"] == parent["id"]
        and original["workflow_id"] == parent["workflow_id"]
        and original["owner_id"] == uploads.owner_id
        and original["owner_company_id"] == uploads.company_id,
        "RESOURCE_NOT_FOUND",
        404,
    )
    require(
        original["template_id"] == data["template_id"]
        and original["title"] == data["title"]
        and original["body"] == data["body"]
        and original["source_refs"] == data["source_refs"],
        "INVALID_CONTENT",
        422,
    )
    require(
        manifest.get("body_format")
        == original["body"].get("body_format", "legacy_sections"),
        "INVALID_CONTENT",
        422,
    )
    template = template_by_id(u, original["template_id"], actor)
    require(
        digest(public_template_schema(template["schema"]))
        == manifest["template_definition_digest"],
        "INVALID_CONTENT",
        422,
    )
    expires_at = original["expires_at"]
    if signed_expiration := manifest.get("expires_at"):
        expires_at = min(expires_at, datetime.fromisoformat(signed_expiration))
    require(expires_at > u.timestamp, "RESOURCE_NOT_FOUND", 404)
    if body["conflict_choice"] == "keep_existing":
        return parent["latest_revision_id"]
    require(not report.has_active_edit_session(u, parent["id"]), "INVALID_STATE")
    source_run = workflow.run_by_id(u, original["run_id"])
    require(
        source_run["workflow_id"] == parent["workflow_id"]
        and source_run["owner_id"] == uploads.owner_id
        and source_run["owner_company_id"] == uploads.company_id
        and source_run["template_id"] == original["template_id"],
        "INVALID_CONTENT",
        422,
    )
    latest = report.revision_by_id(u, parent["latest_revision_id"])
    if latest["run_id"] != source_run["id"]:
        latest_run = workflow.run_by_id(u, latest["run_id"])
        require(
            latest_run["status"] in {"approved", "finalized", "ended", "blocked"},
            "ACTIVE_SLOT_BUSY",
        )
    run = workflow.run_for_backup_restore(u, source_run, actor, expires_at)
    config = {
        "recipients": [],
        "attachment_ref_ids": [],
        "output_source_ids": [],
        "output_format": "pdf",
    }
    revision = report.new_revision(
        u,
        parent,
        run,
        original["body"],
        original["title"],
        config,
        original["source_refs"],
        restored=original["id"],
        expires_at=expires_at,
    )
    return revision["id"]


def import_backup(
    u: UnitOfWork,
    actor: str,
    body: dict,
    _path: dict,
    _query: dict,
    _app: "Runtime",
    *,
    verified: VerifiedOwnerBackup,
) -> dict:
    require(
        backup_uploads(u, actor, body, lock=True) == verified.uploads,
        "REVISION_CONFLICT",
    )
    revision_id = _restore_version(u, actor, body, verified)
    for row in verified.uploads.files:
        settle_reservation(u, row, "released")
    record_minimum_audit(u, "owner_backup_restore", "succeeded")
    return {
        "revision_id": revision_id,
        "job_id": None,
        "restored": body["conflict_choice"] == "use_imported",
    }


def replay(u: UnitOfWork, actor: str, body: dict, result: dict) -> dict:
    owner_id, company_id = _authorize(u, actor, body["owner"])
    revision = report.revision_by_id(u, result["revision_id"])
    require(
        revision["owner_id"] == owner_id and revision["owner_company_id"] == company_id,
        "RESOURCE_NOT_FOUND",
        404,
    )
    return result


OPERATIONS = {"importOwnerBackup": import_backup}
