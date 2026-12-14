"""Record the same synthetic audio under distinct owners and withdraw its author."""

import json
from pathlib import Path
from uuid import uuid4

from app.modules.settings.service import initialize
from app.modules.settings.templates import register_template
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import sha
from app.workers.engine import execute, recover
from tests.test_company_workflows import company_case

__all__ = ["company_case"]

AUDIO = Path(__file__).parent / "fixtures" / "synthetic_korean_meeting.webm"
NATIVE = Path(__file__).parents[1] / "docs" / "approved_report_templates"
DURATION_MS = 3813


def _ok(response, status):
    assert response.status_code == status, response.text
    return response.json()["data"]


def _record(request, runtime, template, device, audio, *, context=None):
    started = _ok(
        request(
            "bob",
            "POST",
            "/workflows",
            json={
                "template_id": template,
                "input_modes": ["recording"],
                "source_ids": [],
                **({"work_context": context} if context else {}),
            },
        ),
        201,
    )
    run = started["run"]["id"]
    recording = _ok(
        request(
            "bob",
            "POST",
            f"/runs/{run}/recordings",
            json={
                "device_id": device,
                "mode": "meeting",
                "codec": "opus",
                "container": "webm",
            },
        ),
        201,
    )["id"]
    chunk_body = {
        "chunk_key": str(uuid4()),
        "seq": "0",
        "offset_ms": "0",
        "duration_ms": str(DURATION_MS),
        "sha256": sha(audio),
    }
    chunk_path = f"/recordings/{recording}/chunks/0"
    uploaded = request(
        "bob",
        "PUT",
        chunk_path,
        data=chunk_body,
        files={"file": ("meeting.webm", audio, "audio/webm")},
    )
    _ok(uploaded, 200)
    _ok(
        request(
            "bob",
            "POST",
            f"/recordings/{recording}/finish",
            json={
                "expected_chunk_count": 1,
                "duration_ms": DURATION_MS,
            },
        ),
        202,
    )
    with runtime.engine.begin() as connection:
        job = UnitOfWork(connection).one("jobs", target_id=recording, kind="transcribe")
    assert execute(runtime, job["id"])
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        transcript = store.one("transcripts", recording_id=recording)
        assert transcript and store.get("jobs", job["id"])["status"] == "succeeded"
        chunk = store.one("audio_chunks", recording_id=recording)
    return run, recording, transcript["id"], chunk["file_ref_id"]


def test_회사_녹음과_전사는_개인_자료와_같은_바이트라도_작성자_계정과_독립이다(
    company_case, monkeypatch
):
    request, users, runtime = company_case
    audio = AUDIO.read_bytes()
    company = _ok(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "name": "회사 녹음",
                "initial_admin_id": users["alice"],
                "quota_bytes": len(audio) * 2,
            },
        ),
        201,
    )["id"]
    _ok(
        request(
            "alice",
            "PUT",
            f"/admin/companies/{company}/members/{users['bob']}",
            json={
                "active": True,
                "is_admin": False,
                "expected_company_revision": 1,
                "expected_member_revision": None,
            },
        ),
        200,
    )
    definition = json.loads(
        (NATIVE / "definitions" / "weekly_report.json").read_bytes()
    )
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        initialize(store, users["bob"])
        device = store.add(
            "devices", user_id=users["bob"], last_seen_at=store.timestamp
        )["id"]
        template = register_template(
            store,
            definition["template_key"],
            definition["version"],
            definition["schema"],
            markdown_data=(NATIVE / "01_weekly_report.md").read_bytes(),
            docx_data=(NATIVE / "01_weekly_report.docx").read_bytes(),
            storage=runtime.storage,
        )["id"]

    def recognize(_adapter, received, container, _terms):
        assert received == audio and container == "webm"
        return [
            {
                "start_ms": 100,
                "end_ms": 3000,
                "raw_text": "시험 회의",
                "corrected_text": "시험 회의",
            }
        ]

    monkeypatch.setattr(type(runtime.adapters), "transcribe", recognize)
    context = {"kind": "company", "company_id": company, "org_id": None}
    run, recording, transcript, file_ref = _record(
        request, runtime, template, device, audio, context=context
    )
    assert request("bob", "GET", f"/files/{file_ref}").content == audio
    assert request("alice", "GET", f"/files/{file_ref}").content == audio
    assert request("charlie", "GET", f"/transcripts/{transcript}").status_code == 404
    assert request("charlie", "GET", f"/files/{file_ref}").status_code == 404
    _ok(
        request(
            "bob",
            "POST",
            f"/runs/{run}/input-selection/complete",
            json={"input_modes": ["recording"]},
        ),
        200,
    )
    for kind in ("generate_report", "check_report"):
        with runtime.engine.begin() as connection:
            job = UnitOfWork(connection).one("jobs", run_id=run, kind=kind)
        assert job and execute(runtime, job["id"]), kind
        with runtime.engine.begin() as connection:
            assert (
                UnitOfWork(connection).get("jobs", job["id"])["status"] == "succeeded"
            ), kind
    _ok(request("bob", "POST", f"/runs/{run}/end", json={}), 200)
    _, personal_recording, personal_transcript, personal_ref = _record(
        request, runtime, template, device, audio
    )
    assert (
        request("alice", "GET", f"/transcripts/{personal_transcript}").status_code
        == 404
    )
    assert request("alice", "GET", f"/files/{personal_ref}").status_code == 404
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        row = store.get("recordings", recording)
        chunk = store.one("audio_chunks", recording_id=recording)
        transcribed = store.get("transcripts", transcript)
        assert row["owner_company_id"] == company and row["owner_id"] is None
        revision = store.one("report_revisions", run_id=run)
        assert revision["owner_company_id"] == company
        report_path = f"/reports/{revision['report_id']}"
        assert any(ref["version_id"] == transcript for ref in revision["source_refs"])
        assert (
            chunk["ownership_company_id"]
            == transcribed["ownership_company_id"]
            == company
        )
        expected_expiry = row["expires_at"]
        assert (
            store.get("file_refs", file_ref)["blob_id"]
            == store.get("file_refs", personal_ref)["blob_id"]
        )
        assert store.one("company_storage_usage", company_id=company)[
            "used_bytes"
        ] == len(audio)

    impact = _ok(
        request(
            "bob",
            "POST",
            "/deletions/preview",
            json={
                "target_kind": "account",
                "target_id": users["bob"],
                "scope": "account",
            },
        ),
        200,
    )
    _ok(
        request(
            "bob",
            "POST",
            f"/deletions/{impact['id']}/confirm",
            json={
                "impact_digest": impact["impact_digest"],
                "team_dispositions": [],
                "confirmed": True,
                "remember_scope": False,
            },
        ),
        202,
    )
    for _ in range(3):
        recover(runtime)
    assert request("bob", "GET", f"/transcripts/{transcript}").status_code in {
        401,
        403,
        404,
    }
    assert (
        _ok(request("alice", "GET", f"/transcripts/{transcript}"), 200)["raw_text"]
        == "시험 회의"
    )
    assert request("alice", "GET", f"/files/{file_ref}").content == audio
    assert request("alice", "GET", report_path).status_code == 200
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        assert store.get("recordings", recording)["expires_at"] == expected_expiry
        assert not store.one("recordings", id=personal_recording)
        assert not store.one("transcripts", id=personal_transcript)
        assert not store.one("file_refs", id=personal_ref)
        assert store.one("company_storage_usage", company_id=company)[
            "used_bytes"
        ] == len(audio)
