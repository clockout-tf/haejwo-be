"""Route authenticated PC effects to the module owning their result."""

from dataclasses import dataclass
from pathlib import PurePosixPath

from app.bootstrap import Runtime
from app.core.exceptions import AppError, require
from app.modules.document import current, input_format, input_item_by_id, inputs_for_run
from app.modules.document import pc_result as track_pc_result
from app.modules.settings import template_by_id, time_value
from app.modules.workflow import (
    authorize_result,
    automatic_role_mappings_for_source,
    fail_collection_command,
    finish_collection_command,
    pc_command_dto,
    queue,
    run_access,
    safe_path,
)
from app.platform.database.store import UnitOfWork, utc
from app.platform.storage.files import (
    clear_staged_object,
    prepare_object,
    settle_reservation,
    sha,
    upload_reservation,
)


@dataclass(frozen=True)
class FailedPcRead:
    upload_id: str
    code: str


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
        run = run_access(u, j["run_id"], a, write=True)
        require(
            run["generation_input_snapshot"] is None
            and run["status"] in {"collecting", "blocked"}
        )
        item = input_item_by_id(u, c["target"]["input_id"])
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
    upload = upload_reservation(u, ids[0], a)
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
) -> tuple[dict, bytes, str, dict] | FailedPcRead | None:
    if upload is None:
        return None
    data = app.storage.read(upload["staged_object_key"])
    require(
        sha(data) == upload["sha256"] and len(data) == upload["actual_bytes"],
        "INVALID_CONTENT",
        422,
    )
    try:
        text = app.adapters.extract(data, upload["filename"], upload["media_type"])
    except AppError as error:
        if error.status != 422 or error.info["code"] not in {
            "EXTRACTION_FAILED",
            "UNSUPPORTED_FORMAT",
        }:
            raise
        return FailedPcRead(upload["id"], error.info["code"])
    return upload, data, text, prepare_object(app.storage, data)


def result(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    prepared: tuple[dict, bytes, str, dict] | FailedPcRead | None = None,
) -> dict:
    c, s, j = authorize_result(u, a, b, p, q, app)
    if isinstance(prepared, FailedPcRead):
        upload = read_context(u, a, b, p, q, app)
        require(upload and upload["id"] == prepared.upload_id, "INVALID_CONTENT", 422)
        upload = upload_reservation(u, upload["id"], a, lock=True)
        settle_reservation(u, upload, "released")
        clear_staged_object(u, app.storage, upload)
        b = {
            "device_id": b["device_id"],
            "claim_token": b["claim_token"],
            "outcome": "failed",
            "error_code": prepared.code,
        }
        prepared = None
    if c["action"] == "write":
        require(s["purpose"] == "output" and j["kind"] == "store_backup")
        from app.modules.delivery import pc_result as delivery_pc_result

        delivery_pc_result(u, j, c, b)
        return pc_command_dto(u, c["id"])
    if c["action"] == "check" and j["kind"] == "store_backup":
        require(s["purpose"] == "output")
        from app.modules.delivery import pc_reconcile_result

        pc_reconcile_result(u, j, c, b)
        return pc_command_dto(u, c["id"])
    if c["action"] == "check" and j["kind"] == "check_backup":
        require(s["purpose"] == "output")
        from app.modules.delivery import pc_check_result
        from app.modules.lifecycle import owned_backup_check, update_backup_check

        check_id, facts = pc_check_result(u, j, c, b, owned_backup_check)
        from app.modules.workflow import finish_pc_backup_check

        update_backup_check(u, check_id, facts)
        finish_pc_backup_check(u, j["id"], check_id)
        u.bump(j["owner_id"])
        return pc_command_dto(u, c["id"])
    if c["action"] == "read" and j["kind"] == "track_document":
        track_pc_result(u, j, c, b, app, prepared=prepared)
        return pc_command_dto(u, c["id"])
    r = run_access(u, j["run_id"], a, write=True)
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
        mappings = automatic_role_mappings_for_source(r, s["id"])
        role_formats = _role_formats(u, r) if mappings else {}
        title_query = r["settings_snapshot"].get("title_query", "").strip().casefold()
        by_locator: dict[str, dict] = {}
        for file in files:
            locator = file["relative_locator"]
            filename = PurePosixPath(file.get("filename") or locator).name
            if not (
                r["period_start"]
                <= utc(time_value(file["modified_at"]))
                < r["period_end"]
            ):
                continue
            if mappings:
                matches_mapping = any(
                    mapping["title_query"].strip().casefold() in filename.casefold()
                    and _file_format_matches(
                        filename, role_formats.get(mapping["role_id"], set())
                    )
                    for mapping in mappings
                )
                if not matches_mapping:
                    continue
            elif title_query not in filename.casefold() or PurePosixPath(
                filename
            ).suffix.lower() not in {".txt", ".pdf", ".docx"}:
                continue
            by_locator.setdefault(locator, file)
        matches = list(by_locator.values())
        count = len(
            [i for i in inputs_for_run(u, r["id"]) if i["status"] != "excluded"]
        )
        require(count + len(matches) <= 20, "FILE_COUNT_LIMIT", 413)
        for f in matches:
            path = f["relative_locator"]
            from app.modules.document import add_pc_input

            i = add_pc_input(u, r["id"], s["id"], path, f["filename"])
            if i:
                queue(u, r, s, "read", {"relative_locator": path, "input_id": i["id"]})
    elif c["action"] == "read":
        i = input_item_by_id(u, target["input_id"], lock=True)
        require(
            i["status"] == "acquiring"
            and i["run_id"] == r["id"]
            and i["source_id"] == s["id"],
            "PC_COMMAND_CONFLICT",
        )
        if outcome == "succeeded":
            ids = b.get("upload_ids", [])
            require(len(ids) == len(files) == 1, "VALIDATION_ERROR", 422)
            upload = upload_reservation(u, ids[0], a, lock=True)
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
            company_pc_policy_snapshot = (j.get("input_ref") or {}).get(
                "company_pc_policy_snapshot", {}
            )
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
                expected_company_pc_designation_version=(
                    company_pc_policy_snapshot.get("designation_version")
                ),
                expected_company_pc_policy_version=(
                    company_pc_policy_snapshot.get("classification_policy_version")
                ),
            )
            from app.modules.classification import authorize_resource_access

            authorize_resource_access(u, a, "document", v["document_id"], "read")
            complete_document_input(u, i["id"], v["id"])
        else:
            from app.modules.document import fail_input

            fail_input(u, i["id"], code)
    elif outcome != "succeeded":
        fail_collection_command(u, r["id"])
    else:
        raise AppError("INVALID_STATE", 409)
    finish_collection_command(u, c, j, b, code)
    from app.use_cases.input_flow import (
        assign_unique_automatic_input_roles,
        finalize_collection,
    )

    assign_unique_automatic_input_roles(u, r)
    finalize_collection(u, r, app)
    return pc_command_dto(u, c["id"])


def _role_formats(u: UnitOfWork, run: dict) -> dict[str, set[str]]:
    if not run["template_id"]:
        return {}
    template = template_by_id(
        u,
        run["template_id"],
        run["owner_id"],
        company_id=run["owner_company_id"],
    )
    plan = template["schema"].get("calculation_plan") or {}
    roles = plan.get("input_roles") or template["schema"].get("input_roles", [])
    return {role["id"]: set(role.get("formats", [])) for role in roles}


def _file_format_matches(filename: str, formats: set[str]) -> bool:
    try:
        return input_format(filename, "application/octet-stream") in formats
    except AppError as error:
        if error.status == 422:
            return False
        raise


OPERATIONS = {"submitPcResult": result}
