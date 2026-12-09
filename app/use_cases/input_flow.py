"""Freeze inputs and register generation in the same run transaction."""

from app.bootstrap import Runtime
from app.modules import document, review, settings, transcription, workflow
from app.platform.database.store import UnitOfWork


def input_ready(run: dict, inputs: list[dict]) -> bool:
    if not run["input_selection_closed_at"] or not run["selection_finalized_at"]:
        return False
    selected = [item for item in inputs if item["status"] != "excluded"]
    if not selected or any(item["status"] != "valid" for item in selected):
        return False
    kinds = {
        "automatic" if item["source_kind"] in {"pc", "drive"} else item["source_kind"]
        for item in selected
    }
    return set(run["settings_snapshot"]["input_modes"]) <= kinds


def run_dto(u: UnitOfWork, run: dict) -> dict:
    return workflow.run_dto(
        u, run, input_ready=input_ready(run, document.inputs_for_run(u, run["id"]))
    )


def try_generation(u: UnitOfWork, run_id: str, app: Runtime) -> None:
    run = workflow.run_by_id(u, run_id, lock=True)
    if (
        run["status"] not in {"collecting", "blocked"}
        or run["generation_input_snapshot"] is not None
    ):
        return
    all_inputs = document.inputs_for_run(u, run_id)
    if not input_ready(run, all_inputs):
        return
    inputs = [item for item in all_inputs if item["status"] == "valid"]
    template = settings.template_by_id(u, run["template_id"], run["owner_id"])
    frozen = [
        document.freeze_input_version(u, item)
        if item["document_version_id"]
        else transcription.freeze_input_transcript(u, item)
        for item in inputs
    ]
    workflow.register_frozen_generation(u, run, inputs, template, frozen, app)


def finalize_collection(
    u: UnitOfWork, run: dict, app: Runtime, ignore_job: str | None = None
) -> None:
    if document.finalize_collection(u, run, app, ignore_job):
        try_generation(u, run["id"], app)


def close_selection(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    run_id = document.close_selection(u, a, b, p, q, app)
    try_generation(u, run_id, app)
    return run_dto(u, workflow.run_by_id(u, run_id))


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
    recording = None
    if b["source_kind"] == "recording":
        recording = transcription.recording_for_owner(u, b["recording_id"], a)
    return document.select_input(u, a, b, p, q, app, recording=recording)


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
