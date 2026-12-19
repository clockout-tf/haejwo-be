"""Freeze inputs and register generation in the same run transaction."""

from dataclasses import dataclass
from pathlib import PurePath

from app.bootstrap import Runtime
from app.core.contracts import digest
from app.core.exceptions import AppError, require
from app.modules import document, review, settings, transcription, workflow
from app.modules.document import STRUCTURED_MEDIA, input_format
from app.modules.report.calculations import PreparedInput, validate_role_dataset
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import (
    ObjectStorage,
    file_access,
    read_snapshot,
    ref_snapshot,
)


@dataclass(frozen=True)
class RoleInputVerification:
    input_id: str
    version_id: str
    snapshot: tuple[str, str, str, str, str, int]
    filename: str
    format: str


@dataclass(frozen=True)
class RoleSelectionVerificationContext:
    run_id: str
    role_id: str
    expected_state_version: int
    plan_mode: str
    role_digest: str
    role: dict
    inputs: tuple[RoleInputVerification, ...]


@dataclass(frozen=True)
class VerifiedRoleSelection:
    context: RoleSelectionVerificationContext


def input_ready(
    run: dict,
    inputs: list[dict],
    *,
    required_role_ids: set[str] | frozenset[str] = frozenset(),
    optional_role_ids: set[str] | frozenset[str] = frozenset(),
    role_defined: bool = False,
    role_digests: dict[str, str] | None = None,
    u: UnitOfWork | None = None,
) -> bool:
    if not run["input_selection_closed_at"] or not run["selection_finalized_at"]:
        return False
    selected = [item for item in inputs if item["status"] != "excluded"]
    valid = [item for item in selected if item["status"] == "valid"]
    if not valid or any(
        item["status"] != "valid"
        and not (item["status"] == "failed" and item["role_id"] in optional_role_ids)
        for item in selected
    ):
        return False
    kinds = {
        {"pc": "automatic", "drive": "automatic", "company_library": "direct"}.get(
            item["source_kind"], item["source_kind"]
        )
        for item in valid
    }
    modes = set(run["settings_snapshot"].get("input_modes") or ["direct"])
    if not role_defined and not modes <= kinds:
        return False

    return _required_roles_ready(valid, required_role_ids) and _multi_roles_verified(
        run, valid, role_digests, u
    )


def _multi_roles_verified(
    run: dict, inputs: list[dict], role_digests: dict | None, u: UnitOfWork | None
) -> bool:
    roles: dict[str, list[dict]] = {}
    for item in inputs:
        if item.get("role_id"):
            roles.setdefault(item["role_id"], []).append(item)
    proofs = run["settings_snapshot"].get("_verified_role_inputs", {})
    for role_id, items in roles.items():
        if len(items) <= 1:
            continue
        proof = proofs.get(role_id, {})
        if u is None:
            return False
        if role_digests is not None and proof.get("role_digest") != role_digests.get(
            role_id
        ):
            return False
        expected = proof.get("inputs", {})
        if set(expected) != {item["id"] for item in items}:
            return False
        for item in items:
            version_id = item.get("document_version_id")
            if not version_id or expected[item["id"]].get("version_id") != version_id:
                return False
            version = document.version_by_id(u, version_id)
            ref = u.get("file_refs", version["file_ref_id"])
            if expected[item["id"]].get("snapshot_digest") != digest(
                ref_snapshot(u, ref)
            ):
                return False
    return True


def _required_roles_ready(
    inputs: list[dict], required_role_ids: set[str] | frozenset[str]
) -> bool:
    role_counts: dict[str, int] = {}
    for item in inputs:
        if item["status"] == "valid" and item["role_id"]:
            role_counts[item["role_id"]] = role_counts.get(item["role_id"], 0) + 1
    return all(role_counts.get(role_id, 0) >= 1 for role_id in required_role_ids)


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
    role_mappings = None
    plan = _plan(u, run)
    if actor is not None and actor == assignee and run["template_id"]:
        role_mappings = run["settings_snapshot"].get("role_mappings") or []
        if plan["mode"] in {"declarative", "domain"}:
            roles = plan.get("input_roles", [])
    return workflow.run_dto(
        u,
        run,
        input_ready=input_ready(
            run,
            document.inputs_for_run(u, run["id"]),
            required_role_ids=_required_role_ids(plan),
            optional_role_ids=_optional_role_ids(plan),
            role_defined=_role_defined_plan(plan),
            role_digests={
                role["id"]: digest(role) for role in plan.get("input_roles", [])
            },
            u=u,
        ),
        calculation_input_roles=roles,
        role_mappings=role_mappings,
    )


