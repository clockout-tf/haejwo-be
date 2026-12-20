"""등록된 PC 기기의 실제 파일 조회/읽기 명령과 실행권."""

from __future__ import annotations

import hmac
import secrets
from datetime import timedelta
from typing import TYPE_CHECKING

from app.core.contracts import dto, page
from app.core.exceptions import AppError as AppError
from app.core.exceptions import require
from app.modules.auth import token_digest
from app.modules.settings import device_for_user, owned_source
from app.modules.workflow.jobs import _valid_company_assignment, job_actor
from app.modules.workflow.service import (
    automatic_role_mappings_for_source,
    is_company_pc_output,
    register_job,
    run_access,
)
from app.platform.database.store import utc

if TYPE_CHECKING:
    from app.bootstrap import Runtime
    from app.platform.database.store import UnitOfWork


def queue(
    u: UnitOfWork,
    run: dict,
    source: dict,
    action: str,
    target: dict,
    *,
    recovery_key: str | None = None,
) -> dict:
    actor = run.get("assignee_user_id") or run["owner_id"]
    require(actor, "RESOURCE_NOT_FOUND", 404)
    company_pc_policy_snapshot = None
    if run.get("owner_company_id") and action in {"list", "read"}:
        from app.modules.classification import company_pc_source_default
        from app.modules.settings import require_active_company_pc_input_designation

        designation = require_active_company_pc_input_designation(
            u, actor, run["owner_company_id"], source["id"], lock=True
        )
        default = company_pc_source_default(u, designation["id"])
        company_pc_policy_snapshot = {
            "designation_version": designation["designation_version"],
            "classification_policy_version": default["policy_version"],
        }
    key = f"pc:{run['id']}:{source['id']}:{action}:{target.get('relative_locator', '')}"
    if recovery_key is not None:
        key += f":retry:{recovery_key}"
    old = u.one("pc_commands", command_key=key)
    if old:
        return old
    input_ref = None
    if action in {"list", "read"} and "automatic" in run["settings_snapshot"].get(
        "input_modes", []
    ):
        input_ref = {"automatic_input_collection": True}
        if company_pc_policy_snapshot is not None:
            input_ref["company_pc_policy_snapshot"] = company_pc_policy_snapshot
    job = register_job(
        u,
        "pc_command",
        run["id"],
        actor,
        workflow_id=run["workflow_id"],
        run_id=run["id"],
        input_ref=input_ref,
        effect_key=key,
    )
    u.change("jobs", {"id": job["id"]}, status="blocked")
    return u.add(
        "pc_commands",
        owner_id=actor,
        job_id=job["id"],
        device_id=source["device_id"],
        source_id=source["id"],
        action=action,
        status="pending",
        command_key=key,
        target=target,
    )


def queue_external_command(
    u: UnitOfWork, job: dict, source: dict, action: str, key: str, target: dict
) -> dict:
    require(action in {"read", "write", "check"})
    require(
        source["user_id"] == job_actor(job)
        and source["status"] == "active"
        and source["device_id"] is not None,
        "SOURCE_ACCESS_FAILED",
        422,
    )
    return u.add(
        "pc_commands",
        owner_id=job_actor(job),
        job_id=job["id"],
        device_id=source["device_id"],
        source_id=source["id"],
        action=action,
        status="pending",
        command_key=key,
        target=target,
    )


def finish_claim(u: UnitOfWork, command_id: str, body: dict) -> None:
    u.change(
        "pc_commands",
        {"id": command_id},
        status=body["outcome"],
        result={key: value for key, value in body.items() if key != "claim_token"},
        claim_token_digest=None,
    )


def cancel_failed_reads(
    u: UnitOfWork, actor: str, source_id: str, input_id: str
) -> None:
    for command in u.rows("pc_commands", owner_id=actor, source_id=source_id):
        if (
            command["action"] == "read"
            and command["target"].get("input_id") == input_id
            and command["status"] in {"failed", "expired", "unknown"}
        ):
            u.change(
                "pc_commands",
                {"id": command["id"]},
                status="cancelled",
                claim_token_digest=None,
                claim_until=None,
            )


def disconnect_source_commands(u: UnitOfWork, source_id: str) -> None:
    _revoke_commands(u, u.rows("pc_commands", source_id=source_id))


def revoke_company_pc_commands(u: UnitOfWork, job_id: str) -> None:
    """Preserve completed effects and mark any claimed write as unconfirmed."""
    _revoke_commands(u, u.rows("pc_commands", job_id=job_id, lock=True))


