"""실제 PostgreSQL을 사용해 단어집과 녹음 조각 경계를 검증한다."""

import builtins
import math
import os
import struct
import wave
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.bootstrap import Runtime
from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.transcription import audio_snapshot
from app.modules.transcription import service as transcription
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import LocalStorage, prepare_object, sha
from app.workers.engine import execute
from tests.fixtures.adapters import TestAdapters as FixtureAdapters
from tests.fixtures.pdf_fonts import nanum_font_paths


@pytest.fixture
def database(postgres_database_url):
    engine = sa.create_engine(postgres_database_url, hide_parameters=True)
    metadata.create_all(engine)
    yield engine
    engine.dispose()


def add_user(u, org_id: str, *, is_admin: bool) -> dict:
    user = u.add(
        "users",
        google_sub=str(uuid4()),
        email=f"{uuid4()}@example.test",
        display_name="가상 사용자",
        status="active",
        state_version=1,
    )
    u.add(
        "org_memberships",
        org_id=org_id,
        user_id=user["id"],
        is_admin=is_admin,
        active=True,
    )
    return user


def add_run(u, owner_id: str, template_id: str) -> dict:
    workflow = u.add("workflows", owner_id=owner_id, start_key=str(uuid4()))
    return u.add(
        "workflow_runs",
        workflow_id=workflow["id"],
        owner_id=owner_id,
        kind="initial",
        status="collecting",
        template_id=template_id,
        settings_snapshot={},
        period_start=u.timestamp,
        period_end=u.timestamp.replace(year=u.timestamp.year + 1),
        state_version=1,
        generation_input_snapshot=None,
    )


def entry(term: str, standard_form: str) -> dict:
    return {
        "term": term,
        "standard_form": standard_form,
        "aliases": [],
        "enabled": True,
    }


def make_wav() -> bytes:
    sample_rate = 16_000
    duration_seconds = 10
    output = BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        samples = b"".join(
            struct.pack(
                "<h",
                int(12_000 * math.sin(2 * math.pi * 440 * index / sample_rate)),
            )
            for index in range(sample_rate * duration_seconds)
        )
        audio.writeframes(samples)
    return output.getvalue()


def upload_recording(runtime, author_id: str, run_id: str, device_id: str) -> str:
    from app.platform.database.store import UnitOfWork

    wav = make_wav()
    split_at = 44 + 5 * 16_000 * 2
    chunks = (wav[:split_at], wav[split_at:])
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        recording = transcription.start(
            u,
            author_id,
            {
                "device_id": device_id,
                "mode": "meeting",
                "codec": "pcm_s16le",
                "container": "wav",
            },
            {"run_id": run_id},
            {},
            runtime,
        )
        for seq, audio in enumerate(chunks):
            body = {
                "chunk_key": f"wav-chunk-{seq}",
                "seq": seq,
                "offset_ms": seq * 5000,
                "duration_ms": 5000,
                "sha256": sha(audio),
                "file": audio,
            }
            transcription.chunk(
                u,
                author_id,
                body,
                {"recording_id": recording["id"], "seq": seq},
                {},
                runtime,
                prepared=prepare_object(runtime.storage, audio),
            )
        finished = transcription.finish(
            u,
            author_id,
            {"expected_chunk_count": 2, "duration_ms": 10_000},
            {"recording_id": recording["id"]},
            {},
            runtime,
        )
        assert finished["status"] == "ready"
        return u.one("jobs", target_id=recording["id"], kind="transcribe")["id"]


