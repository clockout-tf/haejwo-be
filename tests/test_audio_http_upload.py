"""실제 음성 업로드 HTTP 경로와 임시 파일 정리를 검증한다."""

from uuid import uuid4

from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile

from app.modules.auth.service import csrf, issue_session
from app.modules.transcription import service as transcription
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import sha
from tests.test_transcription import add_run, make_wav

pytest_plugins = ("tests.test_security_boundaries",)


def test_음성조각을_HTTP로_전송하면_저장하고_임시파일을닫는다(clients, monkeypatch):
    app, runtime, ids = clients
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = u.add(
            "report_templates",
            template_key="audio-http",
            version=1,
            schema={"title": "음성"},
            enabled=True,
        )
        run = add_run(u, ids["author"], template["id"])
        device = u.add("devices", user_id=ids["author"], last_seen_at=u.timestamp)
        recording = transcription.start(
            u,
            ids["author"],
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
        token = issue_session(u, ids["author"])

    closed = []
    close = UploadFile.close

    async def record_close(upload):
        closed.append(upload.filename)
        await close(upload)

    monkeypatch.setattr(UploadFile, "close", record_close)
    wav = make_wav()
    client = TestClient(app)
    client.cookies.set("haejwo_session", token)
    headers = {
        "Origin": "http://testserver",
        "X-CSRF-Token": csrf(runtime.config.session_secret, token),
        "Idempotency-Key": str(uuid4()),
    }
    path = f"/api/v1/recordings/{recording['id']}/chunks/0"
    fields = {
        "chunk_key": "first",
        "seq": "0",
        "offset_ms": "0",
        "duration_ms": "10000",
        "sha256": sha(wav),
    }
    response = client.put(
        path,
        data=fields,
        files={"file": ("chunk.wav", wav, "audio/wav")},
        headers=headers,
    )
    assert response.status_code == 200, response.json()
    assert response.json()["data"]["received_sequences"] == [0]
    assert closed == ["chunk.wav"]
    with runtime.engine.begin() as connection:
        assert (
            len(
                UnitOfWork(connection).rows(
                    "audio_chunks", recording_id=recording["id"]
                )
            )
            == 1
        )

    invalid = client.put(
        path,
        data={**fields, "duration_ms": "invalid"},
        files={"file": ("bad.wav", wav, "audio/wav")},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert invalid.status_code == 422
    assert closed == ["chunk.wav", "bad.wav"]

    wrong_hash = client.put(
        path,
        data={**fields, "sha256": "0" * 64},
        files={"file": ("wrong-hash.wav", wav, "audio/wav")},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert wrong_hash.status_code == 422
    assert wrong_hash.json()["error"]["code"] == "INVALID_CONTENT"
    too_long = client.put(
        path,
        data={**fields, "offset_ms": "7200000"},
        files={"file": ("too-long.wav", wav, "audio/wav")},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert too_long.status_code == 413
    assert too_long.json()["error"]["code"] == "RECORDING_LIMIT"
    assert closed == ["chunk.wav", "bad.wav", "wrong-hash.wav", "too-long.wav"]
    with runtime.engine.begin() as connection:
        chunks = UnitOfWork(connection).rows(
            "audio_chunks", recording_id=recording["id"]
        )
        assert len(chunks) == 1
