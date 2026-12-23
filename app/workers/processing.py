"""장시간 처리의 읽기/실행/확정 경계.

DB 실행권을 갱신할 수 있도록 모델 및 문서 변환은 트랜잭션 밖에서 호출한다.
완료 단계는 입력·권한·실행 상태를 다시 검사한다.
"""

from collections.abc import Callable
from time import monotonic
from typing import Any

from app.bootstrap import Runtime
from app.core.contracts import digest
from app.core.exceptions import AppError, require
from app.modules import document, report, settings, workflow
from app.modules.document import input_format
from app.modules.report import SUPPORTED_GENERATION_PROMPT_VERSIONS, flow_body
from app.modules.report.calculations import (
    CalculatedFacts,
    PreparedInput,
    calculate,
)
from app.modules.settings import template_asset_snapshot
from app.modules.transcription import (
    audio_snapshot,
    recording_access,
    recording_by_id,
    recording_dictionary,
    transcribe_job,
    transcript_by_id,
)
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import (
    file_access,
    file_ref_by_id,
    owned_file_ref,
    prepare_object,
    read_snapshot,
    ref_snapshot,
    sha,
    upload_reservation,
)
from app.use_cases.classification_flow import authorize_ai_job
from app.use_cases.input_flow import (
    assign_unique_automatic_input_roles,
    finalize_collection,
    try_generation,
)


def _pin_transcription_revision(u: UnitOfWork, job: dict, app: Runtime) -> dict:
    input_ref = job.get("input_ref")
    require(isinstance(input_ref, dict), "INVALID_STATE")
    require(input_ref.get("model_id") == app.config.stt_model, "INVALID_STATE")

    if input_ref.get("model_revision") is None:
        input_ref = {**input_ref, "model_revision": app.config.stt_model_revision}
        u.change("jobs", {"id": job["id"]}, input_ref=input_ref)
        job["input_ref"] = input_ref

    require(
        input_ref.get("model_revision") == app.config.stt_model_revision,
        "INVALID_STATE",
    )
    return input_ref


def _transcription_recording(
    u: UnitOfWork, job: dict, run: dict, *, lock: bool
) -> dict:
    company_id = job["owner_company_id"]
    if company_id:
        require(
            job["actor_user_id"] and run["owner_company_id"] == company_id,
            "RESOURCE_NOT_FOUND",
            404,
        )
        recording = recording_access(
            u, job["target_id"], job["actor_user_id"], write=True, lock=True
        )
    else:
        recording = recording_by_id(u, job["target_id"], lock=lock)
    require(
        recording["status"] == "ready"
        and recording["run_id"] == run["id"]
        and recording["owner_id"] == job["owner_id"]
        and recording["owner_company_id"] == company_id
    )
    return recording