def _revoke_commands(u: UnitOfWork, commands: list[dict]) -> None:
    for command in commands:
        status = command["status"]
        if status in {"pending", "claimed"}:
            u.change(
                "pc_commands",
                {"id": command["id"]},
                status="unknown"
                if status == "claimed" and command["action"] == "write"
                else "cancelled",
                claim_token_digest=None,
                claim_until=None,
            )


def expire_claims(
    u: UnitOfWork,
) -> list[tuple[str, dict, str | None, str | None]]:
    """End expired leases without replaying an uncertain write."""
    effects = []
    for row in u.rows("pc_commands", status="pending", action="check", lock=True):
        if (
            not row["target"].get("original_command_id")
            or utc(row["created_at"]) + timedelta(minutes=2) > u.timestamp
        ):
            continue
        job = u.one("jobs", id=row["job_id"], lock=True)
        u.change("pc_commands", {"id": row["id"]}, status="expired")
        if job and job["status"] == "unknown":
            effects.append(("check", job, None, None))
        u.bump(row["owner_id"])
    for row in u.rows("pc_commands", status="claimed", lock=True):
        if not row["claim_until"] or row["claim_until"] > u.timestamp:
            continue
        # 저장 결과 대조는 새 읽기 명령으로만 복구하고 기존 명령은 종료한다.
        job = (
            u.one("jobs", id=row["job_id"], lock=True)
            if row["action"] == "check"
            else None
        )
        if job and job["kind"] == "store_backup" and job["status"] == "unknown":
            u.change(
                "pc_commands",
                {"id": row["id"]},
                status="failed",
                claim_token_digest=None,
                claim_until=None,
            )
            effects.append(("check", job, None, None))
            continue
        # 일반 읽기는 새 실행권으로 복구 가능하지만 실제 쓰기 결과는 불명확.
        status = "unknown" if row["action"] == "write" else "pending"
        u.change(
            "pc_commands",
            {"id": row["id"]},
            status=status,
            claim_token_digest=None,
            claim_until=None,
        )
        if status == "unknown":
            from app.core.exceptions import AppError

            info = AppError(
                "RESULT_UNKNOWN", 409, external_result="unknown", stage="storage"
            ).info
            job = u.one("jobs", id=row["job_id"], lock=True)
            if job and job["status"] in {"blocked", "unknown", "failed"}:
                unknown_since = job["unknown_since"] or u.timestamp
                u.change(
                    "jobs",
                    {"id": job["id"]},
                    status="unknown",
                    error_code=info["code"],
                    error_info=info,
                    unknown_since=unknown_since,
                    next_reconcile_at=job["next_reconcile_at"]
                    or (
                        unknown_since + timedelta(seconds=30)
                        if not job["reconcile_count"]
                        else None
                    ),
                )
                if job["kind"] == "store_backup" and row["target"].get(
                    "storage_item_id"
                ):
                    effects.append(
                        ("write", job, row["target"]["storage_item_id"], info["code"])
                    )
        u.bump(row["owner_id"])
    return effects


def begin_collection(u: UnitOfWork, run: dict) -> None:
    actor = run.get("assignee_user_id") or run.get("owner_id")
    require(actor, "RESOURCE_NOT_FOUND", 404)
    run = run_access(u, run["id"], actor, write=True)
    for sid in run["settings_snapshot"]["source_ids"]:
        s = owned_source(u, actor, sid)
        require(s["status"] == "active" and s["purpose"] == "input")
        if s["kind"] == "pc":
            queue(u, run, s, "list", {})
        elif s["kind"] == "drive":
            mappings = automatic_role_mappings_for_source(run, s["id"])
            discoveries = mappings or [None]
            for mapping in discoveries:
                input_ref = {
                    "discover": True,
                    "automatic_input_collection": True,
                }
                role_suffix = "default"
                if mapping is not None:
                    input_ref["role_id"] = mapping["role_id"]
                    role_suffix = mapping["role_id"]
                register_job(
                    u,
                    "collect_document",
                    s["id"],
                    actor,
                    workflow_id=run["workflow_id"],
                    run_id=run["id"],
                    input_ref=input_ref,
                    effect_key=f"discover:{run['id']}:{s['id']}:{role_suffix}",
                )
        else:
            require(False, "INVALID_CONTENT", 422)


def active_device(u: UnitOfWork, a: str, device: str) -> dict:
    d = device_for_user(u, a, device)
    require(d is not None, "RESOURCE_NOT_FOUND", 404)
    require(
        d["revoked_at"] is None
        and utc(d["last_seen_at"]) + timedelta(seconds=90) > u.timestamp,
        "PC_OFFLINE",
    )
    return d


