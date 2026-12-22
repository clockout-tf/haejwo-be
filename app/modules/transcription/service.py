from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Literal

from app.core.contracts import dto, page
from app.core.exceptions import AppError, require
from app.modules.auth import (
    advance_organization_revision,
    authorize_company,
    membership_for_user_org,
    service_team,
    team_resource_admin,
)
from app.modules.classification import (
    ResourceRef,
    authorize_resource_access,
    effective_policy,
    inherit_policy,
    initialize_policy,
)
from app.modules.document import inputs_for_run
from app.modules.settings import device_for_user, template_by_id
from app.modules.workflow import register_job, run_access, run_by_id
from app.platform.database.store import uid
from app.platform.storage.files import (
    blob_for_ref,
    create_ref,
    file_ref_by_id,
    ref_snapshot,
    sha,
)

MAX_NO_SPEECH_PROBABILITY = 0.6

if TYPE_CHECKING:
    from app.bootstrap import Runtime
    from app.platform.database.store import UnitOfWork
    from app.platform.storage.files import PreparedObject


def recording_dto(u: UnitOfWork, r: dict) -> dict:
    chunks = u.rows("audio_chunks", recording_id=r["id"])
    missing_ranges = r["missing_ranges"]
    if r["expected_chunk_count"] is not None:
        received = {chunk["seq"] for chunk in chunks}
        missing_ranges = [
            {"start": seq, "end": seq}
            for seq in range(r["expected_chunk_count"])
            if seq not in received
        ]
    return dto(
        "Recording",
        r,
        received_sequences=sorted(chunk["seq"] for chunk in chunks),
        missing_ranges=missing_ranges,
        classification=_policy_summary(effective_policy(u, "recording", r["id"])),
    )


def _policy_summary(policy: object) -> dict[str, object]:
    return {
        "current_classification": policy.classification,
        "effective_classification": policy.classification,
        "confirmation_state": policy.confirmation_state,
        "owner_only_read": policy.owner_only_read,
        "sole_viewer_user_id": policy.sole_viewer_user_id,
        "policy_version": policy.policy_version,
    }


def transcript_by_id(u: UnitOfWork, transcript_id: str) -> dict:
    """전사 원본 행을 조회한다."""
    return u.get("transcripts", transcript_id)


def transcript_if_exists(u: UnitOfWork, transcript_id: str) -> dict | None:
    """현재 유효한 전사 버전이 있으면 반환한다."""
    return u.one("transcripts", id=transcript_id)


def recording_by_id(u: UnitOfWork, recording_id: str, *, lock: bool = False) -> dict:
    """녹음 원본 행을 조회한다."""
    return u.get("recordings", recording_id, lock=lock)


def recording_if_exists(u: UnitOfWork, recording_id: str) -> dict | None:
    """현재 유효한 녹음 원본이 있으면 반환한다."""
    return u.one("recordings", id=recording_id)


def recording_for_owner(u: UnitOfWork, recording_id: str, owner_id: str) -> dict:
    return u.owner("recordings", recording_id, owner_id)


def recording_access(
    u: UnitOfWork,
    recording_id: str,
    actor: str,
    *,
    write: bool = False,
    lock: bool = False,
) -> dict:
    recording = recording_by_id(u, recording_id)
    if recording["owner_company_id"] is None:
        owned = u.owner("recordings", recording_id, actor, lock=lock)
        authorize_resource_access(
            u, actor, "recording", recording_id, capability="read"
        )
        return owned
    run = run_access(u, recording["run_id"], actor, write=write and lock)
    require(
        run["owner_company_id"] == recording["owner_company_id"],
        "RESOURCE_NOT_FOUND",
        404,
    )
    if write:
        if not lock:
            company, _ = authorize_company(u, recording["owner_company_id"], actor)
            require(company["status"] == "active")
        require(
            run["assignee_user_id"] == actor
            and device_for_user(u, actor, recording["device_id"]) is not None,
            "RESOURCE_NOT_FOUND",
            404,
        )
        require(
            run["status"] == "collecting" and run["generation_input_snapshot"] is None
        )
    authorize_resource_access(u, actor, "recording", recording_id, capability="read")
    return recording_by_id(u, recording_id, lock=True) if lock else recording