def prepare_call(
    u: UnitOfWork,
    j: dict[str, Any],
    app: Runtime,
    *,
    lock_edit: bool = False,
) -> dict[str, Any]:
    kind = j["kind"]
    run = workflow.run_by_id(u, j["run_id"])
    require(run["status"] not in {"ended", "approved", "finalized"})
    if kind == "generate_report":
        require(run["status"] == "generating")
        snapshot = run["generation_input_snapshot"]
        require(digest(snapshot) == digest(j["input_ref"]), "INVALID_STATE")
        template = settings.template_by_id(
            u,
            snapshot["template_id"],
            run["owner_id"],
            company_id=run["owner_company_id"],
        )
        require(
            settings.new_template_allowed(template, enforce_catalog=True),
            "RESOURCE_NOT_FOUND",
            404,
        )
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
        prepared = {
            "sources": report.sources(u, run),
            "template": schema,
            "template_definition": template["schema"],
            "template_assets": template_asset_snapshot(
                u, template["id"], run["owner_id"], company_id=run["owner_company_id"]
            ),
            "snapshot": snapshot,
        }
        if schema.get("definition_format") == "flow_v2" and schema["calculation_plan"][
            "mode"
        ] in {"declarative", "domain"}:
            prepared["calculation"] = {
                "analysis_at": j["created_at"],
                "start": run["period_start"],
                "end": run["period_end"],
                "sources": _calculation_sources(u, run, snapshot["inputs"]),
                "scope_values": snapshot.get("scope_values", {}),
            }
        prepared["classification_policies"] = authorize_ai_job(
            u, j, external=app.config.uses_real_ai
        )
        return prepared
    if kind == "check_report":
        v = report.revision_by_id(u, j["target_id"])
        refs = []
        for ref in v["source_refs"]:
            if ref["kind"] == "document":
                version = document.version_by_id(u, ref["version_id"])
                require(
                    version["owner_id"] == j["owner_id"]
                    and version["owner_company_id"] == j["owner_company_id"]
                    and version["file_ref_id"],
                    "RESOURCE_NOT_FOUND",
                    404,
                )
                if j["owner_company_id"]:
                    company_ref = file_access(
                        u, j["actor_user_id"], version["file_ref_id"]
                    )
                    require(company_ref["owner_company_id"] == j["owner_company_id"])
                else:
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
                require(
                    rec["owner_id"] == j["owner_id"]
                    and rec["owner_company_id"] == j["owner_company_id"],
                    "RESOURCE_NOT_FOUND",
                    404,
                )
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
                u,
                target["edit_session_id"],
                j.get("actor_user_id") or j["owner_id"],
                lock=lock_edit,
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
        if target.get("edit_session_id") and flow_body.is_flow(v["body"]):
            body = flow_body.merge_edit(v["body"], body, report.flow_definition(u, v))
        model = (
            target.get("review_model")
            or (v["model_meta"] or {}).get("review_model")
            or app.config.review_model
        )
        require(model == app.config.review_model, "AI_PROVIDER_CONFIG_UNAVAILABLE", 503)
        from app.modules.report.flow_generation import review_view

        body = review_view(body)
        if "section_ids" in target:
            body = {
                **body,
                "sections": [
                    s for s in body["sections"] if s["id"] in target["section_ids"]
                ],
                # 후속 업무에는 섹션 식별자가 없어 부분 재검수 범위를 판정할 수 없다.
                "followups": [],
            }
        return {
            "sources": refs,
            "body": body,
            "review_model": model,
            "classification_policies": authorize_ai_job(
                u, j, external=app.config.uses_real_ai
            ),
        }
    if kind == "transcribe":
        r = _transcription_recording(u, j, run, lock=False)
        chunks = audio_snapshot(u, r)
        fixed = _pin_transcription_revision(u, j, app)
        require(
            "dictionary_version_id" in fixed
            and fixed.get("model_id") == app.config.stt_model,
            "INVALID_STATE",
        )
        dictionary = fixed["dictionary_version_id"]
        entries = recording_dictionary(
            u, r, j.get("actor_user_id") or j["owner_id"], dictionary
        )
        terms = list(dict.fromkeys(entry["standard_form"] for entry in entries))
        return {
            "chunks": chunks,
            "container": r["container"],
            "codec": r["codec"],
            "duration_ms": r["duration_ms"],
            "dictionary": dictionary,
            "terms": terms,
        }
    if j["input_ref"].get("discover"):
        from app.modules.auth import integration

        actor = run.get("assignee_user_id") or run["owner_id"]
        require(actor, "RESOURCE_NOT_FOUND", 404)
        run = workflow.run_access(u, run["id"], actor, write=True)
        source = settings.owned_source(u, actor, j["target_id"])
        require(source["status"] == "active" and source["purpose"] == "input")
        mappings = workflow.automatic_role_mappings_for_source(run, source["id"])
        role_id = j["input_ref"].get("role_id")
        if mappings:
            mapping = next(
                (item for item in mappings if item["role_id"] == role_id), None
            )
            require(mapping is not None, "INVALID_STATE")
            title_query = mapping["title_query"]
        else:
            require(role_id is None, "INVALID_STATE")
            title_query = run["settings_snapshot"].get("title_query", "")
        integ = integration(u, actor, "drive_read")
        require(integ["id"] == source["integration_id"], "OAUTH_SCOPE_REQUIRED", 403)
        return {
            "source": source,
            "integration": integ,
            "start": run["period_start"],
            "end": run["period_end"],
            "role_id": role_id,
            "title_query": title_query,
        }
    item = document.input_item_by_id(u, j["target_id"])
    require(item["status"] == "acquiring" and run["generation_input_snapshot"] is None)
    if kind == "extract_document":
        upload = upload_reservation(
            u, j["input_ref"]["upload_id"], j.get("actor_user_id") or j["owner_id"]
        )
        require(upload["status"] == "staged" and upload["id"] == item["upload_id"])
        prepared = {
            "upload": upload,
            "name": upload["filename"],
            "media": upload["media_type"],
        }
        if item["role_id"]:
            template = settings.template_by_id(
                u,
                run["template_id"],
                run["owner_id"],
                company_id=run["owner_company_id"],
            )
            schema = template["schema"]
            plan = schema.get("calculation_plan") or {}
            roles = plan.get("input_roles") or schema.get("input_roles", [])
            role = next((role for role in roles if role["id"] == item["role_id"]), None)
            fmt = input_format(prepared["name"], prepared["media"])
            require(role and fmt in role["formats"], "UNSUPPORTED_FORMAT", 422)
            prepared["structured_format"] = fmt
            if plan["mode"] == "domain":
                prepared["domain_role"] = role
        return prepared
    actor = run.get("assignee_user_id") or run["owner_id"]
    require(actor, "RESOURCE_NOT_FOUND", 404)
    run = workflow.run_access(u, run["id"], actor, write=True)
    source = settings.owned_source(u, actor, item["source_id"])
    require(source["status"] == "active" and source["purpose"] == "input")
    from app.modules.auth import integration

    integ = integration(u, actor, "drive_read")
    require(integ["id"] == source["integration_id"], "OAUTH_SCOPE_REQUIRED", 403)
    return {"source": source, "integration": integ, "external_id": item["external_id"]}


