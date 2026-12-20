"""Registration draft state, original ownership, and immutable versions."""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from app.core.contracts import SCHEMAS, digest, dto, page, validate
from app.core.exceptions import AppError, require
from app.modules.auth import authorize_company, company_authorization_revision
from app.modules.report import flow_body
from app.modules.report.bound_document import bind
from app.modules.report.calculation_validation import check_examples
from app.modules.report.flow_pdf import render
from app.modules.workflow import invalidate_job, live_job, register_job, success
from app.platform.database.store import UnitOfWork, uid
from app.platform.storage.files import (
    ObjectStorage,
    PreparedObject,
    create_ref,
    file_ref_by_id,
    lock_object,
    prepare_object,
    read_snapshot,
    ref_snapshot,
    sha,
    upload_reservation,
)
from app.use_cases import template_candidate

if TYPE_CHECKING:
    from app.bootstrap import Runtime

ANALYZE = "analyze_template_registration"
VALIDATE = "validate_template_registration"


@dataclass(frozen=True)
class SourceUpload:
    reservation: dict
    data: bytes
    prepared: PreparedObject


@dataclass(frozen=True)
class OriginalFile:
    snapshot: tuple[str, str, str, str, str, int]
    filename: str
    media_type: str

    @property
    def sha256(self) -> str:
        return self.snapshot[4]

    @property
    def size(self) -> int:
        return self.snapshot[5]


def original_upload(
    u: UnitOfWork, actor: str, upload_id: str, owner: dict, *, lock=False
) -> dict:
    row = upload_reservation(u, upload_id, actor, lock=lock)
    require(_owner(row) == owner, "RESOURCE_NOT_FOUND", 404)
    require(
        row["purpose"] == "template_registration"
        and row["status"] == "staged"
        and row["staged_object_key"]
        and row["sha256"]
        and row["actual_bytes"],
        "INVALID_STATE",
    )
    return row


def verify_upload(storage: ObjectStorage, reservation: dict) -> SourceUpload:
    data = storage.read(reservation["staged_object_key"])
    require(
        len(data) == reservation["actual_bytes"] and sha(data) == reservation["sha256"],
        "INVALID_CONTENT",
        422,
    )
    require(len(data) <= template_candidate.MAX_SOURCE_BYTES, "FILE_SIZE_LIMIT", 413)
    return SourceUpload(reservation, data, prepare_object(storage, data))


def _owner(row: dict) -> dict:
    if row["owner_company_id"]:
        return {"kind": "company", "company_id": row["owner_company_id"]}
    return {"kind": "user", "user_id": row["owner_id"]}


def _read_draft(u: UnitOfWork, actor: str, registration_id: str, *, lock=False) -> dict:
    row = u.get("template_registration_drafts", registration_id)
    if company_id := row["owner_company_id"]:
        authorize_company(u, company_id, actor, admin=True, write=lock)
        return u.get("template_registration_drafts", registration_id, lock=lock)
    return u.owner("template_registration_drafts", registration_id, actor, lock=lock)


def _recent_job(u: UnitOfWork, row: dict) -> dict | None:
    candidates = (
        job
        for job in u.rows(
            "jobs",
            owner_id=row["owner_id"],
            owner_company_id=row["owner_company_id"],
            target_id=row["id"],
        )
        if job["kind"] in {ANALYZE, VALIDATE}
    )
    return max(candidates, key=lambda job: (job["created_at"], job["id"]), default=None)


def _source_requirements(row: dict) -> dict:
    return (row["validation_result"] or {}).get("source_requirements", {})


def _effective_issues(row: dict) -> list[dict]:
    issues = row["issues"]
    requirements = _source_requirements(row)
    if not requirements or not row["candidate_definition"]:
        return issues
    if not template_candidate.nested_tables_reconstructed(
        row["candidate_definition"], requirements
    ):
        return issues
    return [
        {
            **issue,
            "blocking": False,
            "message": "중첩 표의 머리글을 별도 표에서 찾았습니다. 미리보기에서 내용을 확인하세요.",
        }
        if issue["code"] == template_candidate.NESTED_TABLE
        else issue
        for issue in issues
    ]


def registration_dto(u: UnitOfWork, row: dict) -> dict:
    job = _recent_job(u, row)
    return dto(
        "Registration",
        row,
        owner=_owner(row),
        candidate=row["candidate_definition"],
        job_id=job["id"] if job else None,
        issues=_effective_issues(row),
        preview_file_ref_ids=(row["validation_result"] or {}).get(
            "preview_file_ref_ids", []
        ),
    )


