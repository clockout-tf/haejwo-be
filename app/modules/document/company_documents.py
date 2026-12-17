"""Company documents and copies of explicitly shared personal originals."""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from app.core.contracts import dto
from app.core.exceptions import require
from app.modules.auth import (
    authorize_company,
    bump_company_revision,
    check_company_revision,
    team_for_company,
)
from app.modules.classification import (
    ResourceRef,
    authorize_resource_access,
    create_from_source,
    inherit_policy,
)
from app.modules.document.extraction import ExtractedDocument
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.company_grants import readable as company_resource_readable
from app.platform.storage.files import (
    PreparedObject,
    create_ref,
    owned_file_ref,
    prepare_object,
    read_snapshot,
    ref_snapshot,
    source_ref_is_available,
    upload_reservation,
)

if TYPE_CHECKING:
    from app.bootstrap import Runtime

IMPORT = "importCompanyDocument"
COPY = "copyDocumentToCompany"
COMMANDS = {IMPORT, COPY}


@dataclass(frozen=True)
class DocumentSource:
    title: str
    filename: str
    media_type: str
    snapshot: tuple[str, str | None, str | None, str, str, int]
    upload_id: str | None = None
    source_version_id: str | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True)
class VerifiedDocument:
    source: DocumentSource
    data: bytes
    extracted: ExtractedDocument
    prepared: PreparedObject


def _direct_personal_version(document: dict, version: dict, actor: str) -> bool:
    return (
        document["owner_id"] == version["owner_id"] == actor
        and document["source_id"] is None
        and document["external_id"] is None
        and version["source_version_ref"] is None
    )


def copy_to_company_allowed(u: UnitOfWork, document: dict, actor: str) -> bool:
    if document["owner_id"] != actor or not document["latest_version_id"]:
        return False
    version = u.one(
        "document_versions",
        id=document["latest_version_id"],
        document_id=document["id"],
    )
    if not version or not _direct_personal_version(document, version, actor):
        return False
    return source_ref_is_available(u, version["file_ref_id"], actor)


def prepare_context(
    u: UnitOfWork,
    operation: str,
    actor: str,
    company_id: str,
    body: dict,
    *,
    lock=False,
) -> tuple[dict, DocumentSource]:
    company, _ = authorize_company(u, company_id, actor, admin=True, write=lock)
    check_company_revision(company, body["expected_company_revision"])
    if body["org_id"]:
        team_for_company(u, company_id, body["org_id"], lock=lock)
    if operation == IMPORT:
        upload = upload_reservation(u, body["upload_id"], actor, lock=lock)
        require(upload["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
        require(upload["status"] == "staged" and upload["purpose"] == "company_library")
        title = body["title"].strip()
        require(title, "VALIDATION_ERROR", 422)
        return company, DocumentSource(
            title,
            upload["filename"],
            upload["media_type"],
            (
                upload["id"],
                None,
                None,
                upload["staged_object_key"],
                upload["sha256"],
                upload["actual_bytes"],
            ),
            upload_id=upload["id"],
        )
    require(operation == COPY and body["confirm_company_copy"] is True)
    version = u.owner("document_versions", body["source_document_version_id"], actor)
    document = u.owner("documents", version["document_id"], actor)
    authorize_resource_access(u, actor, "document", document["id"], capability="export")
    require(
        _direct_personal_version(document, version, actor),
        "INVALID_STATE",
        409,
        "연결된 외부 제공자 자료의 복사 제한을 확인할 수 없습니다.",
    )
    ref = owned_file_ref(u, version["file_ref_id"], actor)
    return company, DocumentSource(
        document["title"][:200],
        ref["filename"],
        ref["media_type"],
        ref_snapshot(u, ref),
        source_version_id=version["id"],
        expires_at=min(
            ref["expires_at"], version["expires_at"], document["expires_at"]
        ),
    )


def verify(app: "Runtime", source: DocumentSource) -> VerifiedDocument:
    data = read_snapshot(app.storage, source.snapshot)
    extracted = app.adapters.extract(data, source.filename, source.media_type)
    require(extracted.text.strip(), "EXTRACTION_FAILED", 422)
    return VerifiedDocument(source, data, extracted, prepare_object(app.storage, data))


def persist(
    u: UnitOfWork,
    app: "Runtime",
    actor: str,
    company: dict,
    org_id: str | None,
    verified: VerifiedDocument,
) -> dict:
    source = verified.source
    company_id = company["id"]
    reservation = (
        upload_reservation(u, source.upload_id, actor, lock=True)
        if source.upload_id
        else None
    )
    owner = {
        "owner_kind": "company",
        "owner_company_id": company_id,
        "created_by": actor,
    }
    timing = {"expires_at": source.expires_at} if source.expires_at else {}
    document = u.add(
        "documents",
        **owner,
        **timing,
        work_context={"kind": "company", "company_id": company_id, "org_id": org_id},
        title=source.title,
        tracked=False,
    )
    create_from_source(
        u,
        "document",
        document["id"],
        None,
        "company",
        company_id,
        actor,
    )
    version_id = uid()
    ref = create_ref(
        u,
        app.storage,
        actor,
        "source",
        version_id,
        source.filename,
        source.media_type,
        verified.data,
        reservation=reservation,
        prepared=verified.prepared,
        company_id=company_id,
        expires_at=source.expires_at,
    )
    u.add(
        "document_versions",
        id=version_id,
        document_id=document["id"],
        version_no=1,
        **owner,
        **timing,
        file_ref_id=ref["id"],
        source_copy_version_id=source.source_version_id,
        extraction_version=verified.extracted.extraction_version,
        extracted_text=verified.extracted.text,
        extraction_metadata=verified.extracted.metadata(source.media_type),
    )
    if source.source_version_id:
        source_version = u.get("document_versions", source.source_version_id)
        inherit_policy(
            u,
            "document",
            document["id"],
            [ResourceRef("document", source_version["document_id"])],
            updated_by=actor,
        )
    u.change("documents", {"id": document["id"]}, latest_version_id=version_id)
    bump_company_revision(u, company)
    return result(u, company_id, version_id)


def result(u: UnitOfWork, company_id: str, version_id: str) -> dict:
    version = u.one("document_versions", id=version_id, owner_company_id=company_id)
    require(version is not None, "RESOURCE_NOT_FOUND", 404)
    return {
        "document_id": version["document_id"],
        "version_id": version["id"],
        "job_id": None,
    }


def company_document_assets(
    u: UnitOfWork, actor: str, company_id: str, *, is_admin: bool, org_id: str | None
) -> list[dict]:
    items = []
    for row in u.rows("documents", owner_company_id=company_id):
        context = row["work_context"]
        if not is_admin and not company_resource_readable(
            u, company_id, "document", row["id"], actor
        ):
            continue
        if org_id and context["org_id"] != org_id:
            continue
        items.append(
            dto(
                "CompanyAsset",
                row,
                kind="document",
                org_id=context["org_id"],
                version_id=row["latest_version_id"],
            )
        )
    return items
