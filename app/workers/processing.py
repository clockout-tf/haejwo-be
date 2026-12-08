"""장시간 처리의 읽기/실행/확정 경계.

DB 실행권을 갱신할 수 있도록 모델 및 문서 변환은 트랜잭션 밖에서 호출한다.
완료 단계는 입력·권한·실행 상태를 다시 검사한다.
"""

from collections.abc import Callable
from typing import Any

from app.bootstrap import Runtime
from app.core.contracts import digest
from app.core.exceptions import require
from app.modules import document, report, settings, workflow
from app.modules.report import SUPPORTED_GENERATION_PROMPT_VERSIONS
from app.modules.settings import template_asset_snapshot
from app.modules.transcription import (
    audio_snapshot,
    fixed_dictionary,
    recording_by_id,
    transcribe_job,
    transcript_by_id,
)
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import (
    file_ref_by_id,
    prepare_object,
    read_snapshot,
    sha,
    upload_reservation,
)
from app.use_cases.input_flow import finalize_collection, try_generation


def prepare_call(
    u: UnitOfWork,
    j: dict[str, Any],
    app: Runtime,
    *,
    lock_edit: bool = False,
) -> dict[str, Any]:
    kind = j["kind"]
    run = workflow.run_by_id(u, j["run_id"])
    require(run["status"] not in {"ended", "approved"})
    if kind == "generate_report":
        require(run["status"] == "generating")
        snapshot = run["generation_input_snapshot"]
        require(digest(snapshot) == digest(j["input_ref"]), "INVALID_STATE")
        template = settings.template_by_id(u, snapshot["template_id"], run["owner_id"])
        schema = settings.public_template_schema(template["schema"])
        require(
            template["version"] == snapshot["template_version"]
            and digest(schema) == snapshot["template_digest"],
            "INVALID_STATE",
        )
        require(
            app.config.generation_model == snapshot["generation_model"]
            and app.config.review_model == snapshot["review_model"]
            and snapshot["prompt_version"] in SUPPORTED_GENERATION_PROMPT_VERSIONS,
            "AI_PROVIDER_CONFIG_UNAVAILABLE",
            503,
        )
        return {
            "sources": report.sources(u, run),
            "template": schema,
            "template_definition": template["schema"],
            "template_assets": template_asset_snapshot(
                u, template["id"], run["owner_id"]
            ),
            "snapshot": snapshot,
        }
    if kind == "check_report":
        v = report.revision_by_id(u, j["target_id"])
        refs = []
        for ref in v["source_refs"]:
            if ref["kind"] == "document":
                version = document.version_by_id(u, ref["version_id"])
                require(
                    version["owner_id"] == j["owner_id"] and version["file_ref_id"],
                    "RESOURCE_NOT_FOUND",
                    404,
                )
                file_ref_by_id(u, version["file_ref_id"])
                require(
                    not ref.get("extraction_version")
                    or ref["extraction_version"] == version["extraction_version"],
                    "INVALID_CONTENT",
                    422,
                )
                text = (
                    version["extracted_text"]
                    if ref["locator"] == "본문"
                    else next(
                        (
                            b["text"]
                            for b in document.catalog(version)
                            if b["locator"] == ref["locator"]
                        ),
                        None,
                    )
                )
                require(text is not None, "INVALID_CONTENT", 422)
            else:
                transcript = transcript_by_id(u, ref["version_id"])
                rec = recording_by_id(u, transcript["recording_id"])
                require(rec["owner_id"] == j["owner_id"], "RESOURCE_NOT_FOUND", 404)
                from app.modules.transcription import transcript_catalog

                text = (
                    transcript["corrected_text"]
                    if ref["locator"] == "전사 구간"
                    else next(
                        (
                            b["text"]
                            for b in transcript_catalog(
                                transcript["segments"], rec["duration_ms"]
                            )
                            if b["locator"] == ref["locator"]
                        ),
                        None,
                    )
                )
                require(text is not None, "INVALID_CONTENT", 422)
            refs.append({**ref, "text": text})
        target = j["input_ref"]
        body = v["body"]
        if target.get("edit_session_id"):
            edit = report.owned_edit_session(
                u, target["edit_session_id"], j["owner_id"], lock=lock_edit
            )
            require(
                edit["status"] == "editing"
                and edit["run_id"] == run["id"]
                and edit["base_revision_id"] == v["id"],
                "INVALID_STATE",
            )
            require(
                edit["draft_version"] == target["draft_version"],
                "DRAFT_VERSION_CONFLICT",
            )
            body = edit["draft_body"]["body"]
        if "body_digest" in target:
            require(digest(body) == target["body_digest"], "DRAFT_VERSION_CONFLICT")
        model = (
            target.get("review_model")
            or (v["model_meta"] or {}).get("review_model")
            or app.config.review_model
        )
        require(model == app.config.review_model, "AI_PROVIDER_CONFIG_UNAVAILABLE", 503)
        if "section_ids" in target:
            body = {
                **body,
                "sections": [
                    s for s in body["sections"] if s["id"] in target["section_ids"]
                ],
                # 후속 업무에는 섹션 식별자가 없어 부분 재검수 범위를 판정할 수 없다.
                "followups": [],
            }
        return {"sources": refs, "body": body, "review_model": model}
    if kind == "transcribe":
        r = recording_by_id(u, j["target_id"])
        require(r["status"] == "ready")
        chunks = audio_snapshot(u, r)
        fixed = j["input_ref"]
        require(
            "dictionary_version_id" in fixed
            and fixed.get("model_id") == app.config.stt_model,
            "INVALID_STATE",
        )
        dictionary = fixed["dictionary_version_id"]
        entries = fixed_dictionary(u, r["owner_id"], dictionary)
        terms = list(dict.fromkeys(entry["standard_form"] for entry in entries))
        return {
            "chunks": chunks,
            "container": r["container"],
            "codec": r["codec"],
            "dictionary": dictionary,
            "terms": terms,
        }
    if j["input_ref"].get("discover"):
        from app.modules.auth import integration

        source = settings.owned_source(u, run["owner_id"], j["target_id"])
        require(source["status"] == "active" and source["purpose"] == "input")
        integ = integration(u, run["owner_id"], "drive_read")
        require(integ["id"] == source["integration_id"], "OAUTH_SCOPE_REQUIRED", 403)
        return {
            "source": source,
            "integration": integ,
            "start": run["period_start"],
            "end": run["period_end"],
            "title_query": run["settings_snapshot"].get("title_query", ""),
        }
    item = document.input_item_by_id(u, j["target_id"])
    require(item["status"] == "acquiring" and run["generation_input_snapshot"] is None)
    if kind == "extract_document":
        upload = upload_reservation(u, j["input_ref"]["upload_id"], j["owner_id"])
        require(upload["status"] == "staged" and upload["id"] == item["upload_id"])
        return {
            "upload": upload,
            "name": upload["filename"],
            "media": upload["media_type"],
        }
    source = settings.owned_source(u, run["owner_id"], item["source_id"])
    require(source["status"] == "active" and source["purpose"] == "input")
    from app.modules.auth import integration

    integ = integration(u, run["owner_id"], "drive_read")
    require(integ["id"] == source["integration_id"], "OAUTH_SCOPE_REQUIRED", 403)
    return {"source": source, "integration": integ, "external_id": item["external_id"]}