def registration(u: UnitOfWork, actor: str, registration_id: str) -> dict:
    return registration_dto(u, _read_draft(u, actor, registration_id))


def list_registrations(u: UnitOfWork, actor: str, query: dict) -> dict:
    company_id = query.get("company_id")
    owner_kind = query.get("owner_kind", "user")
    if owner_kind == "company" and company_id:
        authorize_company(u, company_id, actor, admin=True)
        scope = {"owner_company_id": company_id}
    else:
        require(owner_kind == "user" and not company_id, "RESOURCE_NOT_FOUND", 404)
        scope = {"owner_id": actor}
    rows = sorted(
        u.rows("template_registration_drafts", **scope),
        key=lambda row: (row["created_at"], row["id"]),
        reverse=True,
    )
    return page([registration_dto(u, row) for row in rows], query)


def _queue(u: UnitOfWork, actor: str, row: dict, kind: str, status: str) -> dict:
    version = row["revision"] + 1
    u.change(
        "template_registration_drafts",
        {"id": row["id"]},
        status=status,
        revision=version,
        failed_stage=None,
    )
    register_job(
        u,
        kind,
        row["id"],
        actor,
        input_ref={"registration_revision": version},
        effect_key=f"{kind}:{row['id']}:{version}",
        registration_company_id=row["owner_company_id"],
    )
    return registration(u, actor, row["id"])


def create(
    u: UnitOfWork, app: "Runtime", actor: str, body: dict, verified: SourceUpload
) -> dict:
    require(not body["example_upload_ids"] and "source_upload_id" in body)
    require(body["title"].strip(), "INVALID_CONTENT", 422)
    uploaded = original_upload(
        u, actor, body["source_upload_id"], body["owner"], lock=True
    )
    if previous := body["previous_template_id"]:
        row = _owned_template(u, previous, uploaded, lock=True)
        require(row["schema"].get("definition_format") == "flow_v2")
    require(
        uploaded["sha256"] == verified.reservation["sha256"]
        and uploaded["staged_object_key"] == verified.reservation["staged_object_key"],
        "REVISION_CONFLICT",
    )
    registration_id = uid()
    original = create_ref(
        u,
        app.storage,
        actor,
        "report_template",
        registration_id,
        uploaded["filename"],
        uploaded["media_type"],
        verified.data,
        reservation=uploaded,
        prepared=verified.prepared,
        company_id=uploaded["owner_company_id"],
    )
    return _create_source_draft(
        u,
        actor,
        original,
        body["title"].strip(),
        "upload",
        body["previous_template_id"],
    )


def _create_source_draft(
    u: UnitOfWork,
    actor: str,
    original: dict,
    title: str,
    source_kind: str,
    previous_template_id: str | None = None,
) -> dict:
    row = u.add(
        "template_registration_drafts",
        id=original["resource_id"],
        owner_kind=original["owner_kind"],
        owner_id=original["owner_id"],
        owner_company_id=original["owner_company_id"],
        created_by=actor,
        title=title,
        source_kind=source_kind,
        source_ref_id=original["id"],
        previous_template_id=previous_template_id,
        example_ref_ids=[],
        questions=[],
        answers={},
        issues=[],
        status="draft",
        revision=1,
        expires_at=original["expires_at"],
    )
    return _queue(u, actor, row, ANALYZE, "analyzing")


def fork_original(
    u: UnitOfWork,
    app: "Runtime",
    actor: str,
    company_id: str | None,
    title: str,
    content: bytes,
    expires_at: datetime,
) -> dict:
    original = create_ref(
        u,
        app.storage,
        actor,
        "report_template",
        uid(),
        "structure.docx",
        template_candidate.DOCX,
        content,
        company_id=company_id,
        expires_at=expires_at,
    )
    return _create_source_draft(u, actor, original, title, "revision_fork")


def _check_revision(row: dict, expected: int) -> None:
    require(row["revision"] == expected, "REVISION_CONFLICT")


def _source_snapshot(u: UnitOfWork, row: dict) -> OriginalFile:
    require(row["source_ref_id"], "RESOURCE_NOT_FOUND", 404)
    ref = file_ref_by_id(u, row["source_ref_id"])
    require(
        ref["kind"] == "report_template" and _owner(ref) == _owner(row),
        "RESOURCE_NOT_FOUND",
        404,
    )
    return OriginalFile(ref_snapshot(u, ref), ref["filename"], ref["media_type"])


