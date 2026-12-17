"""기밀 정책에 필요한 보고서 원본 이력 조회."""

from app.platform.database.store import UnitOfWork


def classification_revisions(
    u: UnitOfWork, report_id: str, *, live: bool = True, lock: bool = False
) -> list[dict]:
    return u.rows("report_revisions", report_id=report_id, live=live, lock=lock)