def test_팀_관리자만_단어집을_수정하고_예상_버전으로_충돌을_막는다(database):
    with database.begin() as conn:
        u = UnitOfWork(conn)
        org = u.add("organizations", name="가상 팀")
        admin_user = add_user(u, org["id"], is_admin=True)
        member = add_user(u, org["id"], is_admin=False)
        outsider = u.add(
            "users",
            google_sub=str(uuid4()),
            email=f"{uuid4()}@example.test",
            display_name="팀 외부 사용자",
            status="active",
            state_version=1,
        )
        app = SimpleNamespace()
        request = {
            "scope": "organization",
            "expected_version_id": None,
            "entries": [entry("구 버전", "표준 구 버전")],
        }
        created = transcription.create_dict(
            u, admin_user["id"], request, {"org_id": org["id"]}, {}, app
        )

        for actor in (member["id"], outsider["id"]):
            with pytest.raises(AppError) as list_denied:
                transcription.list_dict(u, actor, {}, {"org_id": org["id"]}, {}, app)
            assert list_denied.value.info["code"] == "RESOURCE_NOT_FOUND"
            with pytest.raises(AppError) as create_denied:
                transcription.create_dict(
                    u,
                    actor,
                    request,
                    {"org_id": org["id"]},
                    {},
                    app,
                )
            assert create_denied.value.info["code"] == "RESOURCE_NOT_FOUND"
            with pytest.raises(AppError) as denied:
                transcription.update_dict(
                    u,
                    actor,
                    {
                        **request,
                        "expected_version_id": created["version_id"],
                    },
                    {"org_id": org["id"], "dictionary_id": created["id"]},
                    {},
                    app,
                )
            assert denied.value.info["code"] == "RESOURCE_NOT_FOUND"

        with pytest.raises(AppError) as stale:
            transcription.update_dict(
                u,
                admin_user["id"],
                {**request, "expected_version_id": str(uuid4())},
                {"org_id": org["id"], "dictionary_id": created["id"]},
                {},
                app,
            )
        assert stale.value.info["code"] == "DICTIONARY_VERSION_CONFLICT"

        changed = transcription.update_dict(
            u,
            admin_user["id"],
            {
                "scope": "organization",
                "expected_version_id": created["version_id"],
                "entries": [entry("새 용어", "새 표준 용어")],
            },
            {"org_id": org["id"], "dictionary_id": created["id"]},
            {},
            app,
        )
        assert changed["version_no"] == 2
        assert changed["version_id"] != created["version_id"]
        assert u.get("dictionary_versions", created["version_id"])["entries"] == [
            entry("구 버전", "표준 구 버전")
        ]