def _candidate_digest(candidate: dict, answers: dict, original_sha: str) -> str:
    return digest(
        {
            "candidate": candidate,
            "answers": answers,
            "original_sha256": original_sha,
            "analysis_schema": 1,
        }
    )


def update(u: UnitOfWork, actor: str, registration_id: str, body: dict) -> dict:
    row = _read_draft(u, actor, registration_id, lock=True)
    _check_revision(row, body["expected_revision"])
    require(
        row["status"] in {"needs_confirmation", "ready"}
        or (row["status"] == "validating" and _invalidate_stale_job(u, row))
    )
    candidate = body["candidate"]
    answers = body["answers"]
    require(
        candidate is not None and candidate["owner"] == _owner(row),
        "INVALID_CONTENT",
        422,
    )
    require(
        candidate["template_key"] == row["candidate_definition"]["template_key"]
        and candidate["catalog_visibility"] == "template_only",
        "INVALID_CONTENT",
        422,
    )
    questions = template_candidate.confirmation_questions(candidate)
    require(
        answers.keys() <= {question["id"] for question in questions},
        "INVALID_CONTENT",
        422,
    )
    original = _source_snapshot(u, row)
    u.change(
        "template_registration_drafts",
        {"id": registration_id},
        candidate_definition=candidate,
        answers=answers,
        questions=questions,
        candidate_digest=_candidate_digest(candidate, answers, original.sha256),
        status="needs_confirmation",
        revision=row["revision"] + 1,
        validated_digest=None,
        validated_authz_revision=None,
        validation_result={"source_requirements": _source_requirements(row)},
    )
    return registration(u, actor, registration_id)


def _invalidate_stale_job(u: UnitOfWork, row: dict) -> bool:
    company_id = row["owner_company_id"]
    job = _recent_job(u, row) if company_id else None
    if job and job["authz_revision"] != company_authorization_revision(u, company_id):
        invalidate_job(u, job)
        return True
    return False


def repeat_analysis(
    u: UnitOfWork, actor: str, registration_id: str, body: dict
) -> dict:
    row = _read_draft(u, actor, registration_id, lock=True)
    _check_revision(row, body["expected_revision"])
    require(
        row["status"] in {"failed", "needs_confirmation"}
        or (row["status"] == "analyzing" and _invalidate_stale_job(u, row))
    )
    _source_snapshot(u, row)
    u.change(
        "template_registration_drafts",
        {"id": registration_id},
        candidate_definition=None,
        candidate_digest=None,
        validated_digest=None,
        validated_authz_revision=None,
        validation_result=None,
        answers={},
        issues=[],
    )
    return _queue(u, actor, row, ANALYZE, "analyzing")


def request_validation(
    u: UnitOfWork, actor: str, registration_id: str, body: dict
) -> dict:
    row = _read_draft(u, actor, registration_id, lock=True)
    _check_revision(row, body["expected_revision"])
    require(
        row["status"] == "needs_confirmation"
        and row["candidate_digest"] == body["candidate_digest"],
        "REVISION_CONFLICT",
    )
    for question in template_candidate.confirmation_questions(
        row["candidate_definition"]
    ):
        answer = row["answers"].get(question["id"], "").strip()
        if question["required"]:
            require(
                answer and (not question["options"] or answer in question["options"]),
                "INVALID_CONTENT",
                422,
            )
        if answer == template_candidate.CALCULATED_VALUE:
            require(
                row["candidate_definition"]["calculation_plan"]["mode"]
                == "declarative",
                "INVALID_CONTENT",
                422,
                "비율을 계산하려면 입력 자료, 분자와 분모를 정한 제한 계산 규칙을 제공해야 합니다.",
            )
    require(
        not any(issue["blocking"] for issue in _effective_issues(row)),
        "INVALID_CONTENT",
        422,
    )
    return _queue(u, actor, row, VALIDATE, "validating")


def cancel(u: UnitOfWork, actor: str, registration_id: str, body: dict) -> dict:
    row = _read_draft(u, actor, registration_id, lock=True)
    _check_revision(row, body["expected_revision"])
    require(row["status"] not in {"active", "cancelled"})
    if job := _recent_job(u, row):
        invalidate_job(u, job)
    u.change(
        "template_registration_drafts",
        {"id": registration_id},
        status="cancelled",
        revision=row["revision"] + 1,
        validated_digest=None,
        validated_authz_revision=None,
        validation_result=None,
    )
    return registration(u, actor, registration_id)


def template_summary(row: dict) -> dict:
    definition = row["schema"]
    return dto(
        "TemplateVersionSummary",
        row,
        definition_format=definition["definition_format"],
        title=definition["title"],
        owner=definition["owner"],
        catalog_visibility=definition["catalog_visibility"],
        definition_digest=digest(definition),
    )


