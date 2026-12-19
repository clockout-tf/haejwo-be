"""정책 변경과 같은 TX에 등록한 파생물 재평가를 실행한다."""

from dataclasses import replace
from typing import TYPE_CHECKING

from app.core.exceptions import require
from app.modules.classification.resources import resource_row
from app.modules.classification.service import (
    audit_policy,
    effective_policy,
    input_resources,
    save_policy,
)
from app.platform.database.store import UnitOfWork, run_uow_transaction

if TYPE_CHECKING:
    from app.bootstrap import Runtime


def affected_reports(u: UnitOfWork, kind: str, resource_id: str) -> list[str]:
    if kind == "report":
        return [resource_id]
    reports = []
    for report in u.rows("reports"):
        for source in input_resources(u, "report", report["id"]):
            if (source.resource_type, source.resource_id) == (kind, resource_id):
                reports.append(report["id"])
                break
            if kind == "recording" and source.resource_type == "transcript":
                transcript = u.get("transcripts", source.resource_id)
                if transcript["recording_id"] == resource_id:
                    reports.append(report["id"])
                    break
    return sorted(set(reports))


def queue_reassessment(u: UnitOfWork, actor: str, kind: str, resource_id: str) -> dict:
    from app.modules.workflow import register_job

    policy = effective_policy(u, kind, resource_id)
    reports = affected_reports(u, kind, resource_id)
    for report_id in reports:
        before = effective_policy(u, "report", report_id)
        after = replace(before, reassessment_state="pending")
        save_policy(u, after, actor)
        audit_policy(u, actor, before, after, "reassessment_queued")
    return register_job(
        u,
        "classification_reassessment",
        resource_id,
        actor,
        input_ref={
            "resource_type": kind,
            "resource_id": resource_id,
            "policy_version": policy.policy_version,
            "report_ids": reports,
        },
        effect_key=f"classification:{kind}:{resource_id}:{policy.policy_version}",
    )


def execute_reassessment(runtime: "Runtime", job: dict) -> None:
    from app.modules.workflow import live_job, success

    def finish(u: UnitOfWork) -> None:
        live_job(u, job)
        source = job["input_ref"]
        resource_row(u, source["resource_type"], source["resource_id"], lock=True)
        # 요청 또는 독립 승인 단계에서 이미 권한을 확인했다. 워커는 승인자를
        # 자원 소유자로 재검사하지 않고, 현재 정책 버전과 파생 관계를 다시 평가한다.
        current = effective_policy(u, source["resource_type"], source["resource_id"])
        if current.policy_version != source["policy_version"]:
            # 최신 정책의 Job이 완료될 때까지 보류를 해제하지 않는다.
            success(u, job, None)
            return
        for report_id in source["report_ids"]:
            resource_row(u, "report", report_id, lock=True)
            before = effective_policy(u, "report", report_id)
            # 현재 입력을 다시 합성하고 이후 실행 경계에서도 매번 재판정한다.
            after = replace(before, reassessment_state="ready")
            require(
                all(
                    effective_policy(
                        u, ref.resource_type, ref.resource_id
                    ).reassessment_state
                    == "ready"
                    for ref in input_resources(u, "report", report_id)
                ),
                "CLASSIFICATION_CONFLICT",
                409,
            )
            save_policy(u, after, job.get("actor_user_id") or job["owner_id"])
            audit_policy(
                u,
                job.get("actor_user_id") or job["owner_id"],
                before,
                after,
                "reassessed",
            )
        success(u, job, None)

    run_uow_transaction(runtime.engine, finish)