def test_누락_조각은_재개할_수_있고_중복_전송은_한번만_저장하며_버전을_고정한다(
    database, tmp_path
):
    storage = LocalStorage(tmp_path / "audio")
    runtime = SimpleNamespace(
        storage=storage,
        config=SimpleNamespace(stt_model="test-model"),
    )
    with database.begin() as conn:
        u = UnitOfWork(conn)
        org = u.add("organizations", name="가상 팀")
        author = add_user(u, org["id"], is_admin=True)
        template = u.add(
            "report_templates",
            template_key="test-weekly",
            version=1,
            schema={"title": "테스트"},
            enabled=True,
        )
        run = add_run(u, author["id"], template["id"])
        device = u.add("devices", user_id=author["id"], last_seen_at=u.timestamp)
        first = transcription.create_dict(
            u,
            author["id"],
            {
                "scope": "test-weekly",
                "expected_version_id": None,
                "entries": [entry("CTF", "옛 표기")],
            },
            {"org_id": org["id"]},
            {},
            runtime,
        )
        rec = transcription.start(
            u,
            author["id"],
            {
                "device_id": device["id"],
                "mode": "meeting",
                "codec": "pcm_s16le",
                "container": "wav",
            },
            {"run_id": run["id"]},
            {},
            runtime,
        )
        audio0, audio1 = b"fixture-audio-0", b"fixture-audio-1"
        body0 = {
            "chunk_key": "chunk-0",
            "seq": 0,
            "offset_ms": 0,
            "duration_ms": 5000,
            "sha256": sha(audio0),
            "file": audio0,
        }
        prepared0 = prepare_object(storage, audio0)
        params = {"recording_id": rec["id"], "seq": 0}
        first_upload = transcription.chunk(
            u, author["id"], body0, params, {}, runtime, prepared=prepared0
        )
        duplicate_upload = transcription.chunk(
            u, author["id"], body0, params, {}, runtime, prepared=prepared0
        )
        assert first_upload["received_sequences"] == [0]
        assert duplicate_upload["received_sequences"] == [0]
        assert len(u.rows("audio_chunks", recording_id=rec["id"])) == 1

        conflicting = {**body0, "file": b"changed", "sha256": sha(b"changed")}
        with pytest.raises(AppError) as conflict:
            transcription.chunk(
                u,
                author["id"],
                conflicting,
                params,
                {},
                runtime,
            )
        assert conflict.value.info["code"] == "IDEMPOTENCY_CONFLICT"

        incomplete = transcription.finish(
            u,
            author["id"],
            {"expected_chunk_count": 2, "duration_ms": 10_000},
            {"recording_id": rec["id"]},
            {},
            runtime,
        )
        assert incomplete["status"] == "uploading"
        assert incomplete["missing_ranges"] == [{"start": 1, "end": 1}]
        assert not u.rows("jobs", target_id=rec["id"], kind="transcribe")

        interrupted = transcription.interrupt(
            u,
            author["id"],
            {},
            {"recording_id": rec["id"]},
            {},
            runtime,
        )
        assert interrupted["status"] == "interrupted"
        body1 = {
            "chunk_key": "chunk-1",
            "seq": 1,
            "offset_ms": 5000,
            "duration_ms": 5000,
            "sha256": sha(audio1),
            "file": audio1,
        }
        transcription.chunk(
            u,
            author["id"],
            body1,
            {"recording_id": rec["id"], "seq": 1},
            {},
            runtime,
            prepared=prepare_object(storage, audio1),
        )
        recovered = transcription.get_recording(
            u, author["id"], {}, {"recording_id": rec["id"]}, {}, runtime
        )
        assert recovered["received_sequences"] == [0, 1]
        assert recovered["missing_ranges"] == []
        complete = transcription.finish(
            u,
            author["id"],
            {"expected_chunk_count": 2, "duration_ms": 10_000},
            {"recording_id": rec["id"]},
            {},
            runtime,
        )
        assert complete["status"] == "ready"
        job = u.one("jobs", target_id=rec["id"], kind="transcribe")
        assert job["input_ref"]["dictionary_version_id"] == first["version_id"]

        second = transcription.update_dict(
            u,
            author["id"],
            {
                "scope": "test-weekly",
                "expected_version_id": first["version_id"],
                "entries": [entry("CTF", "새 표기")],
            },
            {"org_id": org["id"], "dictionary_id": first["id"]},
            {},
            runtime,
        )
        assert second["version_id"] != job["input_ref"]["dictionary_version_id"]
        pinned = transcription.fixed_dictionary(
            u, author["id"], job["input_ref"]["dictionary_version_id"]
        )
        assert pinned[0]["standard_form"] == "옛 표기"
        terms = [item["standard_form"] for item in pinned]
        fake_config = SimpleNamespace(
            app_env="test", use_test_adapters=True, storage_dir=tmp_path / "storage"
        )
        fake_segments = FixtureAdapters(fake_config).transcribe(
            b"synthetic-audio", "wav", terms
        )
        assert fake_segments[0]["raw_text"] == "가상 회의 전사"

        transcript_id = transcription.transcribe_job(
            u,
            job,
            runtime,
            [
                {
                    "start_ms": 0,
                    "end_ms": 5000,
                    "raw_text": "CTF",
                    "corrected_text": "CTF",
                }
            ],
            job["input_ref"]["dictionary_version_id"],
            None,
            {"source": "test-adapter"},
        )
        saved = u.get("transcripts", transcript_id)
        assert saved["dictionary_version_id"] == first["version_id"]
        assert saved["raw_text"] == "CTF"
        assert saved["corrected_text"] == "옛 표기"
        assert u.get("dictionary_versions", first["version_id"])["entries"] == [
            entry("CTF", "옛 표기")
        ]


