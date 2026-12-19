"""실제 PostgreSQL을 사용해 단어집과 녹음 조각 경계를 검증한다."""

import builtins
import math
import struct
import wave
from io import BytesIO
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.bootstrap import Runtime
from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.transcription import service as transcription
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import prepare_object, sha
from app.workers.engine import execute
from tests.fixtures.pdf_fonts import pdf_font_paths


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


def make_wav(duration_seconds: int = 10, *, silent: bool = False) -> bytes:
    sample_rate = 16_000
    output = BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        samples = (
            bytes(sample_rate * duration_seconds * 2)
            if silent
            else b"".join(
                struct.pack(
                    "<h",
                    int(12_000 * math.sin(2 * math.pi * 440 * index / sample_rate)),
                )
                for index in range(sample_rate * duration_seconds)
            )
        )
        audio.writeframes(samples)
    return output.getvalue()


def test_stt_모델_준비_실패는_외부효과_없이_재시도할수있다(monkeypatch):
    from app.platform.speech_recognition import FasterWhisperAdapter

    original_import = builtins.__import__

    def import_without_models(name, *args, **kwargs):
        if name == "faster_whisper":
            raise ModuleNotFoundError("model package unavailable")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_models)
    adapter = FasterWhisperAdapter("large-v3-turbo")

    with pytest.raises(AppError) as error:
        adapter.preload()

    assert error.value.info["code"] == "INTEGRATION_UNAVAILABLE"
    assert error.value.info["external_result"] == "not_started"
    assert error.value.info["retryable"] is True


def test_wav_인코딩_의존성_누락은_외부효과_없이_재시도할수있다(monkeypatch):
    from app.modules.transcription.audio import prepare_audio

    original_import = builtins.__import__

    def import_without_av(name, *args, **kwargs):
        if name == "av":
            raise ModuleNotFoundError("audio codec package unavailable")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_av)

    with pytest.raises(AppError) as error:
        prepare_audio(make_wav(), "pcm_s16le", "wav")

    assert error.value.info["code"] == "INTEGRATION_UNAVAILABLE"
    assert error.value.info["external_result"] == "not_started"
    assert error.value.info["retryable"] is True


def test_전사_종료_시각_100밀리초_초과는_녹음_끝으로_보정한다():
    from app.modules.transcription.service import validated_segments

    segments = validated_segments(
        [
            {
                "start_ms": 47_000,
                "end_ms": 48_100,
                "raw_text": "가상 발화",
                "corrected_text": "가상 발화",
            }
        ],
        48_000,
    )

    assert segments[0]["end_ms"] == 48_000


def test_전사_종료_시각_100밀리초_초과분은_저장하지_않는다():
    from app.modules.transcription.service import validated_segments

    with pytest.raises(AppError) as error:
        validated_segments(
            [
                {
                    "start_ms": 47_000,
                    "end_ms": 48_101,
                    "raw_text": "가상 발화",
                    "corrected_text": "가상 발화",
                }
            ],
            48_000,
        )

    assert error.value.info["code"] == "INVALID_CONTENT"


def test_무음으로_판정된_전사_문장은_유효_발화로_저장하지_않는다():
    from app.modules.transcription.service import validated_segments

    with pytest.raises(AppError) as error:
        validated_segments(
            [
                {
                    "start_ms": 100,
                    "end_ms": 2_000,
                    "raw_text": "무음에서 만들어진 가상 문장",
                    "corrected_text": "무음에서 만들어진 가상 문장",
                    "no_speech_prob": 0.9,
                }
            ],
            10_000,
        )

    assert error.value.info["code"] == "EXTRACTION_FAILED"
    assert "다시 녹음" in error.value.info["message"]


def test_유효한_발화만_전사_구간에_저장하고_모델_진단값은_제외한다():
    from app.modules.transcription.service import validated_segments

    segments = validated_segments(
        [
            {
                "start_ms": 100,
                "end_ms": 2_000,
                "raw_text": "가상 정상 발화",
                "corrected_text": "가상 정상 발화",
                "no_speech_prob": 0.1,
            }
        ],
        10_000,
    )

    assert segments[0]["raw_text"] == "가상 정상 발화"
    assert "no_speech_prob" not in segments[0]


