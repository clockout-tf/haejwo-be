"""기밀 정책에 필요한 전사 원본 이력 조회."""

from app.platform.database.store import UnitOfWork


def classification_transcript(
    u: UnitOfWork, transcript_id: str, *, live: bool = True, lock: bool = False
) -> dict | None:
    return u.one("transcripts", id=transcript_id, live=live, lock=lock)


def classification_recording(u: UnitOfWork, recording_id: str) -> dict | None:
    return u.one("recordings", id=recording_id, live=False)