def _required_role_ids(plan: dict) -> set[str]:
    if plan.get("mode") not in {"declarative", "domain"}:
        return set()
    return {role["id"] for role in plan.get("input_roles", []) if role.get("required")}


def _optional_role_ids(plan: dict) -> set[str]:
    if plan.get("mode") not in {"declarative", "domain"}:
        return set()
    return {
        role["id"] for role in plan.get("input_roles", []) if not role.get("required")
    }


def _role_defined_plan(plan: dict) -> bool:
    return plan.get("mode") in {"declarative", "domain"} and bool(
        plan.get("input_roles")
    )


def _plan_from_schema(schema: dict) -> dict:
    if schema.get("definition_format") == "flow_v2":
        return schema.get("calculation_plan") or {"mode": "none"}
    if isinstance(schema.get("input_roles"), list) and schema["input_roles"]:
        return {"mode": "declarative", "input_roles": schema["input_roles"]}
    return {"mode": "none"}


def try_generation(u: UnitOfWork, run_id: str, app: Runtime) -> None:
    run = workflow.run_by_id(u, run_id, lock=True)
    if (
        run["status"] not in {"collecting", "blocked"}
        or run["blocked_stage"] == "assignee_unavailable"
        or run["generation_input_snapshot"] is not None
    ):
        return
    all_inputs = document.inputs_for_run(u, run_id)
    template = settings.template_by_id(
        u, run["template_id"], run["owner_id"], company_id=run["owner_company_id"]
    )
    if not settings.new_template_allowed(template, enforce_catalog=True):
        workflow.block_job_run(u, run_id, "generation")
        return
    plan = _plan_from_schema(template["schema"])
    required_roles = _required_role_ids(plan)
    if not input_ready(
        run,
        all_inputs,
        required_role_ids=required_roles,
        optional_role_ids=_optional_role_ids(plan),
        role_defined=_role_defined_plan(plan),
        role_digests={role["id"]: digest(role) for role in plan.get("input_roles", [])},
        u=u,
    ):
        if (
            run["selection_finalized_at"]
            and _role_defined_plan(plan)
            and (
                not _required_roles_ready(all_inputs, required_roles)
                or not _multi_roles_verified(
                    run,
                    [item for item in all_inputs if item["status"] == "valid"],
                    {role["id"]: digest(role) for role in plan.get("input_roles", [])},
                    u,
                )
            )
            and run["status"] == "collecting"
        ):
            workflow.block_collection(u, run)
        return
    inputs = [item for item in all_inputs if item["status"] == "valid"]
    from app.use_cases.classification_flow import authorize_ai_resource

    for item in inputs:
        if item["document_version_id"]:
            version = document.version_by_id(u, item["document_version_id"])
            authorize_ai_resource(
                u,
                run["assignee_user_id"] or run["owner_id"],
                "document",
                version["document_id"],
                external=True,
            )
        else:
            authorize_ai_resource(
                u,
                run["assignee_user_id"] or run["owner_id"],
                "transcript",
                item["transcript_id"],
                external=True,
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


def replace_input_role_selection(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    verified: VerifiedRoleSelection | None = None,
) -> dict:
    require(verified is not None, "INVALID_STATE", 409)
    verified_context = verified.context
    require(
        verified_context.run_id == p["run_id"]
        and verified_context.role_id == b["role_id"]
        and verified_context.expected_state_version == b["expected_state_version"],
        "INVALID_STATE",
        409,
    )
    run = workflow.run_access(u, p["run_id"], a, True)
    _require_company_run_resumed(run)
    require(
        run["status"] in {"collecting", "blocked"}
        and run["blocked_stage"] in {None, "input_collection"}
        and run["generation_input_snapshot"] is None,
        "INVALID_STATE",
    )
    require(
        run["state_version"] == b["expected_state_version"],
        "INVALID_STATE",
        409,
        "업무 상태가 변경되었습니다. 최신 상태를 다시 확인하세요.",
    )

    plan = _plan(u, run)
    roles = plan.get("input_roles") or []
    role = next((item for item in roles if item.get("id") == b["role_id"]), None)
    require(role is not None, "INVALID_CONTENT", 422)
    require(digest(role) == verified_context.role_digest, "INVALID_STATE", 409)
    require(len(b["input_ids"]) <= 20, "FILE_COUNT_LIMIT", 413)

    inputs = document.inputs_for_run(u, run["id"], lock=True)
    by_id = {item["id"]: item for item in inputs}
    selected_ids = set(b["input_ids"])
    require(selected_ids <= by_id.keys(), "RESOURCE_NOT_FOUND", 404)
    selected = [by_id[input_id] for input_id in b["input_ids"]]
    require(
        tuple(item["id"] for item in selected)
        == tuple(item.input_id for item in verified_context.inputs),
        "INVALID_STATE",
        409,
    )
    expected_by_id = {item.input_id: item for item in verified_context.inputs}
    for item in selected:
        ref = _authorize_role_input(u, run, a, item, role)
        expected = expected_by_id.get(item["id"])
        require(expected is not None, "INVALID_STATE", 409)
        require(
            item["document_version_id"] == expected.version_id
            and ref_snapshot(u, ref) == expected.snapshot,
            "INVALID_STATE",
            409,
        )

    changes = []
    for item in inputs:
        if item["id"] in selected_ids:
            new_role_id = b["role_id"]
        elif item["role_id"] == b["role_id"]:
            new_role_id = None
        else:
            continue
        if item["role_id"] == new_role_id:
            continue
        u.change("input_items", {"id": item["id"]}, role_id=new_role_id)
        changes.append(item["id"])

    snapshot = dict(run["settings_snapshot"])
    proofs = dict(snapshot.get("_verified_role_inputs", {}))
    proofs[b["role_id"]] = {
        "role_digest": verified_context.role_digest,
        "inputs": {
            item.input_id: {
                "version_id": item.version_id,
                "snapshot_digest": digest(item.snapshot),
            }
            for item in verified_context.inputs
        },
    }
    snapshot["_verified_role_inputs"] = proofs
    u.change("workflow_runs", {"id": run["id"]}, settings_snapshot=snapshot)
    if changes:
        workflow.reopen_input_role_selection(u, run)
    selected_after = sorted(item["id"] for item in inputs if item["id"] in selected_ids)
    changed_inputs = [
        document.input_dto(u, document.input_item_by_id(u, input_id))
        for input_id in changes
    ]
    return {
        "role_id": b["role_id"],
        "selected_input_ids": selected_after,
        "changed_inputs": changed_inputs,
    }


def role_selection_verification_context(
    u: UnitOfWork, actor: str, body: dict, path: dict
) -> RoleSelectionVerificationContext:
    run = workflow.run_access(u, path["run_id"], actor, True)
    require(
        run["status"] in {"collecting", "blocked"}
        and run["blocked_stage"] in {None, "input_collection"}
        and run["generation_input_snapshot"] is None,
        "INVALID_STATE",
    )
    require(
        run["state_version"] == body["expected_state_version"],
        "INVALID_STATE",
        409,
    )
    plan = _plan(u, run)
    role = next(
        (
            item
            for item in plan.get("input_roles", [])
            if item.get("id") == body["role_id"]
        ),
        None,
    )
    require(role is not None, "INVALID_CONTENT", 422)
    require(len(body["input_ids"]) <= 20, "FILE_COUNT_LIMIT", 413)
    inputs = document.inputs_for_run(u, run["id"])
    by_id = {item["id"]: item for item in inputs}
    require(
        len(set(body["input_ids"])) == len(body["input_ids"]), "INVALID_CONTENT", 422
    )
    require(set(body["input_ids"]) <= by_id.keys(), "RESOURCE_NOT_FOUND", 404)

    snapshots = []
    for input_id in body["input_ids"]:
        item = by_id[input_id]
        ref = _authorize_role_input(u, run, actor, item, role)
        version = document.version_by_id(u, item["document_version_id"])
        snapshots.append(
            RoleInputVerification(
                input_id=input_id,
                version_id=version["id"],
                snapshot=ref_snapshot(u, ref),
                filename=ref["filename"],
                format=input_format(ref["filename"], ref["media_type"]),
            )
        )
    return RoleSelectionVerificationContext(
        run_id=run["id"],
        role_id=body["role_id"],
        expected_state_version=body["expected_state_version"],
        plan_mode=plan["mode"],
        role_digest=digest(role),
        role=role,
        inputs=tuple(snapshots),
    )


def verify_role_selection(
    storage: ObjectStorage, context: RoleSelectionVerificationContext
) -> VerifiedRoleSelection:
    role = context.role
    require(digest(role) == context.role_digest, "INVALID_STATE", 409)
    sources = []
    for item in context.inputs:
        content = read_snapshot(storage, item.snapshot)
        sources.append(
            PreparedInput(
                role_id=context.role_id,
                version_id=item.version_id,
                format=item.format,
                content=content,
                filename=item.filename,
                provenance=((item.version_id, item.snapshot[4]),),
            )
        )
    if sources:
        validate_role_dataset(context.plan_mode, role, sources)
    return VerifiedRoleSelection(context)


def role_selection_replay(u: UnitOfWork, actor: str, run_id: str, role_id: str) -> dict:
    return role_selection_result(u, actor, run_id, role_id)


def _authorize_role_input(
    u: UnitOfWork, run: dict, actor: str, item: dict, role: dict
) -> dict:
    require(item["status"] == "valid", "INVALID_CONTENT", 422)
    require(item["document_version_id"], "INVALID_CONTENT", 422)
    version = document.version_by_id(u, item["document_version_id"])
    require(version["file_ref_id"], "RESOURCE_NOT_FOUND", 404)
    if run["owner_company_id"]:
        require(
            version["owner_id"] is None
            and version["owner_company_id"] == run["owner_company_id"],
            "RESOURCE_NOT_FOUND",
            404,
        )
    else:
        require(
            version["owner_id"] == run["owner_id"]
            and version["owner_company_id"] is None,
            "RESOURCE_NOT_FOUND",
            404,
        )
    ref = file_access(u, actor, version["file_ref_id"])
    from app.modules.classification import authorize_resource_access

    authorize_resource_access(u, actor, "document", version["document_id"], "read")
    fmt = input_format(ref["filename"], ref["media_type"])
    require(fmt in role.get("formats", []), "UNSUPPORTED_FORMAT", 422)
    return ref


def assign_unique_automatic_input_roles(
    u: UnitOfWork, run: dict, *, completing_discovery_job_id: str | None = None
) -> list[str]:
    """Attach a collected file only when its current role match is unambiguous."""
    actor = run.get("assignee_user_id") or run.get("owner_id")
    require(actor, "RESOURCE_NOT_FOUND", 404)
    run = workflow.run_access(u, run["id"], actor, write=True)
    mappings = run["settings_snapshot"].get("role_mappings") or []
    if (
        not mappings
        or run["status"] not in {"collecting", "blocked"}
        or run["generation_input_snapshot"] is not None
    ):
        return []

    sources_by_id = {
        source_id for mapping in mappings for source_id in mapping["source_ids"]
    }
    jobs = workflow.run_jobs(u, run["id"])
    terminal = {"succeeded", "failed", "cancelled"}
    discovery_jobs = [
        job
        for job in jobs
        if job["kind"] == "collect_document"
        and job["input_ref"].get("discover")
        and job["target_id"] in sources_by_id
    ]
    completing_job = next(
        (job for job in discovery_jobs if job["id"] == completing_discovery_job_id),
        None,
    )
    if completing_discovery_job_id is not None and (
        completing_job is None or completing_job["status"] != "running"
    ):
        return []
    if any(
        job["id"] != completing_discovery_job_id and job["status"] != "succeeded"
        for job in discovery_jobs
    ):
        return []

    run_job_ids = {job["id"] for job in jobs}
    for source_id in sources_by_id:
        source = settings.owned_source(u, actor, source_id)
        if source["status"] != "active" or source["purpose"] != "input":
            return []
        if source["kind"] != "pc":
            continue
        if any(
            command["job_id"] in run_job_ids
            and command["source_id"] == source_id
            and command["status"] not in terminal
            for command in workflow.pc_commands_for_owner(u, actor)
        ):
            return []

    plan = _plan(u, run)
    roles = {role["id"]: role for role in plan.get("input_roles", []) if role.get("id")}
    if not roles:
        return []

    inputs = document.inputs_for_run(u, run["id"], lock=True)
    if any(
        item["source_id"] in sources_by_id and item["status"] == "acquiring"
        for item in inputs
    ):
        return []

    used_roles = {
        item["role_id"]
        for item in inputs
        if item["role_id"] and item["status"] != "excluded"
    }
    matches_by_role: dict[str, dict[str, dict]] = {}
    matches_by_input: dict[str, set[str]] = {}
    for item in inputs:
        if (
            item["source_id"] not in sources_by_id
            or item["status"] != "valid"
            or item["role_id"] is not None
        ):
            continue
        filename = PurePath(item.get("client_filename") or "").name.casefold()
        for mapping in mappings:
            role_id = mapping["role_id"]
            role = roles.get(role_id)
            query = mapping["title_query"].strip().casefold()
            if (
                role is None
                or item["source_id"] not in mapping["source_ids"]
                or query not in filename
            ):
                continue
            try:
                _authorize_role_input(u, run, actor, item, role)
            except AppError as error:
                if error.status not in {403, 404, 422}:
                    raise
                continue
            matches_by_role.setdefault(role_id, {})[item["id"]] = item
            matches_by_input.setdefault(item["id"], set()).add(role_id)

    assignments: list[tuple[str, str]] = []
    for role_id, candidates in matches_by_role.items():
        if role_id in used_roles or len(candidates) != 1:
            continue
        input_id, item = next(iter(candidates.items()))
        if len(matches_by_input[input_id]) == 1:
            assignments.append((input_id, role_id))

    for input_id, role_id in assignments:
        u.change("input_items", {"id": input_id}, role_id=role_id)
    if assignments:
        u.change(
            "workflow_runs",
            {"id": run["id"]},
            state_version=run["state_version"] + 1,
        )
        u.bump(actor)
    return [input_id for input_id, _ in assignments]


def role_selection_result(u: UnitOfWork, actor: str, run_id: str, role_id: str) -> dict:
    run = workflow.run_access(u, run_id, actor, True)
    plan = _plan(u, run)
    role = next(
        (item for item in plan.get("input_roles", []) if item.get("id") == role_id),
        None,
    )
    require(role is not None, "RESOURCE_NOT_FOUND", 404)
    selected = [
        item
        for item in document.inputs_for_run(u, run_id)
        if item["role_id"] == role_id
    ]
    for item in selected:
        _authorize_role_input(u, run, actor, item, role)
    return {
        "role_id": role_id,
        "selected_input_ids": sorted(item["id"] for item in selected),
        "changed_inputs": [],
    }


def select_input(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    run = workflow.run_access(u, p["run_id"], a, True)
    if run["owner_company_id"]:
        plan = _plan(u, run)
        if b["source_kind"] == "company_library":
            return _select_company_library(u, run, a, b, app, plan=plan)
        require(b["source_kind"] == "direct", "INVALID_CONTENT", 422)
        _validate_calculation_role(
            u,
            run,
            plan,
            b.get("role_id"),
            filename=b["client_filename"],
        )
        if plan["mode"] not in {"declarative", "domain"}:
            require("role_id" not in b, "INVALID_CONTENT", 422)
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


def _company_version(
    u: UnitOfWork, run: dict, version_id: str, actor: str
) -> tuple[dict, dict]:
    version = u.one(
        "document_versions", id=version_id, owner_company_id=run["owner_company_id"]
    )
    require(version and version["file_ref_id"], "RESOURCE_NOT_FOUND", 404)
    ref = file_access(u, actor, version["file_ref_id"])
    require(
        ref["owner_company_id"] == run["owner_company_id"], "RESOURCE_NOT_FOUND", 404
    )
    return version, ref


def _select_company_library(
    u: UnitOfWork,
    run: dict,
    actor: str,
    body: dict,
    app: Runtime,
    *,
    plan: dict,
) -> dict:
    _require_company_run_resumed(run)
    require(
        run["generation_input_snapshot"] is None
        and run["status"] in {"collecting", "blocked"}
    )
    require(body["source_kind"] == "company_library", "INVALID_CONTENT", 422)
    version, ref = _company_version(u, run, body["company_document_version_id"], actor)
    _validate_calculation_role(
        u,
        run,
        plan,
        body.get("role_id"),
        filename=ref["filename"],
        media_type=ref["media_type"],
    )
    if plan["mode"] not in {"declarative", "domain"}:
        require("role_id" not in body, "INVALID_CONTENT", 422)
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
        role_id=body.get("role_id"),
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
        if template:
            return _plan_from_schema(template["schema"])
    return {"mode": "none"}


def _validate_calculation_role(
    u: UnitOfWork,
    run: dict,
    plan: dict,
    role_id: str | None,
    *,
    filename: str,
    media_type: str | None = None,
) -> None:
    if plan["mode"] not in {"declarative", "domain"}:
        require(role_id is None, "INVALID_CONTENT", 422)
        return
    require(role_id is not None, "INVALID_CONTENT", 422)
    roles = plan.get("input_roles")
    require(isinstance(roles, list), "INVALID_CONTENT", 422)
    role = next((item for item in roles if item.get("id") == role_id), None)
    require(role is not None, "INVALID_CONTENT", 422, "계산 자료 역할을 확인하세요.")
    file_format = (
        input_format(filename, media_type)
        if media_type
        else PurePath(filename).suffix.casefold().removeprefix(".")
    )
    require(
        file_format in STRUCTURED_MEDIA and file_format in role.get("formats", []),
        "UNSUPPORTED_FORMAT",
        422,
    )
    require(
        not any(
            item["role_id"] == role_id and item["status"] != "excluded"
            for item in document.inputs_for_run(u, run["id"])
        ),
        "INVALID_CONTENT",
        422,
        "같은 자료 역할은 한 번만 선택할 수 있습니다.",
    )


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
    "replaceInputRoleSelection": replace_input_role_selection,
    "resolveInput": resolve_input,
}