def _owned_template(
    u: UnitOfWork, template_id: str, owner: dict, *, lock=False
) -> dict:
    row = u.one(
        "report_templates",
        id=template_id,
        owner_id=owner["owner_id"],
        owner_company_id=owner["owner_company_id"],
        lock=lock,
    )
    require(row is not None, "RESOURCE_NOT_FOUND", 404)
    return row


def activated_template(
    u: UnitOfWork, actor: str, registration_id: str, template_id: str
) -> dict:
    row = _read_draft(u, actor, registration_id)
    require(row["active_template_id"] == template_id, "REVISION_CONFLICT")
    return template_summary(_owned_template(u, template_id, row))


def company_template(u: UnitOfWork, company_id: str, template_id: str) -> dict:
    return template_summary(
        _owned_template(
            u, template_id, {"owner_company_id": company_id, "owner_id": None}
        )
    )


def set_company_template_enabled(
    u: UnitOfWork, company_id: str, template_id: str, body: dict
) -> dict:
    scope = {"owner_company_id": company_id, "owner_id": None}
    template = _owned_template(u, template_id, scope, lock=True)
    require(
        digest(template["schema"]) == body["expected_definition_digest"],
        "REVISION_CONFLICT",
    )
    if body["enabled"]:
        source = u.one(
            "report_template_assets", template_id=template_id, asset_role="source"
        )
        require(source and source["file_ref_id"], "RESOURCE_NOT_FOUND", 404)
        ref = file_ref_by_id(u, source["file_ref_id"])
        require(
            ref["owner_company_id"] == company_id and ref["resource_id"] == template_id,
            "RESOURCE_NOT_FOUND",
            404,
        )
        require(ref_snapshot(u, ref)[4] == source["sha256"], "REVISION_CONFLICT")
    u.change("report_templates", {"id": template_id}, enabled=body["enabled"])
    return company_template(u, company_id, template_id)


def activate(u: UnitOfWork, actor: str, registration_id: str, body: dict) -> dict:
    row = _read_draft(u, actor, registration_id, lock=True)
    _check_revision(row, body["expected_revision"])
    require(
        row["status"] == "ready"
        and row["validated_digest"] == body["validated_digest"],
        "REVISION_CONFLICT",
    )
    if company_id := row["owner_company_id"]:
        require(
            row["validated_authz_revision"]
            == company_authorization_revision(u, company_id),
            "REVISION_CONFLICT",
        )
    original = _source_snapshot(u, row)
    candidate = row["candidate_definition"]
    require(
        row["candidate_digest"]
        == _candidate_digest(candidate, row["answers"], original.sha256)
        and row["validation_result"]["original_sha256"] == original.sha256,
        "REVISION_CONFLICT",
    )
    key = candidate["template_key"]
    version = 1
    if previous := row["previous_template_id"]:
        base = _owned_template(u, previous, row)
        key = base["template_key"]
        owner_scope = (
            f"company-template:{row['owner_company_id']}:{key}"
            if row["owner_company_id"]
            else f"personal-template:{row['owner_id']}:{key}"
        )
        lock_object(u, owner_scope)
        base = _owned_template(u, previous, row, lock=True)
        version = (
            max(
                item["version"]
                for item in u.rows(
                    "report_templates",
                    owner_id=row["owner_id"],
                    owner_company_id=row["owner_company_id"],
                    template_key=key,
                )
            )
            + 1
        )
        candidate = {
            **candidate,
            "template_key": key,
            "source_definition_digest": digest(base["schema"]),
        }
    template = u.add(
        "report_templates",
        owner_id=row["owner_id"],
        owner_company_id=row["owner_company_id"],
        source_template_id=previous,
        template_key=key,
        version=version,
        schema=candidate,
        enabled=True,
    )
    u.change("file_refs", {"id": row["source_ref_id"]}, resource_id=template["id"])
    u.add(
        "report_template_assets",
        template_id=template["id"],
        asset_role="source",
        asset_key="original",
        object_key=None,
        file_ref_id=row["source_ref_id"],
        filename=original.filename,
        media_type=original.media_type,
        sha256=original.sha256,
        size_bytes=original.size,
    )
    u.change(
        "template_registration_drafts",
        {"id": registration_id},
        active_template_id=template["id"],
        status="active",
        revision=row["revision"] + 1,
    )
    return template_summary(template)


