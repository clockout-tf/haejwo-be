"""승인된 PDF와 서명 백업을 실제 지정 폴더에 저장한다.
파일별 성공은 DB에 확정한 뒤 다음 외부 효과로 진행한다.
"""

from __future__ import annotations

from datetime import timedelta as timedelta
from typing import TYPE_CHECKING, Any, Callable

from app.core.exceptions import AppError, require
from app.modules.auth import integration
from app.modules.report import revision_by_id
from app.modules.review import approval_by_id
from app.modules.settings import owned_source
from app.modules.workflow import (
    company_pc_jobs,
    invalidate_job,
    job_actor,
    job_by_id,
    owned_pc_command,
    pc_commands_for_job,
    record_storage_outcome,
    revoke_company_pc_commands,
)
from app.platform.storage.files import (
    blob_for_ref,
    fetch_refs,
    file_access,
    file_ref_by_id,
    owned_file_ref,
    read_ref,
    read_snapshot,
    ref_snapshot,
    sha,
)

if TYPE_CHECKING:
    from app.bootstrap import Runtime
    from app.platform.database.store import UnitOfWork

ROLES = {
    "pdf": ("pdf_ref_id", "pdf"),
    "json": ("json_ref_id", "json"),
    "manifest": ("manifest_ref_id", "manifest.json"),
}

# Database rows and JSON payloads are decoded dynamically by UnitOfWork.
Row = dict[str, Any]
StorageFacts = tuple[Row, Row, str, str, tuple[Any, ...]]
PreparedItem = tuple[StorageFacts, str | None]


def name_for(revision_id: str, role: str) -> str:
    return f"haejwo-{revision_id}.{ROLES[role][1]}"


def _output_source(u: UnitOfWork, job: Row, task: Row, approval: Row) -> Row:
    source = owned_source(u, job_actor(job), task["source_id"])
    require(
        source["purpose"] == "output" and source["status"] == "active",
        "SOURCE_ACCESS_FAILED",
        422,
    )
    if job.get("owner_company_id"):
        pinned = approval["snapshot"].get("pc_sender", {})
        require(
            source["kind"] == "pc"
            and pinned.get("user_id") == job_actor(job)
            and source["id"] in pinned.get("source_ids", []),
            "APPROVAL_OUTPUT_MISMATCH",
        )
    return source


