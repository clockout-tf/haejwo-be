"""Delivery/receipt/evidence completion; effects are committed atomically."""

from app.bootstrap import Runtime
from app.modules.delivery import service as delivery
from app.modules.evidence import service as evidence
from app.modules.reminder import service as reminder
from app.platform.database.store import UnitOfWork


def complete_evidence(u: UnitOfWork, task_ids: list[str]) -> None:
    for task_id in task_ids:
        reminder.complete(u, "evidence", task_id)


def finalize_send(
    u: UnitOfWork, job: dict, app: Runtime, provider_id: str, members: dict
) -> str:
    message_id, approval, revision, core, receipts = delivery.finalize_send(
        u, job, app, provider_id, members
    )
    for user_id, recipient_id in receipts:
        reminder.create_request(
            u, user_id, revision["workflow_id"], "receipt", recipient_id
        )
    if core:
        for task in evidence.activate(u, approval, revision, message_id):
            reminder.create_request(
                u,
                task["assignee_id"],
                revision["workflow_id"],
                "evidence",
                task["id"],
                task["deadline_at"],
            )
    complete_evidence(u, evidence.evaluate_system(u, approval["id"]))
    return message_id


def confirm(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    receipt, approval_id, first = delivery.confirm(u, a, b, p, q, app)
    if first:
        reminder.complete(u, "receipt", p["recipient_id"])
    complete_evidence(u, evidence.evaluate_system(u, approval_id))
    return receipt


def submit(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    result, completed = evidence.submit(u, a, b, p, q, app)
    complete_evidence(u, completed)
    return result


def judge(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    result, completed = evidence.judge(u, a, b, p, q, app)
    complete_evidence(u, completed)
    return result


OPERATIONS = {
    "confirmReceipt": confirm,
    "submitEvidence": submit,
    "judgeEvidence": judge,
}
