from __future__ import annotations

from datetime import date, datetime
from math import isfinite
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from app.core.contracts import dto, page
from app.core.exceptions import require
from app.modules.auth import active_user_by_id
from app.modules.delivery import (
    accepted_messages_for_approval,
    receipt_for_recipient,
    recipients_for_message,
)
from app.platform.database.store import UnitOfWork

if TYPE_CHECKING:
    from app.bootstrap import Runtime

Row = dict[str, object]


def activate(u: UnitOfWork, approval: Row, revision: Row, message_id: str) -> list[Row]:
    # action_key is unique within the frozen approval, even when the assigned
    # user's FK has subsequently been cleared by withdrawal.
    active = []
    for followup in approval["snapshot"]["body"]["followups"]:
        if u.one(
            "evidence_tasks",
            approval_id=approval["id"],
            action_key=followup["action_key"],
            live=False,
        ):
            continue
        assignee = (
            active_user_by_id(u, followup["assignee_id"], lock=True)
            if followup["assignee_id"]
            else None
        )
        judge_id = followup["judge_id"]
        judge = active_user_by_id(u, judge_id, lock=True) if judge_id else None
        status = (
            "cancelled"
            if not assignee
            else (
                "unverified"
                if followup["conditions"]["rule_key"] == "manual" and not judge
                else "waiting"
            )
        )
        task = u.add(
            "evidence_tasks",
            approval_id=approval["id"],
            revision_id=revision["id"],
            action_key=followup["action_key"],
            assignee_id=assignee["id"] if assignee else None,
            judge_id=judge["id"] if judge else None,
            conditions=followup["conditions"],
            deadline_at=datetime.fromisoformat(
                followup["deadline_at"].replace("Z", "+00:00")
            )
            if followup["deadline_at"]
            else None,
            status=status,
            activated_at=u.timestamp,
            activated_by_message_id=message_id,
        )
        if assignee:
            active.append(task)
    return active


def withdraw_participant(u: UnitOfWork, actor: str) -> list[str]:
    """탈퇴한 사용자의 진행 의무만 종료하고 과거 판정은 보존한다."""
    cancelled = []
    for task in u.rows("evidence_tasks", assignee_id=actor, lock=True):
        if task["status"] not in {"satisfied", "cancelled"}:
            u.change("evidence_tasks", {"id": task["id"]}, status="cancelled")
            cancelled.append(task["id"])
            if task["judge_id"]:
                u.bump(task["judge_id"])
    for task in u.rows("evidence_tasks", judge_id=actor, lock=True):
        if task["conditions"]["rule_key"] == "manual" and task["status"] in {
            "waiting",
            "in_review",
        }:
            u.change("evidence_tasks", {"id": task["id"]}, status="unverified")
            if task["assignee_id"]:
                u.bump(task["assignee_id"])
    return cancelled


def access(u: UnitOfWork, id: str, a: str) -> Row:
    t = u.get("evidence_tasks", id, lock=True)
    require(a in {t["assignee_id"], t["judge_id"]}, "RESOURCE_NOT_FOUND", 404)
    return t


