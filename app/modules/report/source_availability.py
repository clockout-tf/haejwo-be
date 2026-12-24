"""Check the lifetime of the inputs used to produce a report revision."""

from collections.abc import Callable

from app.modules.document import version_if_exists
from app.modules.transcription import recording_if_exists, transcript_if_exists
from app.modules.workflow import run_if_exists, workflow_by_id
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import file_ref_record


def _input_available(u: UnitOfWork, kind: str, version_id: str) -> bool:
    if kind == "document":
        version = version_if_exists(u, version_id)
        return bool(
            version
            and version["file_ref_id"]
            and file_ref_record(u, version["file_ref_id"], live=True)
        )
    transcript = transcript_if_exists(u, version_id)
    return bool(
        transcript
        and transcript["corrected_text"]
        and recording_if_exists(u, transcript["recording_id"])
    )


def recalculation_blocked_reason(
    u: UnitOfWork,
    revision: dict,
    actor: str,
    run_lookup: Callable[[UnitOfWork, str], dict | None] = run_if_exists,
) -> str | None:
    if revision["owner_company_id"]:
        work = workflow_by_id(u, revision["workflow_id"])
        if (
            work["owner_company_id"] != revision["owner_company_id"]
            or work["assignee_user_id"] != actor
        ):
            return None
    elif revision["owner_id"] != actor:
        return None

    run = run_lookup(u, revision["run_id"]) if revision["run_id"] else None
    snapshot = (run or {}).get("generation_input_snapshot") or {}
    refs = (*snapshot.get("inputs", []), *(revision["source_refs"] or []))
    inputs = {
        (ref["kind"], ref["version_id"])
        for ref in refs
        if ref.get("kind") in {"document", "transcript"} and ref.get("version_id")
    }
    if any(not _input_available(u, kind, version_id) for kind, version_id in inputs):
        return "source_unavailable"
    return None
