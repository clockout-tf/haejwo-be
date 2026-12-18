"""기밀 정책에 필요한 문서 원본 이력 조회."""

from app.platform.database.store import UnitOfWork


def classification_version(
    u: UnitOfWork, version_id: str, *, live: bool = True, lock: bool = False
) -> dict | None:
    return u.one("document_versions", id=version_id, live=live, lock=lock)


def classification_document(u: UnitOfWork, document_id: str) -> dict | None:
    return u.one("documents", id=document_id, live=False)
