"""기밀 정책에 필요한 보고서 원본 이력 조회."""

from app.platform.database.store import UnitOfWork


def classification_revisions(
    u: UnitOfWork, report_id: str, *, live: bool = True, lock: bool = False
) -> list[dict]:
    revisions = (
        u.report_policy_inputs([report_id])
        if live and not lock
        else u.rows("report_revisions", report_id=report_id, live=live, lock=lock)
    )
    for index, revision in enumerate(revisions):
        inputs = (revision.get("model_meta") or {}).get("policy_inputs")
        if inputs:
            revisions[index] = {
                **revision,
                "source_refs": [*(revision["source_refs"] or []), *inputs],
            }
    return revisions