def _command_job(
    u: UnitOfWork, command: dict, *, allow_company: bool, lock: bool = False
) -> dict | None:
    job = u.one("jobs", id=command["job_id"])
    if not job or job_actor(job) != command["owner_id"]:
        return None
    company_input_collection = bool(
        job["owner_company_id"]
        and job["kind"] == "pc_command"
        and job["input_ref"].get("automatic_input_collection")
        and command["action"] in {"list", "read"}
    )
    if job["owner_company_id"] and not (
        company_input_collection
        or (
            allow_company
            and (
                (job["kind"] == "store_backup" and is_company_pc_output(job))
                or (
                    job["kind"] == "check_backup"
                    and command["action"] == "check"
                    and command["source_id"] in job["input_ref"].get("source_ids", [])
                )
            )
        )
    ):
        return None
    if job["owner_company_id"] and not _valid_company_assignment(u, job, lock=lock):
        return None
    if company_input_collection:
        try:
            run = run_access(u, job["run_id"], command["owner_id"], write=True)
            source = owned_source(u, command["owner_id"], command["source_id"])
            from app.modules.settings import require_active_company_pc_input_designation

            designation = require_active_company_pc_input_designation(
                u,
                command["owner_id"],
                job["owner_company_id"],
                command["source_id"],
                lock=lock,
            )
            from app.modules.classification import company_pc_source_default

            default = company_pc_source_default(u, designation["id"])
            snapshot = job["input_ref"].get("company_pc_policy_snapshot")
            if (
                not isinstance(snapshot, dict)
                or type(snapshot.get("designation_version")) is not int
                or type(snapshot.get("classification_policy_version")) is not int
                or snapshot["designation_version"] != designation["designation_version"]
                or snapshot["classification_policy_version"]
                != default["policy_version"]
            ):
                return None
        except AppError:
            return None
        if (
            not run
            or run["owner_company_id"] != job["owner_company_id"]
            or run["generation_input_snapshot"] is not None
            or run["status"] not in {"collecting", "blocked"}
            or source["status"] != "active"
            or source["kind"] != "pc"
            or source["purpose"] != "input"
            or source["device_id"] != command["device_id"]
        ):
            return None
        if command["action"] == "read":
            target = command["target"]
            item = u.one("input_items", id=target.get("input_id"), run_id=run["id"])
            if (
                not item
                or item["status"] != "acquiring"
                or item["source_id"] != source["id"]
            ):
                return None
    return job


def claimable(u: UnitOfWork, command: dict, *, allow_company: bool = False) -> bool:
    if command["status"] != "pending" or not command["source_id"]:
        return False
    source = owned_source(u, command["owner_id"], command["source_id"])
    job = _command_job(u, command, allow_company=allow_company)
    if (
        not source
        or not job
        or source["status"] != "active"
        or source["device_id"] != command["device_id"]
    ):
        return False
    if job["status"] == "blocked":
        return True
    return (
        job["status"] == "unknown"
        and job["kind"] == "store_backup"
        and command["action"] == "check"
        and bool(command["target"].get("original_command_id"))
        and utc(command["created_at"]) + timedelta(minutes=2) > u.timestamp
    )


def pc_command_dto(u: UnitOfWork, command_id: str) -> dict:
    """최신 명령 상태를 API 응답 형식으로 반환한다."""
    return dto("PcCommand", u.get("pc_commands", command_id))


def pending_commands(
    u: UnitOfWork, actor: str, *, allow_company: bool = True, **filters: str
) -> list[dict]:
    return [
        dto("PcCommand", row)
        for row in u.rows("pc_commands", owner_id=actor, status="pending", **filters)
        if claimable(u, row, allow_company=allow_company)
    ]