def test_합성_wav_청크는_실제_worker와_고정_단어집_버전으로_전사된다(
    database, postgres_database_url, tmp_path
):
    pytest.importorskip("av", reason="`uv sync --locked --extra models`가 필요합니다")
    regular, bold = nanum_font_paths()
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
        document_index_backend="memory",
        storage_dir=tmp_path / "storage",
        session_secret="test-session-secret",
        stt_model="test-adapter",
        pdf_font_regular=regular,
        pdf_font_bold=bold,
    )
    runtime = Runtime(config)
    try:
        metadata.create_all(runtime.engine)
        with database.begin() as conn:
            u = UnitOfWork(conn)
            org = u.add("organizations", name="가상 팀")
            author = add_user(u, org["id"], is_admin=True)
            template = u.add(
                "report_templates",
                template_key="test-weekly",
                version=1,
                schema={"title": "테스트"},
                enabled=True,
            )
            run = add_run(u, author["id"], template["id"])
            device = u.add("devices", user_id=author["id"], last_seen_at=u.timestamp)
            first = transcription.create_dict(
                u,
                author["id"],
                {
                    "scope": "test-weekly",
                    "expected_version_id": None,
                    "entries": [entry("회의", "실무회의")],
                },
                {"org_id": org["id"]},
                {},
                runtime,
            )

        first_job_id = upload_recording(runtime, author["id"], run["id"], device["id"])
        with database.begin() as conn:
            u = UnitOfWork(conn)
            job = u.get("jobs", first_job_id)
            recording = u.get("recordings", job["target_id"])
            original = audio_snapshot(u, recording)
            first_chunk = u.one("audio_chunks", recording_id=recording["id"], seq=0)
            u.change("audio_chunks", {"id": first_chunk["id"]}, sha256="0" * 64)
            with pytest.raises(AppError) as mismatch:
                audio_snapshot(u, recording)
            assert mismatch.value.info["code"] == "INVALID_CONTENT"
            u.change(
                "audio_chunks", {"id": first_chunk["id"]}, sha256=first_chunk["sha256"]
            )
            assert audio_snapshot(u, recording) == original
        with database.begin() as locked_connection:
            locked = transcription.recording_by_id(
                UnitOfWork(locked_connection), recording["id"], lock=True
            )
            assert locked["id"] == recording["id"]
            with pytest.raises(sa.exc.DBAPIError) as failure:
                with database.begin() as other_connection:
                    other_connection.execute(
                        sa.text("SET LOCAL lock_timeout = '100ms'")
                    )
                    UnitOfWork(other_connection).change(
                        "recordings", {"id": recording["id"]}, status="interrupted"
                    )
            assert failure.value.orig.sqlstate == "55P03"
        assert execute(runtime, first_job_id) is True
        with database.begin() as conn:
            u = UnitOfWork(conn)
            first_transcript = u.one(
                "transcripts", recording_id=u.one("jobs", id=first_job_id)["target_id"]
            )
            assert first_transcript["status"] == "ready"
            assert first_transcript["dictionary_version_id"] == first["version_id"]
            assert first_transcript["raw_text"] == "가상 회의 전사"
            assert first_transcript["corrected_text"] == "가상 실무회의 전사"
            first_transcript_id = first_transcript["id"]

            second = transcription.update_dict(
                u,
                author["id"],
                {
                    "scope": "test-weekly",
                    "expected_version_id": first["version_id"],
                    "entries": [entry("회의", "점검회의")],
                },
                {"org_id": org["id"], "dictionary_id": first["id"]},
                {},
                runtime,
            )

        second_job_id = upload_recording(runtime, author["id"], run["id"], device["id"])
        with database.begin() as conn:
            second_job = UnitOfWork(conn).get("jobs", second_job_id)
            assert (
                second_job["input_ref"]["dictionary_version_id"] == second["version_id"]
            )
        assert execute(runtime, second_job_id) is True

        with database.begin() as conn:
            u = UnitOfWork(conn)
            first_saved = u.get("transcripts", first_transcript_id)
            second_transcript = u.one(
                "transcripts",
                recording_id=u.get("jobs", second_job_id)["target_id"],
            )
            assert first_saved["dictionary_version_id"] == first["version_id"]
            assert first_saved["corrected_text"] == "가상 실무회의 전사"
            assert second_transcript["dictionary_version_id"] == second["version_id"]
            assert second_transcript["raw_text"] == "가상 회의 전사"
            assert second_transcript["corrected_text"] == "가상 점검회의 전사"
            assert u.get("jobs", first_job_id)["status"] == "succeeded"
            assert u.get("jobs", second_job_id)["status"] == "succeeded"
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