def _audio_owner(recording: dict) -> dict:
    return {
        "ownership_kind": "company" if recording["owner_company_id"] else "user",
        "ownership_company_id": recording["owner_company_id"],
        "ownership_user_id": recording["owner_id"],
    }


def start(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    r = run_access(u, p["run_id"], a, True)
    company_id = r["owner_company_id"]
    if company_id:
        require("recording" in r["settings_snapshot"]["input_modes"])
    require(r["status"] == "collecting" and r["generation_input_snapshot"] is None)
    require(
        device_for_user(u, a, b["device_id"]) is not None, "RESOURCE_NOT_FOUND", 404
    )
    require(
        not u.one(
            "recordings", run_id=r["id"], device_id=b["device_id"], status="recording"
        ),
        "INVALID_STATE",
        409,
        "이미 이 기기에서 녹음 중입니다.",
    )
    require(len(inputs_for_run(u, r["id"])) < 20, "FILE_COUNT_LIMIT", 413)
    initial_classification = b["initial_classification"]
    recording_fields = {
        key: value for key, value in b.items() if key != "initial_classification"
    }
    rec = u.add(
        "recordings",
        run_id=r["id"],
        owner_id=None if company_id else a,
        owner_kind="company" if company_id else "user",
        owner_company_id=company_id,
        status="recording",
        duration_ms=0,
        missing_ranges=[],
        **recording_fields,
    )
    initialize_policy(
        u,
        "recording",
        rec["id"],
        initial_classification,
        a,
    )
    from app.modules.document import add_recording_input

    add_recording_input(u, r["id"], rec["id"], company_id=company_id)
    return recording_dto(u, rec)


def get_recording(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return recording_dto(u, recording_access(u, p["recording_id"], a))


def chunk_context(
    u: UnitOfWork, a: str, b: dict, p: dict, *, lock: bool = False
) -> tuple[dict, dict | None]:
    r = recording_access(u, p["recording_id"], a, write=True, lock=lock)
    require(r["status"] in {"recording", "uploading", "interrupted"})
    file = b["file"]
    seq = int(p["seq"])
    require(seq == b["seq"] and sha(file) == b["sha256"], "INVALID_CONTENT", 422)
    require(
        0 <= seq < 1440
        and bool(file)
        and 0 <= b["offset_ms"]
        and 0 < b["duration_ms"]
        and b["offset_ms"] + b["duration_ms"] <= 7_200_000,
        "RECORDING_LIMIT",
        413,
    )
    old = u.one("audio_chunks", recording_id=r["id"], seq=seq)
    if old:
        require(
            all(
                old[k] == b[k]
                for k in ("sha256", "chunk_key", "offset_ms", "duration_ms")
            ),
            "IDEMPOTENCY_CONFLICT",
        )
    return r, old


def chunk(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    prepared: PreparedObject | None = None,
) -> dict:
    r, old = chunk_context(u, a, b, p, lock=True)
    if old:
        return recording_dto(u, r)
    file = b["file"]
    fields = {key: value for key, value in b.items() if key != "file"}
    require(prepared is not None)
    cid = uid()
    ref = create_ref(
        u,
        app.storage,
        a,
        "chunk",
        cid,
        "chunk." + r["container"],
        "application/octet-stream",
        file,
        prepared=prepared,
        company_id=r["owner_company_id"],
    )
    u.add(
        "audio_chunks",
        id=cid,
        recording_id=r["id"],
        file_ref_id=ref["id"],
        **fields,
        **_audio_owner(r),
    )
    u.change(
        "recordings",
        {"id": r["id"]},
        duration_ms=max(r["duration_ms"], b["offset_ms"] + b["duration_ms"]),
    )
    return get_recording(u, a, b, p, q, app)


def dictionary_for_run(u: UnitOfWork, run: dict) -> str | None:
    """Return an active dictionary only for the run's explicit team scope."""
    company_id = run.get("owner_company_id")
    template = template_by_id(
        u,
        run["template_id"],
        run.get("owner_id"),
        company_id=company_id,
    )
    context = run.get("work_context")
    if not isinstance(context, dict) or context.get("kind") not in {"team", "company"}:
        return None

    org_id = context.get("org_id")
    if org_id is None:
        return None

    team = service_team(u, org_id)
    if company_id:
        if team["company_id"] != company_id:
            return None
        actor_id = run.get("assignee_user_id")
    else:
        if context["kind"] != "team" or team["company_id"] is not None:
            return None
        actor_id = run.get("owner_id")
    if (
        team["retired_at"] is not None
        or actor_id is None
        or membership_for_user_org(u, actor_id, org_id) is None
    ):
        return None

    exact, general = [], []
    for dictionary in u.rows("dictionaries", org_id=org_id):
        version = (
            u.one(
                "dictionary_versions",
                id=dictionary["active_version_id"],
                active=True,
            )
            if dictionary["active_version_id"]
            else None
        )
        if version is None:
            continue
        if dictionary["scope"] in {template["id"], template["template_key"]}:
            exact.append(version)
        elif _is_general_dictionary_scope(dictionary["scope"]):
            general.append(version)
    candidates = exact or general
    require(
        len(candidates) <= 1,
        "INVALID_STATE",
        409,
        "같은 적용 범위의 활성 단어집이 여러 개입니다. 관리자에게 범위 정리를 요청하세요.",
    )
    return candidates[0]["id"] if candidates else None


def _is_general_dictionary_scope(scope: str) -> bool:
    return scope.casefold() in {"organization", "org", "all", "조직"}


def fixed_dictionary(
    u: UnitOfWork,
    owner_id: str,
    version_id: str | None,
    *,
    company_org_id: str | None = None,
) -> list[dict]:
    if version_id is None:
        return []
    version = u.get("dictionary_versions", version_id)
    dictionary = u.get("dictionaries", version["dictionary_id"])
    require(
        membership_for_user_org(u, owner_id, dictionary["org_id"]),
        "ACCESS_DENIED",
        403,
    )
    if company_org_id is not None:
        require(dictionary["org_id"] == company_org_id, "ACCESS_DENIED", 403)
    return [entry for entry in version["entries"] if entry["enabled"]]


def recording_dictionary(
    u: UnitOfWork, recording: dict, actor: str, version_id: str | None
) -> list[dict]:
    if version_id is None:
        return []

    run = run_by_id(u, recording["run_id"])
    require(
        run["owner_id"] == recording["owner_id"]
        and run["owner_company_id"] == recording["owner_company_id"],
        "INVALID_STATE",
    )
    context = run.get("work_context")
    require(isinstance(context, dict), "INVALID_STATE")
    require(context.get("kind") in {"team", "company"}, "INVALID_STATE")

    org_id = context.get("org_id")
    require(org_id is not None, "INVALID_STATE")
    team = service_team(u, org_id)
    company_id = recording["owner_company_id"]
    if company_id is not None:
        require(
            team["company_id"] == company_id and run.get("assignee_user_id") == actor,
            "INVALID_STATE",
        )
    else:
        require(
            context["kind"] == "team"
            and team["company_id"] is None
            and run["owner_id"] == actor,
            "INVALID_STATE",
        )
    require(
        team["retired_at"] is None
        and membership_for_user_org(u, actor, org_id) is not None,
        "ACCESS_DENIED",
        403,
    )

    template = template_by_id(
        u,
        run["template_id"],
        run.get("owner_id"),
        company_id=company_id,
    )
    version = u.get("dictionary_versions", version_id)
    dictionary = u.get("dictionaries", version["dictionary_id"])
    require(
        dictionary["org_id"] == org_id
        and (
            dictionary["scope"] in {template["id"], template["template_key"]}
            or _is_general_dictionary_scope(dictionary["scope"])
        ),
        "INVALID_STATE",
    )
    return [entry for entry in version["entries"] if entry["enabled"]]


def correct_segments(segments: list[dict], entries: list[dict]) -> list[dict]:
    import re
    from collections import defaultdict

    choices = defaultdict(set)
    for entry in entries:
        for alias in [entry["term"], *entry["aliases"]]:
            if alias.strip() and alias != entry["standard_form"]:
                choices[alias].add(entry["standard_form"])
    # Ambiguous aliases are left unchanged, not silently resolved.
    replacements = {
        alias: next(iter(values))
        for alias, values in choices.items()
        if len(values) == 1
    }
    if not replacements:
        return segments
    pattern = re.compile(
        r"(?<!\w)(?:"
        + "|".join(
            re.escape(alias) for alias in sorted(replacements, key=len, reverse=True)
        )
        + r")(?!\w)"
    )
    return [
        {
            **segment,
            "corrected_text": pattern.sub(
                lambda match: replacements[match.group()], segment["raw_text"]
            ),
        }
        for segment in segments
    ]


def audio_snapshot(u: UnitOfWork, recording: dict[str, Any]) -> list[dict[str, Any]]:
    """준비/확정 사이에 유효 참조 또는 해시가 바뀌지 않았는지 비교한다."""
    chunks = sorted(
        u.rows("audio_chunks", recording_id=recording["id"]), key=lambda c: c["seq"]
    )
    validate_recording_timeline(
        chunks, recording["expected_chunk_count"], recording["duration_ms"]
    )
    result = []
    for chunk in chunks:
        ref = file_ref_by_id(u, chunk["file_ref_id"])
        blob = blob_for_ref(u, ref)
        require(
            ref["owner_id"] == recording["owner_id"]
            and ref["owner_company_id"] == recording["owner_company_id"]
            and blob["state"] == "available"
            and blob["sha256"] == chunk["sha256"],
            "INVALID_CONTENT",
            422,
        )
        result.append(
            {
                "seq": chunk["seq"],
                "ref_id": ref["id"],
                "blob_id": blob["id"],
                "sha256": blob["sha256"],
                "size": blob["size_bytes"],
                "file_snapshot": ref_snapshot(u, ref),
                "offset_ms": chunk["offset_ms"],
                "duration_ms": chunk["duration_ms"],
            }
        )
    return result


def validate_recording_timeline(
    chunks: list[dict], count: int, duration_ms: int
) -> None:
    """A complete sequence must cover its declared duration without gaps/overlap."""
    require(
        type(count) is int
        and 0 < count <= 1440
        and type(duration_ms) is int
        and 0 < duration_ms <= 7_200_000,
        "INVALID_CONTENT",
        422,
    )
    offset = 0
    ordered = sorted(chunks, key=lambda c: c["seq"])
    require(len(ordered) == count, "INVALID_CONTENT", 422)
    for seq, chunk in enumerate(ordered):
        require(
            chunk["seq"] == seq
            and chunk["offset_ms"] == offset
            and type(chunk["duration_ms"]) is int
            and chunk["duration_ms"] > 0,
            "INVALID_CONTENT",
            422,
            "녹음 조각 시간 범위가 일치하지 않습니다.",
        )
        offset += chunk["duration_ms"]
    require(
        offset == duration_ms,
        "INVALID_CONTENT",
        422,
        "녹음 종료 시간이 실제 저장 구간과 다릅니다.",
    )


def finish(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    r = recording_access(u, p["recording_id"], a, write=True, lock=True)
    require(r["status"] in {"recording", "uploading", "interrupted"})
    require(
        0 < b["expected_chunk_count"] <= 1440 and 0 < b["duration_ms"] <= 7_200_000,
        "RECORDING_LIMIT",
        413,
    )
    chunks = u.rows("audio_chunks", recording_id=r["id"])
    seqs = {c["seq"] for c in chunks}
    require(
        all(
            c["seq"] < b["expected_chunk_count"]
            and c["offset_ms"] + c["duration_ms"] <= b["duration_ms"]
            for c in chunks
        ),
        "INVALID_CONTENT",
        422,
    )
    missing = [
        {"start": n, "end": n}
        for n in range(b["expected_chunk_count"])
        if n not in seqs
    ]
    if not missing:
        validate_recording_timeline(chunks, b["expected_chunk_count"], b["duration_ms"])
    u.change(
        "recordings",
        {"id": r["id"]},
        status="uploading" if missing else "ready",
        duration_ms=b["duration_ms"],
        expected_chunk_count=b["expected_chunk_count"],
        missing_ranges=missing,
    )
    if not missing:
        run = run_access(u, r["run_id"], a, True)
        register_job(
            u,
            "transcribe",
            r["id"],
            a,
            workflow_id=run["workflow_id"],
            run_id=run["id"],
            input_ref={
                "dictionary_version_id": dictionary_for_run(u, run),
                "model_id": app.config.stt_model,
                "model_revision": app.config.stt_model_revision,
            },
        )
    return get_recording(u, a, b, p, q, app)


def interrupt(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    r = recording_access(u, p["recording_id"], a, write=True, lock=True)
    require(r["status"] in {"recording", "uploading"})
    u.change("recordings", {"id": r["id"]}, status="interrupted")
    return get_recording(u, a, b, p, q, app)


def _require_transcript(condition: bool, check: str, index: int = -1) -> None:
    if not condition:
        logging.getLogger("haejwo").warning(
            "transcription_validation_failed check=%s segment_index=%d", check, index
        )
        raise AppError("INVALID_CONTENT", 422)


def _speech_candidates(
    segments: list[dict], duration_ms: int
) -> list[tuple[int, dict]]:
    _require_transcript(isinstance(segments, list), "segment_list")
    candidates = []
    for index, segment in enumerate(segments):
        _require_transcript(isinstance(segment, dict), "segment_object", index)
        start, end = segment.get("start_ms"), segment.get("end_ms")
        _require_transcript(
            type(start) is int and type(end) is int, "timestamps", index
        )
        _require_transcript(
            isinstance(segment.get("raw_text"), str), "raw_text_type", index
        )
        probability = segment.get("no_speech_prob")
        if probability is not None:
            _require_transcript(
                type(probability) in {int, float} and 0 <= probability <= 1,
                "no_speech_probability",
                index,
            )
            if probability >= MAX_NO_SPEECH_PROBABILITY:
                continue
        if start < 0 or start >= duration_ms or end <= start:
            continue
        candidates.append((index, segment))
    return candidates


def validated_segments(segments: list[dict], duration_ms: int) -> list[dict]:
    candidates = _speech_candidates(segments, duration_ms)
    valid = []
    for position, (index, segment) in enumerate(candidates):
        end = segment["end_ms"]
        # 무음과 범위 밖 구간을 제외한 마지막 발화에만 100ms 초과 보정을 허용한다.
        if end - duration_ms > 100 and position < len(candidates) - 1:
            remaining = [
                (idx, item["start_ms"], item["end_ms"])
                for idx, item in candidates[position + 1 :]
            ]
            logging.getLogger("haejwo").warning(
                "transcription_validation_failed check=non_final_end_overrun "
                "segment_index=%d start_ms=%d end_ms=%d duration_ms=%d "
                "remaining_count=%d remaining_index_start_end_ms=%s",
                index,
                segment["start_ms"],
                end,
                duration_ms,
                len(remaining),
                remaining,
            )
            raise AppError("INVALID_CONTENT", 422)
        if end > duration_ms:
            logging.getLogger("haejwo").info(
                "transcription_end_clipped segment_index=%d end_ms=%d duration_ms=%d",
                index,
                end,
                duration_ms,
            )
            segment = {**segment, "end_ms": duration_ms}
        if segment.get("no_speech_prob") is not None:
            segment = {
                key: value for key, value in segment.items() if key != "no_speech_prob"
            }
        valid.append(segment)
    require(
        bool(valid),
        "EXTRACTION_FAILED",
        422,
        "유효한 발화 구간이 없습니다. 다시 녹음하거나 자료를 제외하세요.",
    )
    return valid


def transcript_catalog(segments: list[dict], duration_ms: int) -> list[dict[str, str]]:
    result = []
    seen = set()
    for index, segment in enumerate(validated_segments(segments, duration_ms)):
        start, end = segment["start_ms"], segment["end_ms"]
        locator = f"ms:{start}-{end}"
        _require_transcript(locator not in seen, "duplicate_locator", index)
        _require_transcript(
            isinstance(segment.get("corrected_text"), str), "corrected_text_type", index
        )
        seen.add(locator)
        if segment["corrected_text"].strip():
            result.append({"locator": locator, "text": segment["corrected_text"]})
    require(
        bool(result),
        "EXTRACTION_FAILED",
        422,
        "유효한 발화 구간이 없습니다. 다시 녹음하거나 자료를 제외하세요.",
    )
    return result


def transcribe_job(
    u: UnitOfWork,
    job: dict,
    app: Runtime,
    segments: list[dict],
    dictionary_id: str | None,
    compressed: bytes | None,
    codec_info: dict,
    *,
    prepared_object: PreparedObject | None = None,
) -> str:
    rec = u.get("recordings", job["target_id"])
    require(rec["status"] == "ready")
    actor = job.get("actor_user_id") or job["owner_id"]
    require(
        rec["owner_company_id"] == job["owner_company_id"]
        and rec["owner_id"] == job["owner_id"]
    )
    entries = recording_dictionary(u, rec, actor, dictionary_id)
    seg = correct_segments(segments, entries)
    seg = validated_segments(seg, rec["duration_ms"])
    require(seg and any(s["raw_text"].strip() for s in seg), "EXTRACTION_FAILED", 422)
    transcript_catalog(seg, rec["duration_ms"])
    if compressed is not None:
        ref = create_ref(
            u,
            app.storage,
            actor,
            "audio",
            rec["id"],
            "recording.flac",
            "audio/flac",
            compressed,
            prepared=prepared_object,
            company_id=rec["owner_company_id"],
        )
        u.change("recordings", {"id": rec["id"]}, file_ref_id=ref["id"])
    transcript = u.add(
        "transcripts",
        recording_id=rec["id"],
        dictionary_version_id=dictionary_id,
        status="ready",
        model_id=app.config.stt_model,
        raw_text="\n".join(s["raw_text"] for s in seg),
        corrected_text="\n".join(s["corrected_text"] for s in seg),
        segments=seg,
        codec_info=codec_info,
        **_audio_owner(rec),
    )
    inherit_policy(
        u,
        "transcript",
        transcript["id"],
        [ResourceRef("recording", rec["id"])],
        updated_by=actor,
    )
    from app.modules.document import complete_recording_input

    complete_recording_input(u, rec["id"], transcript["id"])
    return transcript["id"]


def transcript(
    u: UnitOfWork,
    a: str,
    b: dict,
    p: dict,
    q: dict,
    app: Runtime,
    *,
    reviewer_assigned: bool = False,
) -> dict:
    r = u.get("transcripts", p["transcript_id"])
    rec = u.get("recordings", r["recording_id"])
    if rec["owner_company_id"]:
        recording_access(u, rec["id"], a)
    else:
        run_access(u, rec["run_id"], a, reviewer_assigned=reviewer_assigned)
    policy = authorize_resource_access(u, a, "transcript", r["id"], capability="read")
    return dto("Transcript", r, classification=_policy_summary(policy))


def dict_dto(u: UnitOfWork, r: dict) -> dict:
    v = u.get("dictionary_versions", r["active_version_id"])
    return dto(
        "Dictionary",
        r,
        version_id=v["id"],
        version_no=v["version_no"],
        entries=v["entries"],
    )


def list_dict(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    team_resource_admin(u, a, p["org_id"])
    return page([dict_dto(u, r) for r in u.rows("dictionaries", org_id=p["org_id"])], q)


def create_dict(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    org = team_resource_admin(u, a, p["org_id"], write=True)
    require(b["expected_version_id"] is None, "DICTIONARY_VERSION_CONFLICT")
    d = u.add("dictionaries", org_id=p["org_id"], scope=b["scope"])
    v = u.add(
        "dictionary_versions",
        dictionary_id=d["id"],
        version_no=1,
        entries=b["entries"],
        created_by=a,
        active=True,
    )
    u.change("dictionaries", {"id": d["id"]}, active_version_id=v["id"])
    advance_organization_revision(u, org["id"], org["revision"])
    return dict_dto(u, u.get("dictionaries", d["id"]))


def update_dict(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    org = team_resource_admin(u, a, p["org_id"], write=True)
    d = u.get("dictionaries", p["dictionary_id"], lock=True)
    require(d["org_id"] == p["org_id"], "RESOURCE_NOT_FOUND", 404)
    require(
        d["active_version_id"] == b["expected_version_id"],
        "DICTIONARY_VERSION_CONFLICT",
    )
    prev = u.get("dictionary_versions", d["active_version_id"])
    v = u.add(
        "dictionary_versions",
        dictionary_id=d["id"],
        version_no=prev["version_no"] + 1,
        entries=b["entries"],
        created_by=a,
        active=True,
    )
    u.change(
        "dictionaries", {"id": d["id"]}, active_version_id=v["id"], scope=b["scope"]
    )
    advance_organization_revision(u, org["id"], org["revision"])
    return dict_dto(u, u.get("dictionaries", d["id"]))


OPERATIONS = {
    "startRecording": start,
    "getRecording": get_recording,
    "putAudioChunk": chunk,
    "finishRecording": finish,
    "interruptRecording": interrupt,
    "listDictionaries": list_dict,
    "createDictionary": create_dict,
    "updateDictionary": update_dict,
}


def freeze_input_transcript(u: UnitOfWork, item: dict) -> dict:
    from app.core.contracts import digest

    transcript = u.get("transcripts", item["transcript_id"])
    recording = u.get("recordings", transcript["recording_id"])
    catalog_digest = digest(
        transcript_catalog(transcript["segments"], recording["duration_ms"])
    )
    return {
        "input_id": item["id"],
        "kind": "transcript",
        "version_id": transcript["id"],
        "dictionary_version_id": transcript["dictionary_version_id"],
        "locator": "전사 구간",
        "catalog_digest": catalog_digest,
    }


def purge_team_dictionaries(u: UnitOfWork, org_id: str) -> None:
    """팀 삭제 대상의 단어집과 버전을 transcription 소유 데이터에서 제거한다."""
    for dictionary in u.rows("dictionaries", org_id=org_id, lock=True):
        u.change("dictionaries", {"id": dictionary["id"]}, active_version_id=None)
        for version in u.rows(
            "dictionary_versions", dictionary_id=dictionary["id"], lock=True
        ):
            u.remove("dictionary_versions", id=version["id"])
        u.remove("dictionaries", id=dictionary["id"])


def team_backup_dictionaries(u: UnitOfWork, org_id: str) -> list[dict]:
    """팀 백업용 단어집 스냅샷을 transcription 소유 데이터에서 만든다."""
    dictionaries = []
    for dictionary in u.rows("dictionaries", org_id=org_id):
        versions = u.rows("dictionary_versions", dictionary_id=dictionary["id"])
        dictionaries.append(
            {
                "id": dictionary["id"],
                "scope": dictionary["scope"],
                "active_version_id": dictionary["active_version_id"],
                "versions": [
                    {
                        "id": version["id"],
                        "version_no": version["version_no"],
                        "entries": version["entries"],
                        "active": version["active"],
                    }
                    for version in versions
                ],
            }
        )
    return dictionaries


def resource_version_ids(
    u: UnitOfWork,
    resource_kind: Literal["recording", "transcript"],
    resource_id: str,
) -> tuple[str, ...]:
    """Return transcript versions produced from a recording or transcript."""
    if resource_kind == "recording":
        recording = u.one("recordings", id=resource_id, live=False)
        if recording is None:
            return ()
        return tuple(
            transcript["id"]
            for transcript in u.rows(
                "transcripts", recording_id=resource_id, live=False
            )
        )
    if resource_kind == "transcript":
        transcript = u.one("transcripts", id=resource_id, live=False)
        return (transcript["id"],) if transcript else ()
    raise ValueError("확인할 수 없는 전사 자료 종류입니다.")


def resource_run_ids(
    u: UnitOfWork,
    resource_kind: Literal["recording", "transcript"],
    resource_id: str,
) -> tuple[str, ...] | None:
    """Return the originating run for a recording or its transcript."""
    if resource_kind == "recording":
        recording = u.one("recordings", id=resource_id, live=False)
    elif resource_kind == "transcript":
        transcript = u.one("transcripts", id=resource_id, live=False)
        recording = (
            u.one("recordings", id=transcript["recording_id"], live=False)
            if transcript
            else None
        )
    else:
        raise ValueError("확인할 수 없는 전사 자료 종류입니다.")
    if recording is None or not recording.get("run_id"):
        return None
    return (recording["run_id"],)
