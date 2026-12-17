"""Freeze inputs and register generation in the same run transaction."""

from pathlib import PurePath

from app.bootstrap import Runtime
from app.core.exceptions import require
from app.modules import document, review, settings, transcription, workflow
from app.modules.classification import authorize_resource_access
from app.modules.document import STRUCTURED_MEDIA
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import file_access


def input_ready(run: dict, inputs: list[dict]) -> bool:
    if not run["input_selection_closed_at"] or not run["selection_finalized_at"]:
        return False
    selected = [item for item in inputs if item["status"] != "excluded"]
    if not selected or any(item["status"] != "valid" for item in selected):
        return False
    kinds = {
        {"pc": "automatic", "drive": "automatic", "company_library": "direct"}.get(
            item["source_kind"], item["source_kind"]
        )
        for item in selected
    }
    return set(run["settings_snapshot"].get("input_modes") or ["direct"]) <= kinds


def _require_company_run_resumed(run: dict) -> None:
    require(
        not (
            run["owner_company_id"]
            and run["status"] == "blocked"
            and run["blocked_stage"] == "assignee_unavailable"
        ),
        "INVALID_STATE",
    )


def run_dto(u: UnitOfWork, run: dict, *, actor: str | None = None) -> dict:
    assignee = run.get("assignee_user_id") or run["owner_id"]
    roles = None
    if actor is not None and actor == assignee and run["template_id"]:
        template = u.one("report_templates", id=run["template_id"])
        if template and template["schema"].get("definition_format") == "flow_v2":
            plan = template["schema"].get("calculation_plan") or {}
            if plan.get("mode") in {"declarative", "domain"}:
                roles = plan.get("input_roles", [])
    return workflow.run_dto(
        u,
        run,
        input_ready=input_ready(run, document.inputs_for_run(u, run["id"])),
        calculation_input_roles=roles,
    )


def try_generation(u: UnitOfWork, run_id: str, app: Runtime) -> None:
    run = workflow.run_by_id(u, run_id, lock=True)
    if (
        run["status"] not in {"collecting", "blocked"}
        or run["blocked_stage"] == "assignee_unavailable"
        or run["generation_input_snapshot"] is not None
    ):
        return
    all_inputs = document.inputs_for_run(u, run_id)
    if not input_ready(run, all_inputs):
        return
    inputs = [item for item in all_inputs if item["status"] == "valid"]
    template = settings.template_by_id(
        u, run["template_id"], run["owner_id"], company_id=run["owner_company_id"]
    )
    if not settings.new_template_allowed(template, enforce_catalog=True):
        workflow.block_job_run(u, run_id, "generation")
        return
    for item in inputs:
        if item["document_version_id"]:
            version = document.version_by_id(u, item["document_version_id"])
            authorize_resource_access(
                u,
                run["assignee_user_id"] or run["owner_id"],
                "document",
                version["document_id"],
                capability="external_process",
            )
        else:
            authorize_resource_access(
                u,
                run["assignee_user_id"] or run["owner_id"],
                "transcript",
                item["transcript_id"],
                capability="external_process",
            )
    frozen = [
        document.freeze_input_version(u, item)
        if item["document_version_id"]
        else transcription.freeze_input_transcript(u, item)
        for item in inputs
    ]
    if run["owner_company_id"]:
        for item in inputs:
            if item["document_version_id"]:
                _company_version(
                    u, run, item["document_version_id"], run["assignee_user_id"]
                )
            else:
                transcript = transcription.transcript_by_id(u, item["transcript_id"])
                rec = transcription.recording_access(
                    u, transcript["recording_id"], run["assignee_user_id"]
                )
                require(
                    rec["run_id"] == run_id
                    and transcript["ownership_company_id"] == run["owner_company_id"],
                    "RESOURCE_NOT_FOUND",
                    404,
                )
    workflow.register_frozen_generation(u, run, inputs, template, frozen, app)


def finalize_collection(
    u: UnitOfWork, run: dict, app: Runtime, ignore_job: str | None = None
) -> None:
    if document.finalize_collection(u, run, app, ignore_job):
        try_generation(u, run["id"], app)


