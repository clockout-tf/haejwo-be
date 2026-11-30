from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.contracts import dto, page
from app.core.exceptions import require
from app.modules.auth.service import admin
from app.modules.workflow.service import register_job, run_access
from app.platform.database.store import uid
from app.platform.storage.files import create_ref, sha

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
    )


def start(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    r = run_access(u, p["run_id"], a, True)
    require(r["status"] == "collecting" and r["generation_input_snapshot"] is None)
    u.owner("devices", b["device_id"], a, "user_id")
    require(len(u.rows("input_items", run_id=r["id"])) < 20, "FILE_COUNT_LIMIT", 413)
    rec = u.add(
        "recordings",
        run_id=r["id"],
        owner_id=a,
        status="recording",
        duration_ms=0,
        missing_ranges=[],
        **b,
    )
    from app.modules.document.service import add_recording_input

    add_recording_input(u, r["id"], rec["id"])
    return recording_dto(u, rec)


def get_recording(
    u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime
) -> dict:
    return recording_dto(u, u.owner("recordings", p["recording_id"], a))


def chunk_context(
    u: UnitOfWork, a: str, b: dict, p: dict, *, lock: bool = False
) -> tuple[dict, dict | None]:
    r = u.owner("recordings", p["recording_id"], a, lock=lock)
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
    )
    u.add("audio_chunks", id=cid, recording_id=r["id"], file_ref_id=ref["id"], **fields)
    u.change(
        "recordings",
        {"id": r["id"]},
        duration_ms=max(r["duration_ms"], b["offset_ms"] + b["duration_ms"]),
    )
    return get_recording(u, a, b, p, q, app)


def dictionary_for_run(u: UnitOfWork, run: dict) -> str | None:
    """One version can be recorded by the existing contract; never guess an \
ambiguous scope."""
    template = u.get("report_templates", run["template_id"])
    exact, general = [], []
    for member in u.rows("org_memberships", user_id=run["owner_id"], active=True):
        for dictionary in u.rows("dictionaries", org_id=member["org_id"]):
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
            elif dictionary["scope"].casefold() in {
                "organization",
                "org",
                "all",
                "조직",
            }:
                general.append(version)
    candidates = exact or general
    require(
        len(candidates) <= 1,
        "INVALID_STATE",
        409,
        "같은 적용 범위의 활성 단어집이 여러 개입니다. 관리자에게 범위 정리를 요청하세요.",
    )
    return candidates[0]["id"] if candidates else None


def fixed_dictionary(
    u: UnitOfWork, owner_id: str, version_id: str | None
) -> list[dict]:
    if version_id is None:
        return []
    version = u.get("dictionary_versions", version_id)
    dictionary = u.get("dictionaries", version["dictionary_id"])
    require(
        u.one(
            "org_memberships",
            user_id=owner_id,
            org_id=dictionary["org_id"],
            active=True,
        ),
        "ACCESS_DENIED",
        403,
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
    r = u.owner("recordings", p["recording_id"], a, lock=True)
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
            },
        )
    return get_recording(u, a, b, p, q, app)


def interrupt(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    r = u.owner("recordings", p["recording_id"], a)
    require(r["status"] in {"recording", "uploading"})
    u.change("recordings", {"id": r["id"]}, status="interrupted")
    return get_recording(u, a, b, p, q, app)


def transcript_catalog(segments: list[dict], duration_ms: int) -> list[dict[str, str]]:
    result = []
    seen = set()
    for segment in segments:
        start, end = segment["start_ms"], segment["end_ms"]
        require(
            type(start) is int and type(end) is int and 0 <= start < end <= duration_ms,
            "INVALID_CONTENT",
            422,
            "전사 시간 범위가 실제 녹음과 일치하지 않습니다.",
        )
        locator = f"ms:{start}-{end}"
        require(locator not in seen, "INVALID_CONTENT", 422)
        seen.add(locator)
        if segment["corrected_text"].strip():
            result.append({"locator": locator, "text": segment["corrected_text"]})
    require(bool(result), "EXTRACTION_FAILED", 422)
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
    entries = fixed_dictionary(u, rec["owner_id"], dictionary_id)
    seg = correct_segments(segments, entries)
    require(seg and any(s["raw_text"].strip() for s in seg), "EXTRACTION_FAILED", 422)
    transcript_catalog(seg, rec["duration_ms"])
    if compressed is not None:
        ref = create_ref(
            u,
            app.storage,
            rec["owner_id"],
            "audio",
            rec["id"],
            "recording.flac",
            "audio/flac",
            compressed,
            prepared=prepared_object,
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
    )
    from app.modules.document.service import complete_recording_input

    complete_recording_input(u, rec["id"], transcript["id"])
    return transcript["id"]


def transcript(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    r = u.get("transcripts", p["transcript_id"])
    rec = u.get("recordings", r["recording_id"])
    run_access(u, rec["run_id"], a)
    return dto("Transcript", r)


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
    admin(u, a, p["org_id"])
    return page([dict_dto(u, r) for r in u.rows("dictionaries", org_id=p["org_id"])], q)


def create_dict(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    org = u.get("organizations", p["org_id"], lock=True)
    admin(u, a, p["org_id"])
    require(org["retired_at"] is None, "RESOURCE_NOT_FOUND", 404)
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
    u.change("organizations", {"id": org["id"]}, revision=org["revision"] + 1)
    return dict_dto(u, u.get("dictionaries", d["id"]))


def update_dict(u: UnitOfWork, a: str, b: dict, p: dict, q: dict, app: Runtime) -> dict:
    org = u.get("organizations", p["org_id"], lock=True)
    admin(u, a, p["org_id"])
    require(org["retired_at"] is None, "RESOURCE_NOT_FOUND", 404)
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
    u.change("organizations", {"id": org["id"]}, revision=org["revision"] + 1)
    return dict_dto(u, u.get("dictionaries", d["id"]))


OPERATIONS = {
    "startRecording": start,
    "getRecording": get_recording,
    "putAudioChunk": chunk,
    "finishRecording": finish,
    "interruptRecording": interrupt,
    "getTranscript": transcript,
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