def list_tasks(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    rows = {
        r["id"]: r
        for r in u.rows("evidence_tasks", assignee_id=a)
        + u.rows("evidence_tasks", judge_id=a)
    }
    return page(
        [
            dto("EvidenceTask", r)
            for r in sorted(rows.values(), key=lambda row: row["id"])
        ],
        q,
    )


def get_task(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    return dto("EvidenceTask", access(u, p["task_id"], a))


def list_subs(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    t = access(u, p["task_id"], a)
    return page(
        [
            dto("EvidenceSubmission", r)
            for r in sorted(
                u.rows("evidence_submissions", task_id=t["id"]),
                key=lambda row: (row["submitted_at"], row["id"]),
                reverse=True,
            )
        ],
        q,
    )


def decide(
    u: UnitOfWork,
    t: Row,
    submission_id: str | None,
    outcome: str,
    mode: str,
    reason: str,
    actor: str | None = None,
    **basis: str,
) -> Row:
    evidence_id = submission_id or basis.get("message_id") or basis.get("receipt_id")
    row = u.add(
        "evidence_decisions",
        task_id=t["id"],
        submission_id=submission_id,
        mode=mode,
        outcome=outcome,
        reason=reason,
        decided_by=actor,
        decided_at=u.timestamp,
        evidence_key=f"{mode}:{evidence_id}",
        rule_version="1" if mode == "rule" else None,
        basis={"checks": [reason]},
        message_id=basis.get("message_id"),
        receipt_id=basis.get("receipt_id"),
    )
    u.change("evidence_tasks", {"id": t["id"]}, status=outcome)
    u.bump(t["assignee_id"])
    return dto("EvidenceDecision", row)


def valid_url(value: object) -> bool:
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return False
    try:
        url = urlparse(value)
        return (
            url.scheme in {"http", "https"}
            and bool(url.hostname)
            and (url.port is None or url.port > 0)
            and url.username is None
            and url.password is None
        )
    except ValueError:
        return False


def valid_evidence_value(value: object, kind: str) -> bool:
    if kind == "boolean":
        return type(value) is bool
    if kind == "integer":
        return type(value) is int
    if kind == "number":
        return type(value) is int or (type(value) is float and isfinite(value))
    if kind == "date":
        try:
            return (
                isinstance(value, str)
                and date.fromisoformat(value).isoformat() == value
            )
        except ValueError:
            return False
    if kind == "url":
        return valid_url(value)
    return isinstance(value, str) and bool(value.strip())


def valid_required_information(fields: list[Row], values: Row) -> bool:
    required = {field["key"]: field for field in fields}
    if set(values) - set(required):
        return False
    for key, field in required.items():
        if key not in values:
            if field["required"]:
                return False
        elif not valid_evidence_value(values[key], field["type"]):
            return False
    return True


def valid_submission(t: Row, sub: Row) -> bool:
    conditions = t["conditions"]
    links = sub["links"]
    values = sub["values"]
    if (not conditions["allow_links"] and links) or not all(
        valid_url(link) for link in links
    ):
        return False
    if not valid_required_information(conditions["required_information"], values):
        return False
    if conditions["rule_key"] == "delivery":
        parameters = conditions["rule_parameters"]
        if parameters["require_link"] and not links:
            return False
        if parameters["require_description"] and not (sub["description"] or "").strip():
            return False
    return True


def submit(
    u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime
) -> tuple[Row, list[str]]:
    t = access(u, p["task_id"], a)
    require(t["assignee_id"] == a, "ACCESS_DENIED", 403)
    require(
        t["approval_id"] == b["approval_id"]
        and t["status"] not in {"satisfied", "cancelled"}
    )
    cond = t["conditions"]
    require(cond["allow_links"] or not b["links"], "VALIDATION_ERROR", 422)
    require(all(valid_url(x) for x in b["links"]), "VALIDATION_ERROR", 422)
    vals = b["values"]
    required_keys = {field["key"] for field in cond["required_information"]}
    require(set(vals) <= required_keys, "VALIDATION_ERROR", 422)
    valid = valid_required_information(cond["required_information"], vals)
    row = u.add(
        "evidence_submissions",
        task_id=t["id"],
        submitted_by=a,
        description=b.get("description"),
        links=b["links"],
        values=vals,
        submitted_at=u.clock(),
    )
    rule = cond["rule_key"]
    if not valid:
        decide(u, t, row["id"], "unsatisfied", "rule", "필수 입력 조건 미충족")
    elif rule == "delivery":
        params = cond["rule_parameters"]
        satisfied = (not params["require_link"] or bool(b["links"])) and (
            not params["require_description"]
            or bool((b.get("description") or "").strip())
        )
        decide(
            u,
            t,
            row["id"],
            "satisfied" if satisfied else "unsatisfied",
            "rule",
            "승인된 전달 제출 조건 검사",
        )
    elif rule == "manual":
        available = t["judge_id"] and active_user_by_id(u, t["judge_id"])
        u.change(
            "evidence_tasks",
            {"id": t["id"]},
            status="in_review" if available else "unverified",
        )
        if available:
            u.bump(t["judge_id"])
    else:
        u.change("evidence_tasks", {"id": t["id"]}, status="unverified")
    completed = (
        evaluate_system(u, t["approval_id"], task_id=t["id"])
        if rule in {"gmail_send", "receipt_confirmation"} and valid
        else []
    )
    if (
        u.get("evidence_tasks", t["id"])["status"] == "satisfied"
        and t["id"] not in completed
    ):
        completed.append(t["id"])
    return dto("EvidenceSubmission", row), completed


def judge(
    u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime
) -> tuple[Row, list[str]]:
    t = access(u, p["task_id"], a)
    require(t["assignee_id"] != a, "SELF_EVIDENCE_JUDGMENT", 403)
    require(t["judge_id"] == a, "ACCESS_DENIED", 403)
    require(t["status"] == "in_review" and b["reason"].strip())
    sub = u.get("evidence_submissions", b["submission_id"])
    require(
        sub["task_id"] == t["id"] and sub["submitted_by"] != a,
        "RESOURCE_NOT_FOUND",
        404,
    )
    require(valid_submission(t, sub), "INVALID_STATE")
    submissions = u.rows("evidence_submissions", task_id=t["id"])
    latest = max(submissions, key=lambda row: (row["submitted_at"], row["id"]))
    require(sub["id"] == latest["id"], "INVALID_STATE")
    # The task lock serializes decisions and resubmissions.
    require(
        u.one(
            "evidence_decisions",
            task_id=t["id"],
            evidence_key=f"human:{sub['id']}",
            live=False,
        )
        is None,
        "INVALID_STATE",
    )
    result = decide(u, t, sub["id"], b["outcome"], "human", b["reason"], a)
    return result, [t["id"]] if b["outcome"] == "satisfied" else []


OPERATIONS = {
    "listEvidence": list_tasks,
    "getEvidence": get_task,
    "listEvidenceSubmissions": list_subs,
}


def evaluate_system(
    u: UnitOfWork, approval_id: str, *, task_id: str | None = None
) -> list[str]:
    """승인 당시의 대상과 실제 접수/명시 확인만 근거로 판정한다."""
    completed = []
    messages = accepted_messages_for_approval(u, approval_id)
    tasks = u.rows("evidence_tasks", approval_id=approval_id)
    for candidate in sorted(tasks, key=lambda row: row["id"]):
        if task_id is not None and candidate["id"] != task_id:
            continue
        if candidate["conditions"]["rule_key"] not in {
            "gmail_send",
            "receipt_confirmation",
        }:
            continue
        # Delivery and receipt callbacks may evaluate the same task concurrently.
        t = u.get("evidence_tasks", candidate["id"], lock=True)
        if t["status"] in {"satisfied", "cancelled"}:
            continue
        cond = t["conditions"]
        rule = cond["rule_key"]
        params = cond["rule_parameters"]
        if rule not in {"gmail_send", "receipt_confirmation"}:
            continue
        for msg in messages:
            for recipient in recipients_for_message(u, msg["id"]):
                if (
                    not recipient["email"]
                    or recipient["email"].casefold()
                    != params["recipient_email"].casefold()
                ):
                    continue
                if rule == "gmail_send" and msg["provider_message_id"]:
                    decide(
                        u,
                        t,
                        None,
                        "satisfied",
                        "rule",
                        "승인 대상의 시스템 발송 접수 확인",
                        message_id=msg["id"],
                    )
                    break
                if (
                    rule == "receipt_confirmation"
                    and recipient["user_id_at_delivery"] == params["recipient_user_id"]
                ):
                    rec = receipt_for_recipient(u, recipient["id"])
                    if rec and rec["confirmed_at"]:
                        decide(
                            u,
                            t,
                            None,
                            "satisfied",
                            "rule",
                            "지정 수신자의 명시 수신 확인",
                            receipt_id=rec["id"],
                        )
                        break
            if u.get("evidence_tasks", t["id"])["status"] == "satisfied":
                completed.append(t["id"])
                break
    return completed