def listing(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    active_device(u, a, p["device_id"])
    return page(
        pending_commands(u, a, device_id=p["device_id"], allow_company=True),
        q,
    )


def _authorize_command_job(u: UnitOfWork, actor: str, command_id: str) -> dict:
    original = u.owner("pc_commands", command_id, actor)
    job = _command_job(u, original, allow_company=True, lock=True)
    require(job is not None, "RESOURCE_NOT_FOUND", 404)
    return job


def claim(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    active_device(u, a, b["device_id"])
    j = _authorize_command_job(u, a, p["command_id"])
    c = u.owner("pc_commands", p["command_id"], a, lock=True)
    s = owned_source(u, a, c["source_id"])
    require(
        s["status"] == "active"
        and c["device_id"] == b["device_id"]
        and c["status"] == "pending",
        "PC_COMMAND_CONFLICT",
    )
    require(
        claimable(u, c, allow_company=bool(j["owner_company_id"])),
        "PC_COMMAND_CONFLICT",
    )
    r = (
        u.owner("workflow_runs", j["run_id"], a)
        if j["run_id"] and not j["owner_company_id"]
        else None
    )
    require(not r or r["status"] not in {"ended", "approved"}, "INVALID_STATE")
    token = secrets.token_urlsafe(32)
    u.change(
        "pc_commands",
        {"id": c["id"]},
        status="claimed",
        claim_token_digest=token_digest(token),
        claim_until=u.timestamp + timedelta(minutes=2),
    )
    return {
        "command": pc_command_dto(u, c["id"]),
        "claim_token": token,
    }


def safe_path(path: str) -> bool:
    parts = path.split("/")
    return 0 < len(parts) <= 6 and all(
        x
        and not x.startswith(".")
        and "\\" not in x
        and ":" not in x
        and "\x00" not in x
        for x in parts
    )


def authorize_result(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> tuple[dict, dict, dict]:
    active_device(u, a, b["device_id"])
    j = _authorize_command_job(u, a, p["command_id"])
    c = u.owner("pc_commands", p["command_id"], a, lock=True)
    require(
        c["status"] == "claimed"
        and c["device_id"] == b["device_id"]
        and utc(c["claim_until"]) > u.timestamp
        and hmac.compare_digest(
            c["claim_token_digest"], token_digest(b["claim_token"])
        ),
        "PC_COMMAND_CONFLICT",
    )
    s = owned_source(u, a, c["source_id"])
    require(s["status"] == "active", "PC_PERMISSION_REVOKED")
    return c, s, j


def claimed_storage_file(
    u: UnitOfWork, actor: str, ref: dict, *, claim_token: str | None = None
) -> bool:
    """Only the currently authorized PC command can fetch its approved file."""
    for command in u.rows(
        "pc_commands", owner_id=actor, action="write", status="claimed"
    ):
        if (
            command["target"].get("file_ref_id") != ref["id"]
            or utc(command["claim_until"]) <= u.timestamp
            or (
                claim_token is not None
                and not hmac.compare_digest(
                    command["claim_token_digest"], token_digest(claim_token)
                )
            )
        ):
            continue
        job = _command_job(u, command, allow_company=True)
        if (
            not job
            or job["kind"] != "store_backup"
            or job["owner_company_id"] != ref["owner_company_id"]
        ):
            continue
        source = owned_source(u, actor, command["source_id"])
        device = device_for_user(u, actor, command["device_id"])
        if (
            source["status"] == "active"
            and source["kind"] == "pc"
            and source["purpose"] == "output"
            and source["device_id"] == command["device_id"]
            and device
            and device["revoked_at"] is None
        ):
            return True
    return False


def company_pc_source_access(
    u: UnitOfWork, actor: str, company_id: str, source_id: str
) -> bool:
    """Authorize company PC designation metadata, never PC command execution."""
    from app.modules.auth import active_user_by_id, companies
    from app.platform.storage.company_grants import readable

    try:
        companies.authorize(u, company_id, actor)
    except AppError:
        return False

    source = u.one("sources", id=source_id)
    if (
        not source
        or source["status"] != "active"
        or source["kind"] != "pc"
        or source["purpose"] != "input"
    ):
        return False
    owner_membership = companies.membership(u, company_id, source["user_id"])
    device = device_for_user(u, source["user_id"], source["device_id"])
    if (
        owner_membership is None
        or not owner_membership["active"]
        or active_user_by_id(u, source["user_id"]) is None
        or device is None
        or device["revoked_at"] is not None
    ):
        return False

    if readable(u, company_id, "source", source_id, actor):
        return True

    for run in u.rows(
        "workflow_runs", owner_company_id=company_id, assignee_user_id=actor
    ):
        if run["status"] in {"ended", "approved"}:
            continue
        if source_id not in (run.get("settings_snapshot") or {}).get("source_ids", []):
            continue
        try:
            run_access(u, run["id"], actor)
        except AppError:
            continue
        return True
    return False


def finish_collection_command(
    u: UnitOfWork, command: dict, job: dict, body: dict, code: str | None
) -> None:
    finish_claim(u, command["id"], body)
    outcome = body["outcome"]
    u.change(
        "jobs",
        {"id": job["id"]},
        status=outcome,
        error_code=None if outcome == "succeeded" else code,
    )


def fail_collection_command(u: UnitOfWork, run_id: str) -> None:
    u.change(
        "workflow_runs",
        {"id": run_id},
        status="blocked",
        blocked_stage="input_collection",
    )


OPERATIONS = {"listPcCommands": listing, "claimPcCommand": claim}