def _calculation_sources(u: UnitOfWork, run: dict, entries: list[dict]) -> list[dict]:
    company_id = run.get("owner_company_id")
    if company_id:
        assignee_id = run.get("assignee_user_id")
        require(assignee_id, "RESOURCE_NOT_FOUND", 404)
        current_run = workflow.run_access(u, run["id"], assignee_id, True)
        require(
            current_run["owner_company_id"] == company_id,
            "RESOURCE_NOT_FOUND",
            404,
        )
    else:
        owner_id = run.get("owner_id")
        require(owner_id, "RESOURCE_NOT_FOUND", 404)
        current_run = workflow.run_access(u, run["id"], owner_id, True)
        require(
            current_run["owner_id"] == owner_id
            and current_run["owner_company_id"] is None,
            "RESOURCE_NOT_FOUND",
            404,
        )

    sources = []
    for entry in entries:
        require(
            entry["kind"] == "document" and entry.get("role_id"), "INVALID_CONTENT", 422
        )
        item = document.input_item_by_id(u, entry["input_id"])
        require(
            item["run_id"] == current_run["id"]
            and item["status"] == "valid"
            and item["document_version_id"] == entry["version_id"]
            and item["role_id"] == entry["role_id"],
            "INVALID_STATE",
        )
        version = document.version_by_id(u, entry["version_id"])
        require(version["file_ref_id"], "RESOURCE_NOT_FOUND", 404)
        if company_id:
            require(
                version["owner_id"] is None
                and version["owner_company_id"] == company_id
                and item["ownership_user_id"] is None
                and item["ownership_company_id"] == company_id,
                "RESOURCE_NOT_FOUND",
                404,
            )
            ref = file_access(
                u, current_run["assignee_user_id"], version["file_ref_id"]
            )
            require(ref["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
        else:
            require(
                version["owner_id"] == current_run["owner_id"]
                and version["owner_company_id"] is None,
                "RESOURCE_NOT_FOUND",
                404,
            )
            ref = owned_file_ref(u, version["file_ref_id"], current_run["owner_id"])
        current = ref_snapshot(u, ref)
        require(list(current) == entry["source_snapshot"], "INVALID_STATE")
        sources.append(
            {**entry, "source_snapshot": current, "filename": ref["filename"]}
        )
    return sources


def calculate_generation(app: Runtime, prepared: dict) -> CalculatedFacts | None:
    if "calculation" not in prepared:
        return None
    spec = prepared["calculation"]
    definition = prepared["template"]
    plan = definition["calculation_plan"]
    if plan["mode"] == "domain":
        role_by_digest: dict[str, str] = {}
        for entry in spec["sources"]:
            source_digest = entry["source_snapshot"][4]
            prior_role = role_by_digest.setdefault(source_digest, entry["role_id"])
            require(prior_role == entry["role_id"], "INVALID_CONTENT", 422)

    content_by_object_key: dict[str, bytes] = {}
    content_by_digest: dict[str, bytes] = {}
    sources = []
    for entry in spec["sources"]:
        snapshot = entry["source_snapshot"]
        object_key, expected_digest, expected_size = (
            snapshot[3],
            snapshot[4],
            snapshot[5],
        )
        content = content_by_object_key.get(object_key)
        if content is None:
            content = read_snapshot(app.storage, snapshot)
            content_by_object_key[object_key] = content
        else:
            require(
                sha(content) == expected_digest and len(content) == expected_size,
                "INVALID_CONTENT",
                422,
            )
        canonical = content_by_digest.get(expected_digest)
        if canonical is not None:
            require(canonical == content, "INVALID_CONTENT", 422)
            content = canonical
        else:
            content_by_digest[expected_digest] = content
        sources.append(
            PreparedInput(
                entry["role_id"],
                entry["version_id"],
                entry["source_format"],
                content,
                filename=entry.get("filename"),
                provenance=((entry["version_id"], expected_digest),),
            )
        )
    if definition["calculation_plan"]["mode"] == "domain":
        from app.modules.report.domain_calculations import compute

        return compute(
            definition,
            sources,
            spec["scope_values"],
            spec["start"],
            spec["end"],
            analysis_at=spec.get("analysis_at"),
        )
    return calculate(
        definition["calculation_plan"], sources, spec["start"], spec["end"]
    )


def perform_call(
    j: dict[str, Any],
    prepared: dict[str, Any],
    app: Runtime,
    *,
    generation_template: dict | None = None,
    generation_sources: list[dict] | None = None,
    on_request_started: Callable[[], None] | None = None,
    on_external_request_started: Callable[[], None] | None = None,
    on_external_result_received: Callable[[], None] | None = None,
) -> Any:
    kind = j["kind"]
    p = prepared
    if kind in {"generate_report", "check_report"}:
        from app.modules.report import sensitive_guard

        # 외부 AI 로 나가기 전에 높은 등급 값을 막는다. 시험 대역도 같은 길을 탄다.
        checked = p["sources"] if generation_sources is None else generation_sources
        if kind == "generate_report":
            sensitive_guard.guard_sources(checked, point="ai_generate")
        else:
            sensitive_guard.scan(
                sensitive_guard.body_blocks(p["body"]),
                point="ai_check",
                attack=sensitive_guard.has_directive(checked),
            )
            sensitive_guard.guard_sources(checked, point="ai_check")
    if kind == "generate_report":
        sources = p["sources"] if generation_sources is None else generation_sources
        if not j.get("ai_adapter_selected", False):
            return app.adapters.generate(sources, generation_template)
        return app.adapters.generate(
            sources,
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
        require(on_external_request_started is not None, "INVALID_STATE")
        on_external_request_started()
        started = monotonic()
        segments = app.adapters.transcribe(data, container, p["terms"])
        app.telemetry.record_stt(
            app.config.stt_device, p["duration_ms"], (monotonic() - started) * 1000
        )
        from app.modules.transcription.service import validated_segments

        segments = validated_segments(segments, p["duration_ms"])
        require(
            any(segment["raw_text"].strip() for segment in segments),
            "EXTRACTION_FAILED",
            422,
            "유효한 발화가 없습니다. 다시 녹음하거나 자료를 제외하세요.",
        )
        if on_external_result_received is not None:
            on_external_result_received()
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
    if role := p.get("domain_role"):
        from app.modules.report.domain_calculations import extract_records

        text = extract_records(
            PreparedInput(role["id"], p["upload"]["id"], p["structured_format"], data),
            role,
        )
    elif p.get("structured_format"):
        from app.modules.document.extraction import txt_extract

        text = txt_extract(data)
    else:
        text = app.adapters.extract(data, name, media)
    return data, name, media, text, prepare_object(app.storage, data), modified_at


def _discovered_role_files(u, run, role_id, files):
    """Only register Drive files that can satisfy the selected role."""
    if role_id is None:
        return files
    template = settings.template_by_id(
        u, run["template_id"], run["owner_id"], company_id=run["owner_company_id"]
    )
    schema = template["schema"]
    roles = (schema.get("calculation_plan") or {}).get("input_roles") or schema.get(
        "input_roles", []
    )
    role = next((role for role in roles if role["id"] == role_id), None)
    require(role is not None, "INVALID_STATE")
    matches = []
    for file in files:
        if file.get("mime_type") == "application/vnd.google-apps.document":
            continue
        try:
            file_format = input_format(
                file["name"], file.get("mime_type", "application/octet-stream")
            )
        except AppError as error:
            if error.info["code"] != "UNSUPPORTED_FORMAT":
                raise
            continue
        if file_format in role.get("formats", []):
            matches.append(file)
    return matches


def finish_call(
    u: UnitOfWork,
    j: dict[str, Any],
    app: Runtime,
    prepared: dict[str, Any],
    result: Any,
    *,
    calculated: CalculatedFacts | None = None,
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
            return report.generate_job(
                u, j, app, result, prepared, calculated=calculated
            )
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
        recording = _transcription_recording(u, j, run, lock=True)
        require(
            recording["status"] == "ready"
            and recording["container"] == prepared["container"]
            and recording["codec"] == prepared["codec"]
            and audio_snapshot(u, recording) == prepared["chunks"],
            "INVALID_STATE",
        )
        segments, compressed, codec_info, prepared_object = result
        require(
            j["input_ref"].get("model_id") == app.config.stt_model
            and j["input_ref"].get("model_revision") == app.config.stt_model_revision,
            "INVALID_STATE",
        )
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
            and fresh["source"]["locator"] == prepared["source"]["locator"]
            and fresh["role_id"] == prepared["role_id"]
            and fresh["title_query"] == prepared["title_query"],
            "SOURCE_ACCESS_FAILED",
            422,
        )
        require(run["generation_input_snapshot"] is None)
        register_discovered_inputs(
            u,
            run,
            fresh["source"]["id"],
            _discovered_role_files(u, run, fresh["role_id"], result),
            title_query=fresh["title_query"],
        )
        assign_unique_automatic_input_roles(u, run, completing_discovery_job_id=j["id"])
        finalize_collection(u, run, app, ignore_job=j["id"])
        return None
    item = document.input_item_by_id(u, j["target_id"], lock=True)
    require(item["status"] == "acquiring" and run["generation_input_snapshot"] is None)
    upload = None
    if kind == "extract_document":
        upload = upload_reservation(
            u, prepared["upload"]["id"], j.get("actor_user_id") or j["owner_id"]
        )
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
        initial_classification=j["input_ref"].get("initial_classification"),
    )
    from app.modules.document import complete_document_input

    complete_document_input(u, item["id"], v["id"])
    assign_unique_automatic_input_roles(u, run)
    try_generation(u, run["id"], app)
    return v["id"]
