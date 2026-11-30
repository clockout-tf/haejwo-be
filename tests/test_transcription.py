"""실제 PostgreSQL을 사용해 단어집과 녹음 조각 경계를 검증한다."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.exceptions import AppError
from app.modules.transcription import service as transcription
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import LocalStorage, prepare_object, sha
from tests.fixtures.adapters import TestAdapters as FixtureAdapters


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