def _storage_ref(u: UnitOfWork, job: Row, ref_id: str) -> Row:
    if company_id := job.get("owner_company_id"):
        ref = file_ref_by_id(u, ref_id)
        require(ref["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
        return ref
    return owned_file_ref(u, ref_id, job["owner_id"])


def setup(
    u: UnitOfWork,
    j: Row,
    app: Runtime,
    backup_package_for_revision: Callable[..., Row | None],
) -> tuple[Row, Row, Row]:
    task = u.get("storage_tasks", j["target_id"], lock=True)
    ap = approval_by_id(u, task["approval_id"])
    v = revision_by_id(u, ap["revision_id"], owner_id=j["owner_id"])
    from app.modules.delivery.service import authorize_approved_snapshot

    authorize_approved_snapshot(u, j)
    from app.modules.review import require_warning_acknowledgement

    require_warning_acknowledgement(u, ap["review_request_id"], v, point="storage")
    source = _output_source(u, j, task, ap)
    company_id = j.get("owner_company_id")
    if company_id:
        require(v["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
        pkg = backup_package_for_revision(u, v["id"], None, company_id=company_id)
    else:
        pkg = backup_package_for_revision(u, v["id"], j["owner_id"])
    require(pkg is not None, "INVALID_STATE")
    for role, (field, _) in ROLES.items():
        ref = _storage_ref(u, j, pkg[field])
        old = u.one("storage_items", storage_task_id=task["id"], role=role)
        if not old:
            u.add(
                "storage_items",
                storage_task_id=task["id"],
                file_ref_id=ref["id"],
                role=role,
                status="pending",
            )
    u.change("storage_tasks", {"id": task["id"]}, status="writing", error_code=None)
    return task, v, source


def prepare_item(
    u: UnitOfWork,
    j: Row,
    app: Runtime,
    item_id: str,
    backup_package_for_revision: Callable[..., Row | None],
) -> PreparedItem | None:
    task, v, source = setup(u, j, app, backup_package_for_revision)
    item = u.get("storage_items", item_id, lock=True)
    require(item["storage_task_id"] == task["id"])
    if item["status"] == "succeeded":
        return None
    ref = owned_file_ref(u, item["file_ref_id"], j["owner_id"])
    it = integration(u, j["owner_id"], "drive_write")
    require(it["id"] == source["integration_id"], "OAUTH_SCOPE_REQUIRED", 403)
    from app.modules.classification import authorize_resource_access

    authorize_resource_access(
        u,
        j.get("actor_user_id") or j["owner_id"],
        "report",
        v["report_id"],
        "export",
    )
    return (
        it,
        source,
        name_for(v["id"], item["role"]),
        ref["media_type"],
        ref_snapshot(u, ref),
    ), item["external_ref"]


def _prepared_item_matches(
    current: PreparedItem | None,
    expected_facts: StorageFacts,
    allowed_external_refs: set[str | None],
) -> bool:
    if current is None:
        return False
    facts, external_ref = current
    return (
        facts[0]["id"] == expected_facts[0]["id"]
        and facts[1:] == expected_facts[1:]
        and external_ref in allowed_external_refs
    )


def storage_refs(u: UnitOfWork, job: Row, task: Row) -> dict[str, tuple[Any, ...]]:
    return {
        item["id"]: ref_snapshot(u, _storage_ref(u, job, item["file_ref_id"]))
        for item in u.rows("storage_items", storage_task_id=task["id"])
    }


def queue_pc(
    u: UnitOfWork,
    j: Row,
    task: Row,
    v: Row,
    source: Row,
    app: Runtime,
    verified: Any,
) -> None:
    require(source["device_id"] is not None, "PC_OFFLINE")
    for item in u.rows("storage_items", storage_task_id=task["id"]):
        if item["status"] == "succeeded":
            continue
        ref = _storage_ref(u, j, item["file_ref_id"])
        data = read_ref(u, app.storage, ref, verified=verified)
        key = f"pc:store:{item['id']}:{j['recovery_round']}"
        if pc_commands_for_job(u, j["id"], command_key=key, live=False):
            continue
        target = {
            "relative_locator": name_for(v["id"], item["role"]),
            "file_ref_id": ref["id"],
            "sha256": sha(data),
            "size_bytes": len(data),
            "storage_item_id": item["id"],
        }
        from app.modules.workflow import queue_external_command

        queue_external_command(u, j, source, "write", key, target)
    from app.modules.workflow import handoff_to_pc

    handoff_to_pc(u, j)


def mark_pc_write_unknown(u: UnitOfWork, job: Row, item_id: str, code: str) -> None:
    item = u.one("storage_items", id=item_id, lock=True)
    if (
        item
        and item["storage_task_id"] == job["target_id"]
        and item["status"] != "succeeded"
    ):
        u.change("storage_items", {"id": item_id}, status="unknown")
        u.change(
            "storage_tasks", {"id": job["target_id"]}, status="unknown", error_code=code
        )


def refresh_pc_storage_status(
    u: UnitOfWork, job: Row, task: Row, code: str | None = "RESULT_UNKNOWN"
) -> None:
    error_code = code or "RESULT_UNKNOWN"
    states = {i["status"] for i in u.rows("storage_items", storage_task_id=task["id"])}
    status = (
        "unknown"
        if "unknown" in states
        else "writing"
        if states & {"pending", "writing"}
        else "failed"
        if "failed" in states
        else "succeeded"
        if states == {"succeeded"}
        else "writing"
    )
    u.change(
        "storage_tasks",
        {"id": task["id"]},
        status=status,
        error_code=error_code if status in {"failed", "unknown"} else None,
    )
    if status != "writing":
        record_storage_outcome(u, job, task["id"], status, error_code)
    elif job["status"] == "unknown":
        from app.modules.workflow import resume_pc_unstarted

        resume_pc_unstarted(u, job["id"])
    u.bump(job_actor(job))


def refresh_pc_job_storage_status(
    u: UnitOfWork, job: Row, code: str | None = "RESULT_UNKNOWN"
) -> None:
    """Worker job 기준으로 저장 작업을 찾아 외부 결과 상태를 갱신한다."""
    task = u.one("storage_tasks", id=job["target_id"], lock=True)
    if task:
        refresh_pc_storage_status(u, job, task, code)


def block_company_pc_storage(
    u: UnitOfWork,
    actor: str,
    *,
    company_id: str | None = None,
    source_id: str | None = None,
) -> None:
    require(company_id or source_id)
    for candidate in company_pc_jobs(u, actor, company_id):
        task = u.one("storage_tasks", id=candidate["target_id"], lock=True)
        if not task or (source_id and task["source_id"] != source_id):
            continue
        job = job_by_id(u, candidate["id"], lock=True)
        if job["status"] in {"succeeded", "cancelled"}:
            continue
        invalidate_job(u, job)
        revoke_company_pc_commands(u, job["id"])
        for command in pc_commands_for_job(u, job["id"], action="write"):
            if command["status"] == "unknown":
                mark_pc_write_unknown(
                    u, job, command["target"]["storage_item_id"], "RESULT_UNKNOWN"
                )
            elif command["status"] == "cancelled":
                item = u.get("storage_items", command["target"]["storage_item_id"])
                if item["status"] in {"pending", "writing"}:
                    u.change("storage_items", {"id": item["id"]}, status="failed")
        if u.rows("storage_items", storage_task_id=task["id"], status="unknown"):
            record_storage_outcome(u, job, task["id"], "unknown", "RESULT_UNKNOWN")
            invalidate_job(u, job_by_id(u, job["id"]))
        else:
            record_storage_failure(
                u,
                task["id"],
                "failed",
                "SOURCE_ACCESS_FAILED" if source_id else "ACCESS_DENIED",
            )


def pc_storage_item(u: UnitOfWork, job: Row, command: Row) -> tuple[Row, Row, Row]:
    task = u.get("storage_tasks", job["target_id"], lock=True)
    item = u.get("storage_items", command["target"]["storage_item_id"], lock=True)
    require(
        job["status"] in {"blocked", "unknown", "failed"}
        and item["storage_task_id"] == task["id"]
        and task["source_id"] == command["source_id"]
        and item["file_ref_id"] == command["target"]["file_ref_id"],
        "PC_COMMAND_CONFLICT",
    )
    if job.get("owner_company_id"):
        ref = _storage_ref(u, job, item["file_ref_id"])
    else:
        ref = file_access(u, job["owner_id"], item["file_ref_id"])
    blob = blob_for_ref(u, ref)
    require(blob["sha256"] == command["target"]["sha256"], "PC_COMMAND_CONFLICT")
    return task, item, blob


def pc_result(u: UnitOfWork, job: Row, command: Row, body: Row) -> None:
    task, item, blob = pc_storage_item(u, job, command)
    require(item["status"] != "succeeded", "PC_COMMAND_CONFLICT")
    files = body.get("files", [])
    outcome = body["outcome"]
    code = body.get("error_code", "SOURCE_COLLECTION_FAILED")
    if outcome == "succeeded":
        require(
            len(files) == 1
            and files[0]["relative_locator"] == command["target"]["relative_locator"]
            and files[0].get("sha256") == blob["sha256"]
            and files[0]["size_bytes"] == blob["size_bytes"],
            "INVALID_CONTENT",
            422,
        )
        u.change(
            "storage_items",
            {"id": item["id"]},
            status="succeeded",
            external_ref=files[0]["relative_locator"],
            verified_sha256=files[0]["sha256"],
            written_at=u.timestamp,
        )
    else:
        u.change("storage_items", {"id": item["id"]}, status=outcome)
    from app.modules.workflow import finish_claim

    finish_claim(u, command["id"], body)
    refresh_pc_storage_status(
        u, job, task, code if outcome != "unknown" else "RESULT_UNKNOWN"
    )


def queue_pc_reconciliation(u: UnitOfWork, job: Row) -> None:
    from app.modules.workflow import active_device

    task = u.get("storage_tasks", job["target_id"], lock=True)
    source = owned_source(u, job_actor(job), task["source_id"])
    require(
        source["kind"] == "pc"
        and source["purpose"] == "output"
        and source["status"] == "active",
        "RESULT_UNKNOWN",
    )
    active_device(u, job_actor(job), source["device_id"])
    pending = [
        c
        for c in pc_commands_for_job(u, job["id"])
        if c["action"] == "check" and c["status"] in {"pending", "claimed"}
    ]
    if pending:
        return
    require(
        job["reconcile_count"] < 3,
        "RESULT_UNKNOWN",
        409,
        "대조 횟수 상한에 도달했습니다.",
    )
    commands = [
        c
        for c in pc_commands_for_job(u, job["id"], action="write")
        if c["status"] == "unknown"
    ]
    count = job["reconcile_count"] + 1
    created = 0
    for command in commands:
        _, item, blob = pc_storage_item(u, job, command)
        if item["status"] != "unknown":
            continue
        target = {
            **command["target"],
            "size_bytes": blob["size_bytes"],
            "original_command_id": command["id"],
        }
        from app.modules.workflow import queue_external_command

        queue_external_command(
            u,
            job,
            source,
            "check",
            f"pc:reconcile:{item['id']}:{job['lease_epoch']}:{count}",
            target,
        )
        created += 1
    require(created > 0, "RESULT_UNKNOWN")
    from app.modules.workflow import record_pc_reconciliation

    record_pc_reconciliation(u, job["id"], count)


def pc_reconcile_result(u: UnitOfWork, job: Row, command: Row, body: Row) -> None:
    task, item, blob = pc_storage_item(u, job, command)
    original = owned_pc_command(
        u, command["target"]["original_command_id"], job_actor(job)
    )
    require(
        job["status"] == "unknown"
        and item["status"] == "unknown"
        and original["status"] == "unknown"
        and original["job_id"] == job["id"]
        and original["source_id"] == command["source_id"],
        "PC_COMMAND_CONFLICT",
    )
    files = body.get("files", [])
    require(
        len(files) <= 1
        and (
            not files
            or files[0]["relative_locator"] == command["target"]["relative_locator"]
        ),
        "INVALID_CONTENT",
        422,
    )
    matched = (
        body["outcome"] == "succeeded"
        and len(files) == 1
        and files[0].get("sha256") == blob["sha256"]
        and files[0]["size_bytes"] == blob["size_bytes"]
    )
    from app.modules.workflow import finish_claim

    finish_claim(u, command["id"], body)
    if matched:
        u.change(
            "storage_items",
            {"id": item["id"]},
            status="succeeded",
            external_ref=files[0]["relative_locator"],
            verified_sha256=blob["sha256"],
            written_at=u.timestamp,
        )
    refresh_pc_storage_status(u, job, task)


def execute_store(
    runtime: Runtime,
    j: Row,
    ensure_package: Callable[..., str],
    backup_package_for_revision: Callable[..., Row | None],
) -> None:
    from app.modules.workflow import live_job, renewal, success
    from app.platform.database.store import UnitOfWork

    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, j)
        task = u.get("storage_tasks", j["target_id"])
        ap = approval_by_id(u, task["approval_id"])
        from app.modules.delivery.service import authorize_approved_snapshot

        authorize_approved_snapshot(u, j)
        source = _output_source(u, j, task, ap)
        revision_id = ap["revision_id"]
    ensure_package(runtime, j, revision_id)
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, j)
        task, v, source = setup(u, j, runtime, backup_package_for_revision)
        refs = storage_refs(u, j, task)
        ids = list(refs)
    if source["kind"] == "pc":
        with renewal(runtime, j):
            verified = fetch_refs(runtime.storage, refs.values())
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            live_job(u, j)
            current_task, current_v, current_source = setup(
                u, j, runtime, backup_package_for_revision
            )
            require(
                current_source == source
                and current_v["id"] == v["id"]
                and storage_refs(u, j, current_task) == refs,
                "SOURCE_ACCESS_FAILED",
                422,
            )
            queue_pc(u, j, current_task, current_v, current_source, runtime, verified)
        return
    for item_id in ids:
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            live_job(u, j)
            prepared = prepare_item(u, j, runtime, item_id, backup_package_for_revision)
            if prepared is None:
                continue
            facts, external_ref = prepared
        with renewal(runtime, j):
            data = read_snapshot(runtime.storage, facts[-1])
        args = (facts[0], facts[1]["locator"], facts[2], facts[3], data)
        if not external_ref:
            # A read-only allocation is not a file creation effect. A failed
            # allocation can be recovered safely.
            try:
                with renewal(runtime, j):
                    external_ref = runtime.adapters.allocate_backup_id(*args)
            except AppError as exc:
                if exc.info["external_result"] == "unknown":
                    raise AppError(
                        "INTEGRATION_UNAVAILABLE",
                        503,
                        retryable=True,
                        external_result="not_started",
                    ) from None
                raise
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            live_job(u, j)
            fresh = prepare_item(u, j, runtime, item_id, backup_package_for_revision)
            require(
                _prepared_item_matches(fresh, facts, {None, external_ref}),
                "INVALID_STATE",
            )
            args = (fresh[0][0], facts[1]["locator"], facts[2], facts[3], data)
            u.change(
                "storage_items",
                {"id": item_id},
                status="writing",
                external_ref=external_ref,
            )
            from app.modules.workflow import record_external_effect_start

            record_external_effect_start(u, j["attempt_id"])
        with renewal(runtime, j):
            external = runtime.adapters.write_backup_file(*args, external_ref)
        if external != external_ref:
            raise AppError("RESULT_UNKNOWN", 409, external_result="unknown")
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            live_job(u, j)
            try:
                fresh = prepare_item(
                    u, j, runtime, item_id, backup_package_for_revision
                )
                require(
                    _prepared_item_matches(fresh, facts, {external_ref}),
                    "INVALID_STATE",
                )
            except AppError:
                raise AppError(
                    "RESULT_UNKNOWN", 409, external_result="unknown"
                ) from None
            u.change(
                "storage_items",
                {"id": item_id},
                status="succeeded",
                external_ref=external,
                verified_sha256=sha(args[-1]),
                written_at=u.timestamp,
            )
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, j)
        u.change(
            "storage_tasks", {"id": j["target_id"]}, status="succeeded", error_code=None
        )
        success(u, j, j["target_id"])


def backup_facts(
    expected_hash: str, actual_hash: str | None, *, verified: bool = True
) -> tuple[str, str]:
    if not verified:
        return "unverified", "unverified"
    if actual_hash is None:
        return "absent", "unverified"
    return "present", "match" if actual_hash == expected_hash else "mismatch"


def summarize_backup(facts: dict[str, tuple[str, str]]) -> dict[str, str]:
    """PDF 존재·해시·패키지 무결성·복원 가능성을 구분한다."""
    pdf, json_file, manifest = (
        facts.get(role, ("unverified", "unverified")) for role in ROLES
    )
    components = (pdf, json_file, manifest)
    complete = all(match == "match" for _, match in components)
    all_known = all(presence != "unverified" for presence, _ in components)
    all_present = all(presence == "present" for presence, _ in components)
    return {
        "pdf_presence": pdf[0],
        "byte_match": pdf[1],
        "json_presence": json_file[0],
        "manifest_presence": manifest[0],
        "integrity": "valid"
        if complete
        else "invalid"
        if all_present
        else "unverified",
        "restorability": "restorable"
        if complete
        else "not_restorable"
        if all_known
        else "unverified",
    }


def check_values(
    expected: dict[str, str], actual: dict[str, tuple[str, bytes] | None]
) -> dict[str, str]:
    return summarize_backup(
        {
            role: backup_facts(
                expected[role],
                sha(actual[role][1]) if actual[role] is not None else None,
            )
            for role in ROLES
        }
    )


def execute_check(
    runtime: Runtime,
    j: Row,
    ensure_package: Callable[..., str],
    record_backup_check: Callable[..., Row],
    owned_backup_package: Callable[..., Row],
) -> None:
    from app.modules.workflow import live_job, renewal, success
    from app.platform.database.store import UnitOfWork

    package_id = ensure_package(runtime, j, j["target_id"])
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, j)
        company_id = j.get("owner_company_id")
        v = revision_by_id(
            u, j["target_id"], owner_id=j["owner_id"] if not company_id else None
        )
        if company_id:
            require(v["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
        pkg = owned_backup_package(u, package_id, j["owner_id"], company_id=company_id)
        refs = {
            role: ref_snapshot(u, _storage_ref(u, j, pkg[field]))
            for role, (field, _) in ROLES.items()
        }
        sources = [
            owned_source(u, job_actor(j), sid) for sid in j["input_ref"]["source_ids"]
        ]
    require(
        all(
            source["purpose"] == "output" and source["status"] == "active"
            for source in sources
        ),
        "SOURCE_ACCESS_FAILED",
        422,
    )
    with renewal(runtime, j):
        for snapshot in refs.values():
            read_snapshot(runtime.storage, snapshot)
    expected = {role: snapshot[4] for role, snapshot in refs.items()}
    for source in sources:
        values = {
            k: "unverified"
            for k in (
                "pdf_presence",
                "byte_match",
                "json_presence",
                "manifest_presence",
                "integrity",
                "restorability",
            )
        }
        if source["kind"] == "drive" and source["status"] == "active":
            try:
                with runtime.engine.begin() as conn:
                    u = UnitOfWork(conn)
                    it = integration(u, job_actor(j), "drive_write")
                    require(
                        it["id"] == source["integration_id"],
                        "OAUTH_SCOPE_REQUIRED",
                        403,
                    )
                with renewal(runtime, j):
                    actual = {
                        r: runtime.adapters.read_backup_file(
                            it, source["locator"], name_for(v["id"], r)
                        )
                        for r in ROLES
                    }
                values = check_values(expected, actual)
            except AppError:
                pass
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            live_job(u, j)
            current = owned_source(u, job_actor(j), source["id"])
            require(
                current == source and current["status"] == "active",
                "SOURCE_ACCESS_FAILED",
                422,
            )
            revision_by_id(
                u,
                v["id"],
                owner_id=j["owner_id"] if not company_id else None,
            )
            if company_id:
                require(v["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
            fresh_pkg = owned_backup_package(
                u, package_id, j["owner_id"], company_id=company_id
            )
            require(
                {
                    role: ref_snapshot(u, _storage_ref(u, j, fresh_pkg[field]))
                    for role, (field, _) in ROLES.items()
                }
                == refs,
                "INVALID_STATE",
            )
            if source["kind"] == "drive" and values["integrity"] != "unverified":
                current_it = integration(u, job_actor(j), "drive_write")
                require(
                    current_it["id"] == source["integration_id"],
                    "OAUTH_SCOPE_REQUIRED",
                    403,
                )
            check = record_backup_check(
                u,
                pkg["id"],
                j["owner_id"],
                source["id"],
                v,
                values,
                company_id=company_id,
            )
            if source["kind"] == "pc" and source["device_id"]:
                for role in ROLES:
                    from app.modules.workflow import queue_external_command

                    queue_external_command(
                        u,
                        j,
                        source,
                        "check",
                        f"pc:backup-check:{check['id']}:{role}",
                        {
                            "relative_locator": name_for(v["id"], role),
                            "sha256": expected[role],
                            "backup_check_id": check["id"],
                            "role": role,
                        },
                    )
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, j)
        if pc_commands_for_job(u, j["id"], status="pending"):
            from app.modules.workflow import handoff_to_pc

            handoff_to_pc(u, j)
            u.bump(job_actor(j))
        else:
            success(u, j, None)


def pc_check_result(
    u: UnitOfWork,
    j: Row,
    c: Row,
    b: Row,
    owned_backup_check: Callable[..., Row],
) -> tuple[str, dict[str, str]]:
    check = owned_backup_check(
        u,
        c["target"]["backup_check_id"],
        j["owner_id"],
        company_id=j.get("owner_company_id"),
        lock=True,
    )
    require(
        check["source_id"] == c["source_id"] and check["revision_id"] == j["target_id"]
    )
    files = b.get("files", [])
    outcome = b["outcome"]
    if outcome == "succeeded":
        require(
            len(files) <= 1
            and (
                not files
                or (
                    files[0]["relative_locator"] == c["target"]["relative_locator"]
                    and files[0].get("sha256")
                )
            ),
            "INVALID_CONTENT",
            422,
        )
    from app.modules.workflow import finish_claim

    finish_claim(u, c["id"], b)
    rows = [
        x
        for x in pc_commands_for_job(u, j["id"])
        if x["target"].get("backup_check_id") == check["id"]
    ]
    facts = {}
    for command in rows:
        role = command["target"]["role"]
        files = (command["result"] or {}).get("files", [])
        verified = command["status"] == "succeeded"
        facts[role] = backup_facts(
            command["target"]["sha256"],
            files[0].get("sha256") if verified and files else None,
            verified=verified,
        )
    return check["id"], summarize_backup(facts)


def record_storage_failure(u: UnitOfWork, task_id: str, status: str, code: str) -> None:
    u.change("storage_tasks", {"id": task_id}, status=status, error_code=code)
    for item in u.rows("storage_items", storage_task_id=task_id, status="writing"):
        u.change("storage_items", {"id": item["id"]}, status=status)


def reconcile_drive_items(
    u: UnitOfWork, job: Row, observed: dict[str, tuple[str, str]]
) -> str:
    for item_id, (external, checksum) in observed.items():
        u.change(
            "storage_items",
            {"id": item_id},
            status="succeeded",
            external_ref=external,
            verified_sha256=checksum,
            written_at=u.timestamp,
        )
    states = {
        item["status"]
        for item in u.rows("storage_items", storage_task_id=job["target_id"])
    }
    if states & {"unknown", "writing"}:
        if observed:
            u.bump(job["owner_id"])
        return "unknown"
    if states != {"succeeded"}:
        can_continue = (
            states <= {"succeeded", "pending", "retry_wait"}
            and job["attempt_count"] < 3
        )
        status = "pending" if can_continue else "failed"
        u.change(
            "storage_tasks",
            {"id": job["target_id"]},
            status=status,
            error_code=None if can_continue else "JOB_TIMEOUT",
        )
        return status
    u.change(
        "storage_tasks", {"id": job["target_id"]}, status="succeeded", error_code=None
    )
    return "succeeded"
