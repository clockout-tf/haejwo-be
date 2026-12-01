"""Route authenticated PC effects to the module owning their result."""

from pathlib import PurePosixPath

from app.bootstrap import Runtime
from app.core.contracts import dto
from app.core.exceptions import AppError, require
from app.modules.document import current
from app.modules.document import pc_result as track_pc_result
from app.modules.settings import time_value
from app.modules.workflow import (
    authorize_result,
    fail_collection_command,
    finish_collection_command,
    queue,
    safe_path,
)
from app.platform.database.store import UnitOfWork, utc
from app.platform.storage.files import prepare_object, sha


def read_context(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict | None:
    c, s, j = authorize_result(u, a, b, p, q, app)
    if c["action"] != "read" or b["outcome"] != "succeeded":
        return None
    require(s["purpose"] == "input", "PC_COMMAND_CONFLICT")
    if j["kind"] == "track_document":
        doc, source = current(u, j)
        require(
            c["source_id"] == source["id"] and c["target"]["document_id"] == doc["id"]
        )
        locator = doc["external_id"]
    else:
        run = u.owner("workflow_runs", j["run_id"], a)
        require(
            run["generation_input_snapshot"] is None
            and run["status"] in {"collecting", "blocked"}
        )
        item = u.get("input_items", c["target"]["input_id"])
        require(
            item["status"] == "acquiring"
            and item["run_id"] == run["id"]
            and item["source_id"] == s["id"],
            "PC_COMMAND_CONFLICT",
        )
        locator = c["target"]["relative_locator"]
    ids = b.get("upload_ids", [])
    files = b.get("files", [])
    require(len(ids) == len(files) == 1, "VALIDATION_ERROR", 422)
    upload = u.owner("upload_reservations", ids[0], a)
    require(
        upload["purpose"] == "pc_result"
        and upload["target_id"] == c["id"]
        and upload["status"] == "staged"
        and safe_path(locator)
        and files[0]["relative_locator"] == locator
        and files[0].get("sha256") == upload["sha256"]
        and files[0]["size_bytes"] == upload["actual_bytes"],
        "INVALID_CONTENT",
        422,
    )
    return upload


def perform_read(
    app: Runtime, upload: dict | None
) -> tuple[dict, bytes, str, dict] | None:
    if upload is None:
        return None
    data = app.storage.read(upload["staged_object_key"])
    require(
        sha(data) == upload["sha256"] and len(data) == upload["actual_bytes"],
        "INVALID_CONTENT",
        422,
    )
    text = app.adapters.extract(data, upload["filename"], upload["media_type"])
    return upload, data, text, prepare_object(app.storage, data)


def result(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    prepared: tuple[dict, bytes, str, dict] | None = None,
) -> dict:
    c, s, j = authorize_result(u, a, b, p, q, app)
    if c["action"] == "write":
        require(s["purpose"] == "output" and j["kind"] == "store_backup")
        from app.modules.delivery import pc_result as delivery_pc_result

        delivery_pc_result(u, j, c, b)
        return dto("PcCommand", u.get("pc_commands", c["id"]))
    if c["action"] == "check" and j["kind"] == "store_backup":
        require(s["purpose"] == "output")
        from app.modules.delivery import pc_reconcile_result

        pc_reconcile_result(u, j, c, b)
        return dto("PcCommand", u.get("pc_commands", c["id"]))
    if c["action"] == "check" and j["kind"] == "check_backup":
        require(s["purpose"] == "output")
        from app.modules.delivery import pc_check_result
        from app.modules.lifecycle import owned_backup_check, update_backup_check

        check_id, facts = pc_check_result(u, j, c, b, owned_backup_check)
        from app.modules.workflow import finish_pc_backup_check

        update_backup_check(u, check_id, facts)
        finish_pc_backup_check(u, j["id"], check_id)
        u.bump(j["owner_id"])
        return dto("PcCommand", u.get("pc_commands", c["id"]))
    if c["action"] == "read" and j["kind"] == "track_document":
        track_pc_result(u, j, c, b, app, prepared=prepared)
        return dto("PcCommand", u.get("pc_commands", c["id"]))
    r = u.owner("workflow_runs", j["run_id"], a, lock=True)
    require(
        r["generation_input_snapshot"] is None
        and r["status"] in {"collecting", "blocked"}
    )
    files = b.get("files", [])
    require(
        all(safe_path(f["relative_locator"]) for f in files), "VALIDATION_ERROR", 422
    )
    outcome = b["outcome"]
    target = c["target"]
    code = b.get("error_code", "SOURCE_COLLECTION_FAILED")
    if outcome == "succeeded" and c["action"] == "list":
        title_query = r["settings_snapshot"].get("title_query", "").strip().casefold()
        matches = [
            f
            for f in files
            if title_query in PurePosixPath(f["relative_locator"]).name.casefold()
            and PurePosixPath(f["relative_locator"]).suffix.lower()
            in {".txt", ".pdf", ".docx"}
            and r["period_start"] <= utc(time_value(f["modified_at"])) < r["period_end"]
        ]
        count = len(
            [
                i
                for i in u.rows("input_items", run_id=r["id"])
                if i["status"] != "excluded"
            ]
        )
        require(count + len(matches) <= 20, "FILE_COUNT_LIMIT", 413)
        for f in matches:
            path = f["relative_locator"]
            from app.modules.document import add_pc_input

            i = add_pc_input(u, r["id"], s["id"], path, f["filename"])
            if i:
                queue(u, r, s, "read", {"relative_locator": path, "input_id": i["id"]})
    elif c["action"] == "read":
        i = u.get("input_items", target["input_id"], lock=True)
        require(
            i["status"] == "acquiring"
            and i["run_id"] == r["id"]
            and i["source_id"] == s["id"],
            "PC_COMMAND_CONFLICT",
        )
        if outcome == "succeeded":
            ids = b.get("upload_ids", [])
            require(len(ids) == len(files) == 1, "VALIDATION_ERROR", 422)
            upload = u.owner("upload_reservations", ids[0], a, lock=True)
            require(
                upload["purpose"] == "pc_result"
                and upload["target_id"] == c["id"]
                and upload["status"] == "staged"
                and files[0]["relative_locator"] == target["relative_locator"]
                and files[0].get("sha256") == upload["sha256"],
                "INVALID_CONTENT",
                422,
            )
            from app.modules.document import (
                complete_document_input,
                parse_source_modified_at,
                persist_document,
            )

            require(
                prepared is not None
                and prepared[0] == upload
                and files[0]["size_bytes"] == upload["actual_bytes"],
                "INVALID_CONTENT",
                422,
            )
            _, data, text, obj = prepared
            v = persist_document(
                u,
                app,
                i,
                r,
                data,
                upload["filename"],
                upload["media_type"],
                upload,
                prepared_text=text,
                prepared_object=obj,
                source_modified_at=parse_source_modified_at(
                    files[0].get("modified_at")
                ),
            )
            complete_document_input(u, i["id"], v["id"])
        else:
            from app.modules.document import fail_input

            fail_input(u, i["id"], code)
    elif outcome != "succeeded":
        fail_collection_command(u, r["id"])
    else:
        raise AppError("INVALID_STATE", 409)
    finish_collection_command(u, c, j, b, code)
    from app.use_cases.input_flow import finalize_collection

    finalize_collection(u, r, app)
    return dto("PcCommand", u.get("pc_commands", c["id"]))


OPERATIONS = {"submitPcResult": result}
