"""전사 읽기의 업무 검토자 접근을 조율한다."""

from app.bootstrap import Runtime
from app.modules import review, transcription
from app.modules.workflow import run_by_id
from app.platform.database.store import UnitOfWork


def get_transcript(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    transcript = transcription.transcript_by_id(u, p["transcript_id"])
    recording = transcription.recording_by_id(u, transcript["recording_id"])
    run = run_by_id(u, recording["run_id"])
    reviewer_assigned = run["owner_id"] != a and review.can_review_workflow(
        u, run["workflow_id"], a
    )
    return transcription.transcript(
        u, a, b, p, q, app, reviewer_assigned=reviewer_assigned
    )


OPERATIONS = {"getTranscript": get_transcript}