def close_selection(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    run = workflow.run_access(u, p["run_id"], a, True)
    _require_company_run_resumed(run)
    plan = _plan(u, run)
    if plan["mode"] in {"declarative", "domain"}:
        present = {
            item["role_id"]
            for item in document.inputs_for_run(u, run["id"])
            if item["status"] != "excluded"
        }
        require(
            {role["id"] for role in plan["input_roles"] if role["required"]} <= present,
            "INVALID_CONTENT",
            422,
            "계산에 필요한 자료 역할을 선택하세요.",
        )
    run_id = document.close_selection(u, a, b, p, q, app)
    try_generation(u, run_id, app)
    return run_dto(u, workflow.run_by_id(u, run_id), actor=a)


def resolve_input(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    result, run_id = document.resolve_input(u, a, b, p, q, app)
    if run_id:
        try_generation(u, run_id, app)
    return result


def select_input(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    run = workflow.run_access(u, p["run_id"], a, True)
    if run["owner_company_id"]:
        if b["source_kind"] == "company_library":
            return _select_company_library(u, run, a, b, app)
        require(
            b["source_kind"] == "direct" and "role_id" not in b, "INVALID_CONTENT", 422
        )
        return document.select_input(u, a, b, p, q, app)
    require(b["source_kind"] != "company_library", "RESOURCE_NOT_FOUND", 404)
    plan = _plan(u, run)
    if plan["mode"] in {"declarative", "domain"}:
        require(
            b["source_kind"] == "direct" and b.get("role_id"), "INVALID_CONTENT", 422
        )
        role = next(
            (role for role in plan["input_roles"] if role["id"] == b["role_id"]), None
        )
        fmt = PurePath(b["client_filename"]).suffix.casefold().removeprefix(".")
        require(
            role and fmt in STRUCTURED_MEDIA and fmt in role["formats"],
            "UNSUPPORTED_FORMAT",
            422,
        )
        require(
            not any(
                item["role_id"] == role["id"] and item["status"] != "excluded"
                for item in document.inputs_for_run(u, run["id"])
            ),
            "INVALID_CONTENT",
            422,
            "같은 자료 역할은 한 번만 선택할 수 있습니다.",
        )
    else:
        require("role_id" not in b)
    recording = None
    if b["source_kind"] == "recording":
        recording = transcription.recording_for_owner(u, b["recording_id"], a)
    return document.select_input(u, a, b, p, q, app, recording=recording)


def _company_version(u: UnitOfWork, run: dict, version_id: str, actor: str) -> dict:
    version = u.one(
        "document_versions", id=version_id, owner_company_id=run["owner_company_id"]
    )
    require(version and version["file_ref_id"], "RESOURCE_NOT_FOUND", 404)
    ref = file_access(u, actor, version["file_ref_id"])
    require(
        ref["owner_company_id"] == run["owner_company_id"], "RESOURCE_NOT_FOUND", 404
    )
    return version


def _select_company_library(
    u: UnitOfWork, run: dict, actor: str, body: dict, app: Runtime
) -> dict:
    _require_company_run_resumed(run)
    require(
        run["generation_input_snapshot"] is None
        and run["status"] in {"collecting", "blocked"}
    )
    require(
        body["source_kind"] == "company_library" and "role_id" not in body,
        "INVALID_CONTENT",
        422,
    )
    version = _company_version(u, run, body["company_document_version_id"], actor)
    selected = [
        item
        for item in document.inputs_for_run(u, run["id"])
        if item["status"] != "excluded"
    ]
    require(len(selected) < 20, "FILE_COUNT_LIMIT", 413)
    require(
        not any(item["document_version_id"] == version["id"] for item in selected),
        "INVALID_CONTENT",
        422,
    )
    item = u.add(
        "input_items",
        run_id=run["id"],
        input_key=app.command_key,
        source_kind="company_library",
        status="valid",
        document_version_id=version["id"],
        ownership_kind="company",
        ownership_company_id=run["owner_company_id"],
    )
    workflow.reopen_selection(u, run["id"])
    return document.input_dto(u, item)


def _plan(u: UnitOfWork, run: dict) -> dict:
    if run["template_id"]:
        template = settings.template_by_id(
            u, run["template_id"], run["owner_id"], company_id=run["owner_company_id"]
        )
        if template["schema"].get("definition_format") == "flow_v2":
            return template["schema"].get("calculation_plan") or {"mode": "none"}
    return {"mode": "none"}


def list_inputs(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    run = workflow.run_by_id(u, p["run_id"])
    reviewer_assigned = run["owner_id"] != a and review.can_review_workflow(
        u, run["workflow_id"], a
    )
    authorized = workflow.run_access(
        u, run["id"], a, reviewer_assigned=reviewer_assigned
    )
    return document.list_inputs(u, a, b, p, q, app, authorized_run=authorized)


OPERATIONS = {
    "listInputs": list_inputs,
    "selectInput": select_input,
    "completeInputSelection": close_selection,
    "resolveInput": resolve_input,
}
