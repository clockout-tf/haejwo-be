"""녹음부터 전사 작업 등록까지 HTTP 계약을 검증한다."""

from hashlib import sha256
from uuid import uuid4

from fastapi.testclient import TestClient

from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success
from tests.test_transcription import add_run, make_wav

pytest_plugins = ("tests.test_security_boundaries",)


def test_녹음_중단_복구와_전사_작업_등록_및_타인_접근을_검증한다(clients):
    app, runtime, ids = clients
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        run = add_run(unit_of_work, ids["author"], ids["template"])
        device = unit_of_work.add(
            "devices", user_id=ids["author"], last_seen_at=unit_of_work.timestamp
        )
        sessions = {
            role: issue_session(unit_of_work, ids[role])
            for role in ("author", "outsider")
        }

    def headers(session):
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, session),
            "Idempotency-Key": str(uuid4()),
        }

    with TestClient(app) as client:
        recording_body = {
            "device_id": device["id"],
            "mode": "meeting",
            "codec": "pcm_s16le",
            "container": "wav",
        }
        client.cookies.set("haejwo_session", sessions["outsider"])
        assert_error(
            client.post(
                f"/api/v1/runs/{run['id']}/recordings",
                json=recording_body,
                headers=headers(sessions["outsider"]),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", sessions["author"])
        response = client.post(
            f"/api/v1/runs/{run['id']}/recordings",
            json=recording_body,
            headers=headers(sessions["author"]),
        )
        recording = assert_success("/runs/{run_id}/recordings", "post", response, 201)
        path = f"/api/v1/recordings/{recording['id']}"
        assert recording["status"] == "recording"
        viewed = assert_success(
            "/recordings/{recording_id}", "get", client.get(path), 200
        )
        assert viewed["id"] == recording["id"]

        client.cookies.set("haejwo_session", sessions["outsider"])
        denied = client.get(path)
        assert_error(denied, 404, "RESOURCE_NOT_FOUND")
        assert_error(
            client.post(
                path + "/interrupt", json={}, headers=headers(sessions["outsider"])
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        assert_error(
            client.post(
                path + "/finish",
                json={"expected_chunk_count": 1, "duration_ms": 10000},
                headers=headers(sessions["outsider"]),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )

        client.cookies.set("haejwo_session", sessions["author"])
        interrupted = client.post(
            path + "/interrupt", json={}, headers=headers(sessions["author"])
        )
        assert (
            assert_success(
                "/recordings/{recording_id}/interrupt", "post", interrupted, 200
            )["status"]
            == "interrupted"
        )

        audio = make_wav()
        uploaded = client.put(
            path + "/chunks/0",
            data={
                "chunk_key": "first",
                "seq": "0",
                "offset_ms": "0",
                "duration_ms": "10000",
                "sha256": sha256(audio).hexdigest(),
            },
            files={"file": ("chunk.wav", audio, "audio/wav")},
            headers=headers(sessions["author"]),
        )
        assert_success("/recordings/{recording_id}/chunks/{seq}", "put", uploaded, 200)
        finished = client.post(
            path + "/finish",
            json={"expected_chunk_count": 1, "duration_ms": 10000},
            headers=headers(sessions["author"]),
        )
        assert (
            assert_success("/recordings/{recording_id}/finish", "post", finished, 202)[
                "status"
            ]
            == "ready"
        )
        for action, body in (
            ("interrupt", {}),
            ("finish", {"expected_chunk_count": 1, "duration_ms": 10000}),
        ):
            assert_error(
                client.post(
                    path + "/" + action, json=body, headers=headers(sessions["author"])
                ),
                409,
                "INVALID_STATE",
            )
        with runtime.engine.begin() as connection:
            job = UnitOfWork(connection).one(
                "jobs", kind="transcribe", target_id=recording["id"]
            )
            assert job["status"] == "pending"
        result = assert_success(
            "/jobs/{job_id}", "get", client.get(f"/api/v1/jobs/{job['id']}"), 200
        )
        assert result["id"] == job["id"]

        client.cookies.set("haejwo_session", sessions["outsider"])
        assert_error(client.get(f"/api/v1/jobs/{job['id']}"), 404, "RESOURCE_NOT_FOUND")
        assert_error(
            client.post(
                f"/api/v1/runs/{run['id']}/end",
                json={},
                headers=headers(sessions["outsider"]),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", sessions["author"])

        ended = client.post(
            f"/api/v1/runs/{run['id']}/end",
            json={},
            headers=headers(sessions["author"]),
        )
        assert assert_success("/runs/{run_id}/end", "post", ended)["status"] == "ended"
        assert_error(
            client.post(
                f"/api/v1/runs/{run['id']}/end",
                json={},
                headers=headers(sessions["author"]),
            ),
            409,
            "INVALID_STATE",
        )
        assert_error(
            client.post(
                f"/api/v1/runs/{run['id']}/recordings",
                json=recording_body,
                headers=headers(sessions["author"]),
            ),
            409,
            "INVALID_STATE",
        )
        with runtime.engine.begin() as connection:
            assert (
                UnitOfWork(connection).get("jobs", job["id"])["status"] == "cancelled"
            )

        logout = client.post(
            "/api/v1/auth/logout", json={}, headers=headers(sessions["author"])
        )
        assert_success("/auth/logout", "post", logout)
        assert_error(client.get(path), 401, "SESSION_EXPIRED")