def test_녹음_범위_밖에서_시작한_전사_구간은_제외하고_무음은_재녹음을_안내한다():
    from app.modules.transcription.service import transcript_catalog

    catalog = transcript_catalog(
        [
            {
                "start_ms": 1_000,
                "end_ms": 2_000,
                "raw_text": "가상 발화",
                "corrected_text": "가상 발화",
            },
            {
                "start_ms": 48_000,
                "end_ms": 49_000,
                "raw_text": "범위 밖 발화",
                "corrected_text": "범위 밖 발화",
            },
        ],
        48_000,
    )
    assert [segment["locator"] for segment in catalog] == ["ms:1000-2000"]

    with pytest.raises(AppError) as error:
        transcript_catalog([], 48_000)
    assert error.value.info["code"] == "EXTRACTION_FAILED"
    assert "다시 녹음" in error.value.info["message"]


def upload_recording(
    runtime,
    author_id: str,
    run_id: str,
    device_id: str,
    *,
    duration_ms: int = 10_000,
    silent: bool = False,
) -> str:
    from app.platform.database.store import UnitOfWork

    wav = make_wav(math.ceil(duration_ms / 1000), silent=silent)
    pcm = wav[44 : 44 + duration_ms * 32]
    chunks = []
    chunk_durations = []
    for offset_ms in range(0, duration_ms, 5000):
        chunk_duration = min(5000, duration_ms - offset_ms)
        start = offset_ms * 32
        end = start + chunk_duration * 32
        payload = pcm[start:end]
        if not chunks:
            payload = wav[:44] + payload
        chunks.append(payload)
        chunk_durations.append(chunk_duration)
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
                "initial_classification": "L1",
            },
            {"run_id": run_id},
            {},
            runtime,
        )
        offset_ms = 0
        for seq, (audio, chunk_duration) in enumerate(zip(chunks, chunk_durations)):
            body = {
                "chunk_key": f"wav-chunk-{seq}",
                "seq": seq,
                "offset_ms": offset_ms,
                "duration_ms": chunk_duration,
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
            offset_ms += chunk_duration
        finished = transcription.finish(
            u,
            author_id,
            {"expected_chunk_count": len(chunks), "duration_ms": duration_ms},
            {"recording_id": recording["id"]},
            {},
            runtime,
        )
        assert finished["status"] == "ready"
        return u.one("jobs", target_id=recording["id"], kind="transcribe")["id"]


def test_STT_저장_실패는_원인코드를_내부_시도기록에만_남긴다(
    postgres_database_url, tmp_path, monkeypatch, caplog
):
    from app.modules.transcription import audio
    from app.modules.workflow.service import job_dto
    from app.workers import processing

    regular, bold = pdf_font_paths()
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
            org = u.add("organizations", name="STT 저장 실패 검증")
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
        monkeypatch.setattr(
            audio,
            "prepare_audio",
            lambda data, codec, container: (data, container, None, {}),
        )
        runtime.adapters.transcribe = lambda *args: [
            {
                "start_ms": 0,
                "end_ms": 10_000,
                "raw_text": "가상 전사 내용",
                "corrected_text": "가상 전사 내용",
            }
        ]

        def fail_save(*args, **kwargs):
            raise AppError("INVALID_STATE", 409, "원문이 포함된 오류 메시지")

        monkeypatch.setattr(processing, "finish_call", fail_save)
        assert execute(runtime, job_id) is False

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", job_id)
            attempt = u.one(
                "job_attempts", job_id=job_id, lease_epoch=job["lease_epoch"]
            )
            item = u.one("input_items", recording_id=job["target_id"])
            public_error = job_dto(job)["error"]
            assert job["status"] == "unknown"
            assert job["error_code"] == "RESULT_UNKNOWN"
            assert "cause_code" not in job["error_info"]
            assert "cause_code" not in public_error
            assert attempt["error_info"]["cause_code"] == "INVALID_STATE"
            assert attempt["error_info"]["failure_stage"] == "transcription_persistence"
            assert attempt["error_info"]["cause_retryable"] is False
            assert item["status"] == "failed"
            assert u.one("transcripts", recording_id=job["target_id"]) is None

        assert "cause_code=INVALID_STATE" in caplog.text
        assert "가상 전사 내용" not in caplog.text
        assert "원문이 포함된 오류 메시지" not in caplog.text
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


@pytest.mark.parametrize(
    ("duration_ms", "end_ms", "expected_success"),
    [(10_000, 10_100, True), (10_000, 10_101, False), (48_720, 59_000, False)],
)
def test_STT_종료_초과_경계와_48초_녹음의_59초_구간을_검증한다(
    database,
    postgres_database_url,
    tmp_path,
    monkeypatch,
    duration_ms,
    end_ms,
    expected_success,
):
    from app.modules.transcription import audio

    regular, bold = pdf_font_paths()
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
            org = u.add("organizations", name="STT 경계 보정 검증")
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

        job_id = upload_recording(
            runtime,
            author["id"],
            run["id"],
            device["id"],
            duration_ms=duration_ms,
        )
        monkeypatch.setattr(
            audio,
            "prepare_audio",
            lambda data, codec, container: (data, container, None, {}),
        )
        runtime.adapters.transcribe = lambda *args: [
            {
                "start_ms": 9_000,
                "end_ms": end_ms,
                "raw_text": "가상 전사 내용",
                "corrected_text": "가상 전사 내용",
            }
        ]

        assert execute(runtime, job_id) is expected_success

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", job_id)
            recording = u.get("recordings", job["target_id"])
            item = u.one("input_items", recording_id=recording["id"])
            transcript = u.one("transcripts", recording_id=recording["id"])
            if expected_success:
                assert job["status"] == "succeeded"
                assert item["status"] == "valid"
                assert transcript["segments"][0]["end_ms"] == 10_000
            else:
                assert job["status"] == "failed"
                assert job["error_code"] == "INVALID_CONTENT"
                assert item["status"] == "failed"
                assert transcript is None
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


@pytest.mark.parametrize(
    ("external_started", "expected_job_status"),
    [(True, "unknown"), (False, "cancelled")],
)
def test_전사중_endRun은_외부_결과를_저장하지_않고_명시적_상태로_종료한다(
    database, postgres_database_url, tmp_path, external_started, expected_job_status
):
    from app.modules.workflow.jobs import claim_job
    from app.modules.workflow.service import record_external_effect_start
    from app.use_cases import workflow_flow

    regular, bold = pdf_font_paths()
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
            org = u.add("organizations", name="전사 중 업무 종료 경합")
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
            running_job = claim_job(u, job_id, "stt-test-worker")
            assert running_job["status"] == "running"
            if external_started:
                record_external_effect_start(u, running_job["attempt_id"])

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            workflow_flow.end_run(
                u,
                author["id"],
                {},
                {"run_id": run["id"]},
                {},
                runtime,
            )

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("workflow_runs", run["id"])["status"] == "ended"
            ended_job = u.get("jobs", job_id)
            assert ended_job["status"] == expected_job_status
            if external_started:
                assert ended_job["error_code"] == "RESULT_UNKNOWN"
            item = u.one("input_items", recording_id=ended_job["target_id"])
            assert item["status"] == "failed"
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def test_stt_models_extra가_없으면_외부효과_전에_재시도_대기한다(
    database, postgres_database_url, tmp_path, monkeypatch
):
    from app.modules.workflow.service import job_dto
    from app.platform.speech_recognition import FasterWhisperAdapter

    regular, bold = pdf_font_paths()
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
    adapter = FasterWhisperAdapter(runtime.config.stt_model)
    runtime.adapters.prepare_transcription = adapter.preload
    runtime.adapters.transcribe = adapter.transcribe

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
                    "initial_classification": "L1",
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
            assert job["input_ref"]["model_id"] == runtime.config.stt_model
            assert job["input_ref"]["model_revision"] == (
                runtime.config.stt_model_revision
            )
            legacy_input_ref = {
                key: value
                for key, value in job["input_ref"].items()
                if key != "model_revision"
            }
            u.change("jobs", {"id": job_id}, input_ref=legacy_input_ref)

        assert execute(runtime, job_id) is False

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            failed_job = u.get("jobs", job_id)
            visible_job = job_dto(failed_job)
            assert failed_job["input_ref"]["model_revision"] == (
                runtime.config.stt_model_revision
            )
            assert failed_job["status"] == "retry_wait"
            assert failed_job["error_code"] == "INTEGRATION_UNAVAILABLE"
            assert failed_job["error_info"]["retryable"] is True
            assert failed_job["error_info"]["external_result"] == "not_started"
            assert failed_job["attempt_count"] == 1
            input_item = u.one("input_items", recording_id=failed_job["target_id"])
            assert input_item["status"] == "acquiring"
            assert input_item["error_code"] is None
            assert visible_job["status"] == "retry_wait"
            assert visible_job["error_code"] == "INTEGRATION_UNAVAILABLE"
            assert visible_job["error"]["retryable"] is True
            assert visible_job["error"]["external_result"] == "not_started"
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def test_기존_long_전사_job은_모델없는_worker에서_외부효과_시작전_실패한다(
    database, postgres_database_url, tmp_path, monkeypatch
):
    regular, bold = pdf_font_paths()
    runtime = Runtime(
        Config(
            _env_file=None,
            app_env="development",
            use_test_adapters=False,
            cookie_secure=True,
            database_url=postgres_database_url,
            local_integration_key="local-stt-test-key-0123456789abcdef",
            document_index_backend="auto",
            storage_dir=tmp_path / "storage",
            session_secret="test-session-secret-that-is-long-enough",
            pdf_font_regular=regular,
            pdf_font_bold=bold,
        )
    )
    original_import = builtins.__import__

    def import_without_models(name, *args, **kwargs):
        if name == "faster_whisper":
            raise ModuleNotFoundError("faster_whisper unavailable in legacy worker")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_models)

    try:
        metadata.create_all(runtime.engine)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            org = u.add("organizations", name="구형 long 큐 전사 복구 검증")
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

        # 배포 전 long 큐에 남아 있던 메시지를 새 모델 없는 worker가 받는 상황이다.
        assert execute(runtime, job_id, worker="legacy-long@host") is False

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            failed_job = u.get("jobs", job_id)
            attempt = u.one("job_attempts", job_id=job_id)
            assert failed_job["status"] == "retry_wait"
            assert failed_job["error_code"] == "INTEGRATION_UNAVAILABLE"
            assert failed_job["error_info"]["external_result"] == "not_started"
            assert failed_job["error_info"]["retryable"] is True
            assert failed_job["attempt_count"] == 1
            assert attempt["effect_started_at"] is None
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def test_제외한_녹음의_실패한_전사_job은_재시도하지_않는다(
    database, postgres_database_url, tmp_path, monkeypatch
):
    from app.modules.transcription import audio

    regular, bold = pdf_font_paths()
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
        monkeypatch.setattr(
            audio,
            "prepare_audio",
            lambda data, codec, container: (data, container, None, {}),
        )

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
            from app.use_cases.workflow_flow import retry_job

            retry_job(u, author["id"], {}, {"job_id": job_id}, {}, runtime)
            retried_job = u.get("jobs", job_id)
            retried_input = u.get("input_items", input_item["id"])
            assert retried_job["status"] == "pending"
            assert retried_input["status"] == "acquiring"
            active_transcriptions = [
                candidate
                for candidate in u.rows(
                    "jobs", target_id=recording["id"], kind="transcribe"
                )
                if candidate["status"] in {"pending", "retry_wait", "running"}
            ]
            assert [candidate["id"] for candidate in active_transcriptions] == [job_id]

        assert execute(runtime, job_id) is False

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", job_id)
            recording = u.get("recordings", job["target_id"])
            input_item = u.one("input_items", recording_id=recording["id"])
            assert job["status"] == "failed"
            assert input_item["status"] == "failed"

            from app.use_cases.input_flow import resolve_input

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


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("missing", "RESOURCE_NOT_FOUND"),
        ("revoked", "RESOURCE_NOT_FOUND"),
        ("ended", "INVALID_STATE"),
        ("duplicate", "JOB_NOT_RETRYABLE"),
        ("unknown_started", "JOB_NOT_RETRYABLE"),
        ("unknown_duplicate_jobs", "JOB_NOT_RETRYABLE"),
    ],
)
def test_실패_녹음_재확보는_현재_권한과_실행_상태를_검사한다(
    database, postgres_database_url, tmp_path, monkeypatch, case, expected_code
):
    from app.modules.transcription import audio
    from app.use_cases.input_flow import resolve_input

    regular, bold = pdf_font_paths()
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
            org = u.add("organizations", name=f"녹음 재확보 {case}")
            author = add_user(u, org["id"], is_admin=True)
            other = add_user(u, org["id"], is_admin=False)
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
        monkeypatch.setattr(
            audio,
            "prepare_audio",
            lambda data, codec, container: (data, container, None, {}),
        )
        runtime.adapters.transcribe = lambda *args: (_ for _ in ()).throw(
            AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                retryable=True,
                auto_retry=False,
                external_result="not_started",
            )
        )
        assert execute(runtime, job_id) is False
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", job_id)
            item = u.one("input_items", recording_id=job["target_id"])
            if case == "missing":
                import app.modules.transcription as transcription_module

                monkeypatch.setattr(
                    transcription_module,
                    "recording_by_id",
                    lambda *args, **kwargs: None,
                )
                monkeypatch.setattr(
                    transcription_module,
                    "recording_access",
                    lambda *args, **kwargs: (_ for _ in ()).throw(
                        AppError("RESOURCE_NOT_FOUND", 404)
                    ),
                )
            elif case == "ended":
                u.change("workflow_runs", {"id": run["id"]}, status="ended")
            elif case == "duplicate":
                u.change("jobs", {"id": job_id}, status="pending")
            elif case == "unknown_started":
                unknown_error = AppError(
                    "RESULT_UNKNOWN", 409, external_result="unknown"
                ).info
                u.change(
                    "jobs",
                    {"id": job_id},
                    status="unknown",
                    error_code="RESULT_UNKNOWN",
                    error_info=unknown_error,
                )
                attempt = u.one(
                    "job_attempts", job_id=job_id, lease_epoch=job["lease_epoch"]
                )
                u.change(
                    "job_attempts",
                    {"id": attempt["id"]},
                    outcome="unknown",
                    effect_started_at=u.timestamp,
                    error_code="RESULT_UNKNOWN",
                    error_info=unknown_error,
                )
            elif case == "unknown_duplicate_jobs":
                from app.modules.workflow.service import register_job

                unknown_error = AppError(
                    "RESULT_UNKNOWN", 409, external_result="unknown"
                ).info
                u.change(
                    "jobs",
                    {"id": job_id},
                    status="unknown",
                    error_code="RESULT_UNKNOWN",
                    error_info=unknown_error,
                )
                attempt = u.one(
                    "job_attempts", job_id=job_id, lease_epoch=job["lease_epoch"]
                )
                u.change(
                    "job_attempts",
                    {"id": attempt["id"]},
                    outcome="unknown",
                    effect_started_at=u.timestamp,
                    error_code="RESULT_UNKNOWN",
                    error_info=unknown_error,
                )
                duplicate = register_job(
                    u,
                    "transcribe",
                    job["target_id"],
                    author["id"],
                    workflow_id=run["workflow_id"],
                    run_id=run["id"],
                    input_ref={},
                    effect_key="duplicate-transcription:" + job["id"],
                )
                u.change(
                    "jobs",
                    {"id": duplicate["id"]},
                    status="unknown",
                    error_code="RESULT_UNKNOWN",
                    error_info=unknown_error,
                )
            elif case == "revoked":
                u.change("users", {"id": author["id"]}, status="disabled")
            actor = other["id"] if case == "revoked" else author["id"]
            with pytest.raises(AppError) as error:
                resolve_input(
                    u,
                    actor,
                    {"action": "reacquire"},
                    {"input_id": item["id"]},
                    {},
                    runtime,
                )
            assert error.value.info["code"] == expected_code
            if case == "unknown_duplicate_jobs":
                transcription_jobs = u.rows(
                    "jobs", target_id=job["target_id"], kind="transcribe"
                )
                assert len(transcription_jobs) == 2
                assert all(
                    candidate["status"] == "unknown" for candidate in transcription_jobs
                )
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


