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
                "initial_classification": "L1",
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


def test_stt_models_extra가_없으면_worker가_재시도없이_실패를_노출한다(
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
            assert failed_job["status"] == "failed"
            assert failed_job["error_code"] == "INTEGRATION_UNAVAILABLE"
            assert failed_job["error_info"]["external_result"] == "not_started"
            assert failed_job["error_info"]["retryable"] is False
            assert failed_job["attempt_count"] == 1
            assert attempt["effect_started_at"] is None
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def test_제외한_녹음의_실패한_전사_job은_재시도하지_않는다(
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