def perform_call(
    j: dict[str, Any],
    prepared: dict[str, Any],
    app: Runtime,
    *,
    generation_template: dict | None = None,
    on_request_started: Callable[[], None] | None = None,
) -> Any:
    kind = j["kind"]
    p = prepared
    if kind == "generate_report":
        if not j.get("ai_adapter_selected", False):
            return app.adapters.generate(p["sources"], generation_template)
        return app.adapters.generate(
            p["sources"],
            generation_template,
            prompt_version=p["snapshot"]["prompt_version"],
            on_request_started=on_request_started,
        )
    if kind == "check_report":
        if not j.get("ai_adapter_selected", False):
            return app.adapters.check(p["body"], p["sources"])
        return app.adapters.check(
            p["body"], p["sources"], on_request_started=on_request_started
        )
    if kind == "transcribe":
        from app.modules.transcription.audio import prepare_audio

        raw = b"".join(
            read_snapshot(app.storage, chunk["file_snapshot"]) for chunk in p["chunks"]
        )
        data, container, compressed, codec_info = prepare_audio(
            raw, p["codec"], p["container"]
        )
        segments = app.adapters.transcribe(data, container, p["terms"])
        # Byte loss during the provider call must still block final acceptance.
        for chunk in p["chunks"]:
            read_snapshot(app.storage, chunk["file_snapshot"])
        prepared_object = (
            prepare_object(app.storage, compressed) if compressed is not None else None
        )
        return segments, compressed, codec_info, prepared_object
    if j["input_ref"].get("discover"):
        args = (p["integration"], p["source"]["locator"], p["start"], p["end"])
        return (
            app.adapters.discover(*args, p["title_query"])
            if p["title_query"]
            else app.adapters.discover(*args)
        )
    if kind == "extract_document":
        data = app.storage.read(p["upload"]["staged_object_key"])
        require(sha(data) == p["upload"]["sha256"], "INVALID_CONTENT", 422)
        name, media = p["name"], p["media"]
        modified_at = None
    else:
        data, name, media, modified_at = app.adapters.collect(
            p["integration"], p["source"]["locator"], p["external_id"]
        )
    text = app.adapters.extract(data, name, media)
    return data, name, media, text, prepare_object(app.storage, data), modified_at