def _work_row(u: UnitOfWork, job: dict, expected_status: str, *, lock=False) -> dict:
    live_job(u, job)
    row = _read_draft(
        u, job["actor_user_id"] or job["owner_id"], job["target_id"], lock=lock
    )
    require(
        _owner(row) == _owner(job)
        and row["status"] == expected_status
        and row["revision"] == job["input_ref"]["registration_revision"],
        "REVISION_CONFLICT",
    )
    return row


def execute(runtime: "Runtime", job: dict) -> None:
    """Read/parse/render outside the transaction, then recheck the lease and draft."""
    analysis = job["kind"] == ANALYZE
    expected = "analyzing" if analysis else "validating"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        row = _work_row(u, job, expected)
        original = _source_snapshot(u, row)

    try:
        content = read_snapshot(runtime.storage, original.snapshot)
        if analysis:
            changes = _analyze(row, content, original.media_type, original.sha256)
            rendered = None
        else:
            changes, rendered = _validate(runtime, row, original.sha256)
    except AppError as error:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            _work_row(u, job, expected, lock=True)
            u.change(
                "template_registration_drafts",
                {"id": row["id"]},
                status="failed" if analysis else "needs_confirmation",
                revision=row["revision"] + 1,
                failed_stage=expected,
                issues=(
                    [
                        issue
                        for issue in row["issues"]
                        if issue["code"] != error.info["code"]
                    ]
                    if not analysis
                    else []
                )
                + [
                    {
                        "code": error.info["code"],
                        "field_id": None,
                        "message": error.info["message"],
                        "blocking": False,
                    }
                ],
            )
        raise

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = _work_row(u, job, expected, lock=True)
        require(_source_snapshot(u, current) == original, "REVISION_CONFLICT")
        if rendered:
            bytes_, prepared = rendered
            ref = create_ref(
                u,
                runtime.storage,
                job["actor_user_id"] or row["owner_id"],
                "template_preview",
                row["id"],
                "preview.pdf",
                "application/pdf",
                bytes_,
                prepared=prepared,
                company_id=row["owner_company_id"],
            )
            changes["validation_result"]["preview_file_ref_ids"] = [ref["id"]]
            changes["validated_authz_revision"] = job["authz_revision"]
        u.change(
            "template_registration_drafts",
            {"id": row["id"]},
            revision=row["revision"] + 1,
            **changes,
        )
        success(u, job, row["id"])


def _analyze(row: dict, content: bytes, media: str, original_sha: str) -> dict:
    extracted = template_candidate.extract_original(content, media)
    candidate, issues = template_candidate.build_from_extraction(row, extracted)
    return {
        "status": "needs_confirmation",
        "candidate_definition": candidate,
        "questions": template_candidate.confirmation_questions(candidate),
        "answers": {},
        "issues": issues,
        "validation_result": {
            "source_requirements": template_candidate.reconstruction_requirements(
                extracted, candidate
            ),
        },
        "candidate_digest": _candidate_digest(candidate, {}, original_sha),
    }


def _validate(runtime: "Runtime", row: dict, original_sha: str) -> tuple[dict, tuple]:
    candidate = row["candidate_definition"]
    validate(SCHEMAS["TemplateDefinition"], candidate)
    require(
        candidate["calculation_plan"]["mode"] in {"none", "declarative"},
        "INVALID_CONTENT",
        422,
        "이 등록 경로에서는 계산 규칙 검증이 아직 지원되지 않습니다.",
    )
    require(
        row["candidate_digest"]
        == _candidate_digest(candidate, row["answers"], original_sha),
        "REVISION_CONFLICT",
    )
    body = template_candidate.sample_body(candidate)
    cases = ["blank_preview"]
    if candidate["calculation_plan"]["mode"] == "declarative":
        calculated, case_names = check_examples(candidate)
        body["data"].update(facts=calculated.facts, provenance=calculated.provenance)
        cases.extend(case_names)
    flow_body.validate_body(body, candidate)
    document = bind(
        candidate, body, revision_id=row["id"], template_id=row["id"], editable=False
    )
    preview = render(runtime.renderer, candidate["title"], document)
    proof = {
        "original_sha256": original_sha,
        "preview_sha256": sha(preview),
        "document_digest": document["document_digest"],
        "renderer": "reportlab_flow_v1",
        "cases": cases,
        "source_requirements": _source_requirements(row),
    }
    validated = digest({**proof, "candidate_digest": row["candidate_digest"]})
    return (
        {"status": "ready", "validation_result": proof, "validated_digest": validated},
        (preview, prepare_object(runtime.storage, preview)),
    )