@pytest.mark.parametrize(
    ("recovery_state", "damage"),
    [
        ("failed", None),
        ("unknown_safe", None),
        ("unknown_with_transcript", "missing_chunk"),
        *(
            (state, damage)
            for state in ("failed", "unknown_safe", "no_job")
            for damage in (
                "missing_chunk",
                "expired_ref",
                "missing_object",
                "unreadable_object",
                "corrupt_object",
            )
        ),
    ],
)
def test_녹음_재확보는_재전사할_원본이_유효할_때만_작업을_접수한다(
    database, postgres_database_url, tmp_path, monkeypatch, recovery_state, damage
):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.modules.auth.service import csrf, issue_session
    from app.modules.transcription import audio
    from app.modules.workflow.service import job_dto

    regular, bold = pdf_font_paths()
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
            org = u.add("organizations", name="녹음 재확보 성공 경로")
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
        monkeypatch.setattr(
            audio,
            "prepare_audio",
            lambda data, codec, container: (data, container, None, {}),
        )

        def fail_before_provider(*args):
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                retryable=True,
                auto_retry=False,
                external_result="not_started",
            )

        runtime.adapters.transcribe = fail_before_provider
        assert execute(runtime, job_id) is False
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            failed = u.get("jobs", job_id)
            item = u.one("input_items", recording_id=failed["target_id"])
            assert failed["status"] == "failed"
            assert item["status"] == "failed"
            if recovery_state in {"unknown_safe", "unknown_with_transcript"}:
                attempt = u.one(
                    "job_attempts", job_id=job_id, lease_epoch=failed["lease_epoch"]
                )
                unknown_error = AppError(
                    "RESULT_UNKNOWN", 409, external_result="unknown"
                ).info
                u.change(
                    "jobs",
                    {"id": job_id},
                    status="unknown",
                    error_code="RESULT_UNKNOWN",
                    error_info=unknown_error,
                )
                attempt_error_info = (
                    {
                        **unknown_error,
                        "cause_code": "INVALID_STATE",
                        "failure_stage": "transcription_persistence",
                        "cause_retryable": False,
                    }
                    if recovery_state == "unknown_with_transcript"
                    else unknown_error
                )
                u.change(
                    "job_attempts",
                    {"id": attempt["id"]},
                    outcome="unknown",
                    effect_started_at=(
                        u.timestamp
                        if recovery_state == "unknown_with_transcript"
                        else None
                    ),
                    error_code="RESULT_UNKNOWN",
                    error_info=attempt_error_info,
                    finished_at=u.timestamp,
                )
                if recovery_state == "unknown_with_transcript":
                    u.add(
                        "transcripts",
                        recording_id=failed["target_id"],
                        status="ready",
                        model_id="test-adapter",
                        raw_text="가상 저장 전사",
                        corrected_text="가상 저장 전사",
                        segments=[],
                        codec_info={},
                        ownership_kind="user",
                        ownership_user_id=author["id"],
                        ownership_company_id=None,
                    )
            recording_id = failed["target_id"]
            if recovery_state == "no_job":
                u.remove("job_attempts", job_id=job_id)
                u.remove("jobs", id=job_id)
            if damage:
                _damage_recording(u, runtime.storage, recording_id, damage, monkeypatch)
            previous = _retry_state(u, item["id"], recording_id, job_id)
            session = issue_session(u, author["id"])
        app = create_app(runtime.config)
        app.state.runtime = runtime
        client = TestClient(app)
        client.cookies.set("haejwo_session", session)
        response = client.post(
            f"/api/v1/inputs/{item['id']}/actions",
            json={"action": "retry"},
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, session),
                "Idempotency-Key": str(uuid4()),
                "X-Haejwo-User": author["id"],
            },
        )
        if damage and recovery_state != "unknown_with_transcript":
            assert response.status_code in {403, 404, 409, 422, 503}
            with runtime.engine.begin() as connection:
                assert (
                    _retry_state(
                        UnitOfWork(connection), item["id"], recording_id, job_id
                    )
                    == previous
                )
            return
        assert response.status_code == 200, response.text
        assert "cause_code" not in response.text
        expected_input_status = (
            "valid" if recovery_state == "unknown_with_transcript" else "acquiring"
        )
        assert response.json()["data"]["status"] == expected_input_status
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            retried = u.get("jobs", job_id)
            expected_job_status = (
                "succeeded"
                if recovery_state == "unknown_with_transcript"
                else "pending"
            )
            assert retried["status"] == expected_job_status
            assert u.get("input_items", item["id"])["status"] == expected_input_status
            assert len(
                u.rows(
                    "jobs",
                    target_id=failed["target_id"],
                    kind="transcribe",
                    status="pending",
                )
            ) == (0 if recovery_state == "unknown_with_transcript" else 1)

        if recovery_state != "unknown_with_transcript":
            runtime.adapters.transcribe = lambda *args: [
                {
                    "start_ms": 0,
                    "end_ms": 5_000,
                    "raw_text": "가상 재확보 전사",
                    "corrected_text": "가상 재확보 전사",
                    "no_speech_prob": 0.1,
                }
            ]
            assert execute(runtime, job_id) is True
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", job_id)
            item = u.one("input_items", recording_id=job["target_id"])
            assert job["status"] == "succeeded"
            assert item["status"] == "valid"
            assert u.one("transcripts", recording_id=job["target_id"]) is not None
            attempt = u.one("job_attempts", job_id=job_id)
            if recovery_state == "unknown_with_transcript":
                assert attempt["error_info"]["cause_code"] == "INVALID_STATE"
                assert (
                    attempt["error_info"]["recovery_outcome"]
                    == "existing_transcript_reconciled"
                )
                assert "cause_code" not in repr(job_dto(job).get("error"))
            assert (
                len(u.rows("jobs", target_id=job["target_id"], kind="transcribe")) == 1
            )
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def test_정상_발화는_전사와_보고서_생성까지_완료된다(
    database, postgres_database_url, tmp_path, monkeypatch
):
    from app.modules.transcription import audio
    from app.modules.workflow.service import close_input_selection
    from app.use_cases.default_catalog import ensure_default_catalog

    regular, bold = pdf_font_paths()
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
        runtime.config = runtime.config.model_copy(
            update={"install_default_catalog_in_test": True}
        )
        ensure_default_catalog(runtime)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            org = u.add("organizations", name="정상 전사 보고서 생성")
            author = add_user(u, org["id"], is_admin=True)
            template = u.one(
                "report_templates", template_key="weekly_report", version=3
            )
            run = add_run(u, author["id"], template["id"])
            device = u.add("devices", user_id=author["id"], last_seen_at=u.timestamp)
        job_id = upload_recording(runtime, author["id"], run["id"], device["id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            close_input_selection(
                u,
                u.get("workflow_runs", run["id"]),
                ["recording"],
                pending=False,
            )
        monkeypatch.setattr(
            audio,
            "prepare_audio",
            lambda data, codec, container: (data, container, None, {}),
        )
        runtime.adapters.transcribe = lambda *args: [
            {
                "start_ms": 0,
                "end_ms": 5_000,
                "raw_text": "가상 정상 발화",
                "corrected_text": "가상 정상 발화",
                "no_speech_prob": 0.1,
            }
        ]

        assert execute(runtime, job_id) is True
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            transcribe_job = u.get("jobs", job_id)
            item = u.one("input_items", recording_id=transcribe_job["target_id"])
            transcript = u.one("transcripts", recording_id=transcribe_job["target_id"])
            generation = u.one("jobs", run_id=run["id"], kind="generate_report")
            assert transcribe_job["status"] == "succeeded"
            assert item["status"] == "valid"
            assert transcript["status"] == "ready"
            assert transcript["corrected_text"] == "가상 정상 발화"
            assert generation is not None
        generation_succeeded = execute(runtime, generation["id"])
        if not generation_succeeded:
            with runtime.engine.begin() as connection:
                failure_info = UnitOfWork(connection).get("jobs", generation["id"])[
                    "error_info"
                ]
        else:
            failure_info = None
        assert generation_succeeded, failure_info
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.one("report_revisions", run_id=run["id"]) is not None
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def test_무음_녹음의_가상_문장은_전사_요청과_저장에서_차단된다(
    database, postgres_database_url, tmp_path
):
    regular, bold = pdf_font_paths()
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
    provider_calls = []
    try:
        metadata.create_all(runtime.engine)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            org = u.add("organizations", name="무음 전사 차단")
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
        job_id = upload_recording(
            runtime, author["id"], run["id"], device["id"], silent=True
        )

        def invent_speech(*args):
            provider_calls.append(True)
            return [
                {
                    "start_ms": 100,
                    "end_ms": 2_000,
                    "raw_text": "무음에서 만들어진 가상 문장",
                    "corrected_text": "무음에서 만들어진 가상 문장",
                    "no_speech_prob": 0.1,
                }
            ]

        runtime.adapters.transcribe = invent_speech
        assert execute(runtime, job_id) is False
        assert provider_calls == []
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", job_id)
            item = u.one("input_items", recording_id=job["target_id"])
            attempt = u.one("job_attempts", job_id=job_id)
            assert job["status"] == "failed"
            assert job["error_code"] == "EXTRACTION_FAILED"
            assert item["status"] == "failed"
            assert attempt["effect_started_at"] is None
            assert u.one("transcripts", recording_id=job["target_id"]) is None
            assert not u.rows("jobs", run_id=run["id"], kind="generate_report")
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def _retry_state(u, input_id, recording_id, job_id):
    return (
        u.get("input_items", input_id),
        u.rows("jobs", target_id=recording_id, kind="transcribe", live=False),
        u.rows("job_attempts", job_id=job_id, live=False),
    )


def _damage_recording(u, storage, recording_id, damage, monkeypatch):
    from datetime import timedelta

    chunk = u.one("audio_chunks", recording_id=recording_id, seq=1)
    ref = u.get("file_refs", chunk["file_ref_id"])
    key = u.get("file_blobs", ref["blob_id"])["object_key"]
    if damage == "missing_chunk":
        u.remove("audio_chunks", recording_id=recording_id, seq=1)
    elif damage == "expired_ref":
        u.change(
            "file_refs",
            {"id": ref["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )
    elif damage == "missing_object":
        storage.delete(key)
    elif damage == "unreadable_object":
        read = storage.read

        def deny(target):
            if target == key:
                raise PermissionError
            return read(target)

        monkeypatch.setattr(storage, "read", deny)
    elif damage == "corrupt_object":
        storage._path(key).write_bytes(b"corrupt")
    else:
        raise AssertionError(damage)
