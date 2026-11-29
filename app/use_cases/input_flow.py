"""Freeze inputs and register generation in the same run transaction."""

from app.bootstrap import Runtime
from app.modules.document import service as document
from app.modules.transcription import service as transcription
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork


def try_generation(u: UnitOfWork, run_id: str, app: Runtime) -> None:
    context = workflow.generation_context(u, run_id)
    if context is None:
        return
    run, inputs, template = context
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
    return workflow.run_dto(u, u.get("workflow_runs", run_id))


def resolve_input(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    result, run_id = document.resolve_input(u, a, b, p, q, app)
    if run_id:
        try_generation(u, run_id, app)
    return result


OPERATIONS = {"completeInputSelection": close_selection, "resolveInput": resolve_input}