@pytest.mark.skipif(
    os.getenv("HAEJWO_RUN_REAL_STT") != "1",
    reason="실제 모델 전사는 HAEJWO_RUN_REAL_STT=1에서만 실행합니다.",
)
def test_실제_한국어_webm_전사와_worker_실패를_저장한다(
    database, postgres_database_url, tmp_path
):
    """실제 잠금 모델을 격리 Worker 경로에서 검증한다."""
    av = pytest.importorskip(
        "av", reason="`uv sync --locked --extra models`가 필요합니다"
    )
    from app.platform.speech_recognition import FasterWhisperAdapter

    regular, bold = nanum_font_paths()
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
        document_index_backend="memory",
        storage_dir=tmp_path / "storage",
        session_secret="test-session-secret",
        pdf_font_regular=regular,
        pdf_font_bold=bold,
    )
    runtime = Runtime(config)
    audio = (
        Path(__file__).parent / "fixtures/synthetic_korean_meeting.webm"
    ).read_bytes()
    with av.open(BytesIO(audio)) as source:
        duration_ms = round(source.duration * 1000 / av.time_base)

    def upload(data: bytes, author_id: str, run_id: str, device_id: str) -> str:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            recording = transcription.start(
                u,
                author_id,
                {
                    "device_id": device_id,
                    "mode": "meeting",
                    "codec": "opus",
                    "container": "webm",
                },
                {"run_id": run_id},
                {},
                runtime,
            )
            transcription.chunk(
                u,
                author_id,
                {
                    "chunk_key": f"webm-{recording['id']}",
                    "seq": 0,
                    "offset_ms": 0,
                    "duration_ms": duration_ms,
                    "sha256": sha(data),
                    "file": data,
                },
                {"recording_id": recording["id"], "seq": 0},
                {},
                runtime,
                prepared=prepare_object(runtime.storage, data),
            )
            transcription.finish(
                u,
                author_id,
                {"expected_chunk_count": 1, "duration_ms": duration_ms},
                {"recording_id": recording["id"]},
                {},
                runtime,
            )
            return u.one("jobs", target_id=recording["id"], kind="transcribe")["id"]

    try:
        metadata.create_all(runtime.engine)
        with database.begin() as connection:
            u = UnitOfWork(connection)
            org = u.add("organizations", name="실제 STT 통합 검증")
            author = add_user(u, org["id"], is_admin=True)
            template = u.add(
                "report_templates",
                template_key="test-weekly",
                version=1,
                schema={"title": "테스트"},
                enabled=True,
            )
            run = add_run(u, author["id"], template["id"])
            device = u.add("devices", user_id=author["id"], last_seen_at=u.timestamp)

        runtime.adapters.transcribe = FasterWhisperAdapter(
            runtime.config.stt_model
        ).transcribe
        job_id = upload(audio, author["id"], run["id"], device["id"])
        assert execute(runtime, job_id)

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", job_id)
            recording = u.get("recordings", job["target_id"])
            transcript = u.one("transcripts", recording_id=recording["id"])
            assert job["status"] == "succeeded"
            assert recording["status"] == "ready"
            assert transcript["status"] == "ready"
            assert transcript["model_id"] == runtime.config.stt_model
            assert transcript["raw_text"].strip()
            assert any(
                word in transcript["raw_text"] for word in ("회의", "일정", "확인")
            )
            assert transcript["segments"]
            assert all(
                0 <= segment["start_ms"] < segment["end_ms"] <= duration_ms
                for segment in transcript["segments"]
            )

        malformed_job_id = upload(
            b"not a WebM audio stream", author["id"], run["id"], device["id"]
        )
        assert execute(runtime, malformed_job_id) is False
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            failed_job = u.get("jobs", malformed_job_id)
            failed_recording = u.get("recordings", failed_job["target_id"])
            assert failed_job["status"] == "failed"
            assert failed_job["error_code"] == "EXTRACTION_FAILED"
            assert failed_recording["status"] == "ready"
            input_item = u.one("input_items", recording_id=failed_recording["id"])
            assert input_item["status"] == "failed"
            assert input_item["error_code"] == "EXTRACTION_FAILED"
            assert u.one("transcripts", recording_id=failed_recording["id"]) is None
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def test_stt_models_extra가_없으면_worker가_재시도없이_실패를_노출한다(
    database, postgres_database_url, tmp_path, monkeypatch
):
    from app.modules.workflow.service import job_dto
    from app.platform.speech_recognition import FasterWhisperAdapter

    regular, bold = nanum_font_paths()
    runtime = Runtime(
        Config(
            _env_file=None,
            app_env="test",
            use_test_adapters=True,
            cookie_secure=False,
            database_url=postgres_database_url,
            document_index_backend="memory",
            storage_dir=tmp_path / "storage",
            session_secret="test-session-secret",
            pdf_font_regular=regular,
            pdf_font_bold=bold,
        )
    )
    original_import = builtins.__import__

    def import_without_models(name, *args, **kwargs):
        if name == "faster_whisper":
            raise ModuleNotFoundError("faster_whisper test dependency is absent")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_models)
    runtime.adapters.transcribe = FasterWhisperAdapter(
        runtime.config.stt_model
    ).transcribe

    try:
        metadata.create_all(runtime.engine)
        with database.begin() as connection:
            u = UnitOfWork(connection)
            org = u.add("organizations", name="STT 의존성 누락 검증")
            author = add_user(u, org["id"], is_admin=True)
            template = u.add(
                "report_templates",
                template_key="test-weekly",
                version=1,
                schema={"title": "테스트"},
                enabled=True,
            )
            run = add_run(u, author["id"], template["id"])
            device = u.add("devices", user_id=author["id"], last_seen_at=u.timestamp)
            recording = transcription.start(
                u,
                author["id"],
                {
                    "device_id": device["id"],
                    "mode": "meeting",
                    "codec": "opus",
                    "container": "webm",
                },
                {"run_id": run["id"]},
                {},
                runtime,
            )
            audio = b"test audio reaches the STT adapter"
            transcription.chunk(
                u,
                author["id"],
                {
                    "chunk_key": "missing-model-chunk",
                    "seq": 0,
                    "offset_ms": 0,
                    "duration_ms": 1000,
                    "sha256": sha(audio),
                    "file": audio,
                },
                {"recording_id": recording["id"], "seq": 0},
                {},
                runtime,
                prepared=prepare_object(runtime.storage, audio),
            )
            transcription.finish(
                u,
                author["id"],
                {"expected_chunk_count": 1, "duration_ms": 1000},
                {"recording_id": recording["id"]},
                {},
                runtime,
            )
            job = u.one("jobs", target_id=recording["id"], kind="transcribe")
            job_id = job["id"]

        assert execute(runtime, job_id) is False

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            failed_job = u.get("jobs", job_id)
            visible_job = job_dto(failed_job)
            assert failed_job["status"] == "failed"
            assert failed_job["error_code"] == "INTEGRATION_UNAVAILABLE"
            assert failed_job["error_info"]["retryable"] is False
            assert failed_job["error_info"]["external_result"] == "not_started"
            assert failed_job["attempt_count"] == 1
            input_item = u.one("input_items", recording_id=failed_job["target_id"])
            assert input_item["status"] == "failed"
            assert input_item["error_code"] == "INTEGRATION_UNAVAILABLE"
            assert visible_job["status"] == "failed"
            assert visible_job["error_code"] == "INTEGRATION_UNAVAILABLE"
            assert visible_job["error"]["retryable"] is False
            assert visible_job["error"]["external_result"] == "not_started"
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def test_실패한_전사_job_재시도는_연결된_입력만_복구한다(
    database, postgres_database_url, tmp_path
):
    regular, bold = nanum_font_paths()
    runtime = Runtime(
        Config(
            _env_file=None,
            app_env="test",
            use_test_adapters=True,
            cookie_secure=False,
            database_url=postgres_database_url,
            document_index_backend="memory",
            storage_dir=tmp_path / "storage",
            session_secret="test-session-secret",
            stt_model="test-adapter",
            pdf_font_regular=regular,
            pdf_font_bold=bold,
        )
    )
    try:
        metadata.create_all(runtime.engine)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            org = u.add("organizations", name="전사 재시도 테스트")
            author = add_user(u, org["id"], is_admin=True)
            template = u.add(
                "report_templates",
                template_key="test-weekly",
                version=1,
                schema={"title": "테스트"},
                enabled=True,
            )
            run = add_run(u, author["id"], template["id"])
            device = u.add("devices", user_id=author["id"], last_seen_at=u.timestamp)

        job_id = upload_recording(runtime, author["id"], run["id"], device["id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            excluded = u.add(
                "input_items",
                run_id=run["id"],
                input_key="explicitly-excluded",
                source_kind="direct",
                client_filename="excluded.txt",
                status="excluded",
                excluded_at=u.timestamp,
                excluded_by=author["id"],
            )

        calls = 0

        def transient_then_success(data, container, terms):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise AppError(
                    "INTEGRATION_UNAVAILABLE",
                    503,
                    retryable=True,
                    auto_retry=False,
                    external_result="not_started",
                )
            return [
                {
                    "start_ms": 0,
                    "end_ms": 1000,
                    "raw_text": "재시도 성공",
                    "corrected_text": "재시도 성공",
                }
            ]

        runtime.adapters.transcribe = transient_then_success
        assert execute(runtime, job_id) is False
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", job_id)
            recording = u.get("recordings", job["target_id"])
            failed_input = u.one("input_items", recording_id=recording["id"])
            assert job["status"] == "failed"
            assert failed_input["status"] == "failed"
            assert u.get("input_items", excluded["id"])["status"] == "excluded"

            from app.use_cases.workflow_flow import retry_job

            retried = retry_job(
                u,
                author["id"],
                {},
                {"job_id": job_id},
                {},
                runtime,
            )
            assert retried["status"] == "pending"
            assert u.get("input_items", failed_input["id"])["status"] == "acquiring"
            assert u.get("input_items", excluded["id"])["status"] == "excluded"

        assert execute(runtime, job_id)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", job_id)
            recording = u.get("recordings", job["target_id"])
            saved_input = u.one("input_items", recording_id=recording["id"])
            transcript = u.one("transcripts", recording_id=recording["id"])
            assert job["status"] == "succeeded"
            assert saved_input["status"] == "valid"
            assert transcript["status"] == "ready"
            assert u.get("input_items", excluded["id"])["status"] == "excluded"
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def test_제외한_녹음의_실패한_전사_job은_재시도하지_않는다(
    database, postgres_database_url, tmp_path
):
    regular, bold = nanum_font_paths()
    runtime = Runtime(
        Config(
            _env_file=None,
            app_env="test",
            use_test_adapters=True,
            cookie_secure=False,
            database_url=postgres_database_url,
            document_index_backend="memory",
            storage_dir=tmp_path / "storage",
            session_secret="test-session-secret",
            stt_model="test-adapter",
            pdf_font_regular=regular,
            pdf_font_bold=bold,
        )
    )
    try:
        metadata.create_all(runtime.engine)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            org = u.add("organizations", name="제외된 녹음 재시도 테스트")
            author = add_user(u, org["id"], is_admin=True)
            template = u.add(
                "report_templates",
                template_key="test-weekly",
                version=1,
                schema={"title": "테스트"},
                enabled=True,
            )
            run = add_run(u, author["id"], template["id"])
            device = u.add("devices", user_id=author["id"], last_seen_at=u.timestamp)

        job_id = upload_recording(runtime, author["id"], run["id"], device["id"])

        def fail_transcription(data, container, terms):
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                retryable=True,
                auto_retry=False,
                external_result="not_started",
            )

        runtime.adapters.transcribe = fail_transcription
        assert execute(runtime, job_id) is False

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", job_id)
            recording = u.get("recordings", job["target_id"])
            input_item = u.one("input_items", recording_id=recording["id"])
            assert job["status"] == "failed"
            assert input_item["status"] == "failed"

            from app.use_cases.input_flow import resolve_input
            from app.use_cases.workflow_flow import retry_job

            resolve_input(
                u,
                author["id"],
                {"action": "exclude"},
                {"input_id": input_item["id"]},
                {},
                runtime,
            )
            assert u.get("input_items", input_item["id"])["status"] == "excluded"

            with pytest.raises(AppError) as error:
                retry_job(u, author["id"], {}, {"job_id": job_id}, {}, runtime)

            assert error.value.status == 409
            assert error.value.info["code"] == "JOB_NOT_RETRYABLE"
            saved_job = u.get("jobs", job_id)
            assert saved_job["status"] == "failed"
            assert saved_job["recovery_round"] == job["recovery_round"]
            assert saved_job["attempt_count"] == job["attempt_count"]
            assert u.get("input_items", input_item["id"])["status"] == "excluded"
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()