def finish_call(
    u: UnitOfWork,
    j: dict[str, Any],
    app: Runtime,
    prepared: dict[str, Any],
    result: Any,
) -> str | None:
    kind = j["kind"]
    draft_recheck = kind == "check_report" and bool(
        j["input_ref"].get("edit_session_id")
    )
    run = workflow.run_by_id(u, j["run_id"], lock=not draft_recheck)
    require(run["status"] not in {"ended", "approved"})
    if kind in {"generate_report", "check_report"}:
        require(
            digest(prepare_call(u, j, app, lock_edit=draft_recheck))
            == digest(prepared),
            "INVALID_STATE",
        )
        if kind == "generate_report":
            return report.generate_job(u, j, app, result, prepared)
        from app.modules.report.content_warnings import (
            detect_content_warnings,
            parse_allowed_domains,
        )

        allowed_domains = parse_allowed_domains(app.config.report_link_allowed_domains)
        findings = detect_content_warnings(
            prepared["body"], prepared["sources"], allowed_domains
        )
        return report.check_job(u, j, app, result, safety_findings=findings)
    if kind == "transcribe":
        recording = recording_by_id(u, j["target_id"], lock=True)
        require(
            recording["status"] == "ready"
            and recording["container"] == prepared["container"]
            and recording["codec"] == prepared["codec"]
            and audio_snapshot(u, recording) == prepared["chunks"],
            "INVALID_STATE",
        )
        segments, compressed, codec_info, prepared_object = result
        require(j["input_ref"].get("model_id") == app.config.stt_model, "INVALID_STATE")
        result_id = transcribe_job(
            u,
            j,
            app,
            segments,
            prepared["dictionary"],
            compressed,
            codec_info,
            prepared_object=prepared_object,
        )
        try_generation(u, run["id"], app)
        return result_id
    if j["input_ref"].get("discover"):
        from app.modules.document import register_discovered_inputs

        fresh = prepare_call(u, j, app)
        require(
            fresh["source"]["id"] == prepared["source"]["id"]
            and fresh["source"]["locator"] == prepared["source"]["locator"],
            "SOURCE_ACCESS_FAILED",
            422,
        )
        require(run["generation_input_snapshot"] is None)
        register_discovered_inputs(u, run, fresh["source"]["id"], result)
        finalize_collection(u, run, app, ignore_job=j["id"])
        return None
    item = document.input_item_by_id(u, j["target_id"], lock=True)
    require(item["status"] == "acquiring" and run["generation_input_snapshot"] is None)
    upload = None
    if kind == "extract_document":
        upload = upload_reservation(u, prepared["upload"]["id"], j["owner_id"])
        require(
            upload["status"] == "staged"
            and upload["id"] == item["upload_id"]
            and upload["sha256"] == prepared["upload"]["sha256"]
        )
    else:
        fresh = prepare_call(u, j, app)
        require(
            fresh["source"]["id"] == prepared["source"]["id"]
            and fresh["source"]["locator"] == prepared["source"]["locator"],
            "SOURCE_ACCESS_FAILED",
            422,
        )
    data, name, media, text, prepared_object, modified_at = result
    v = document.persist_document(
        u,
        app,
        item,
        run,
        data,
        name,
        media,
        upload,
        prepared_text=text,
        prepared_object=prepared_object,
        source_modified_at=modified_at,
    )
    from app.modules.document import complete_document_input

    complete_document_input(u, item["id"], v["id"])
    try_generation(u, run["id"], app)
    return v["id"]
