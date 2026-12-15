"""Record the same synthetic audio under distinct owners and withdraw its author."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

from app.modules.settings.service import initialize
from app.modules.settings.templates import register_template
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import sha
from app.workers.engine import execute, recover
from tests.test_company_workflows import (
    _reassign_company_run,
    _set_company_member,
    _start_company_run,
    company_case,
)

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


def _queue_company_recording_job(request, runtime, users):
    company, template, work = _start_company_run(request, users, runtime)
    run_id = work["run"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("companies", {"id": company["id"]}, quota_bytes=50_000_000)
        run = u.get("workflow_runs", run_id)
        u.change(
            "workflow_runs",
            {"id": run_id},
            settings_snapshot={
                **run["settings_snapshot"],
                "input_modes": ["direct", "recording"],
            },
        )
        device = u.add("devices", user_id=users["bob"], last_seen_at=u.timestamp)["id"]

    recording = _ok(
        request(
            "bob",
            "POST",
            f"/runs/{run_id}/recordings",
            json={
                "device_id": device,
                "mode": "meeting",
                "codec": "opus",
                "container": "webm",
            },
        ),
        201,
    )
    audio = AUDIO.read_bytes()
    uploaded = request(
        "bob",
        "PUT",
        f"/recordings/{recording['id']}/chunks/0",
        data={
            "chunk_key": str(uuid4()),
            "seq": "0",
            "offset_ms": "0",
            "duration_ms": str(DURATION_MS),
            "sha256": sha(audio),
        },
        files={"file": ("meeting.webm", audio, "audio/webm")},
    )
    _ok(uploaded, 200)
    _ok(
        request(
            "bob",
            "POST",
            f"/recordings/{recording['id']}/finish",
            json={"expected_chunk_count": 1, "duration_ms": DURATION_MS},
        ),
        202,
    )
    item = _ok(
        request(
            "bob",
            "POST",
            f"/runs/{run_id}/inputs",
            json={"source_kind": "direct", "client_filename": "회사자료.txt"},
        ),
        201,
    )
    document_bytes = "회사 자료".encode()
    upload = _ok(
        request(
            "bob",
            "POST",
            "/uploads",
            json={
                "purpose": "input",
                "run_id": run_id,
                "input_id": item["id"],
                "filename": "회사자료.txt",
                "size_bytes": len(document_bytes),
                "media_type": "text/plain",
                "owner": {"kind": "company", "company_id": company["id"]},
            },
        ),
        201,
    )
    _ok(
        request(
            "bob",
            "PUT",
            f"/uploads/{upload['id']}/content",
            content=document_bytes,
        ),
        200,
    )
    _ok(
        request(
            "bob",
            "POST",
            f"/inputs/{item['id']}/upload",
            json={"upload_id": upload["id"]},
        ),
        202,
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        transcription_job = u.one("jobs", kind="transcribe", target_id=recording["id"])
        extraction_job = u.one("jobs", kind="extract_document", target_id=item["id"])
        recording_item = u.one(
            "input_items", run_id=run_id, recording_id=recording["id"]
        )
    return (
        company,
        work,
        recording["id"],
        recording_item,
        item,
        transcription_job,
        extraction_job,
    )


def test_담당자_이탈후_재개시_취소된_입력_Job과_항목을_복구한다(company_case):
    request, users, runtime = company_case
    (
        company,
        work,
        recording_id,
        recording_item,
        document_item,
        transcribe_job,
        extract_job,
    ) = _queue_company_recording_job(request, runtime, users)

    _set_company_member(request, runtime, company["id"], users["bob"], False)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", transcribe_job["id"])["status"] == "cancelled"
        assert u.get("jobs", extract_job["id"])["status"] == "cancelled"

    _reassign_company_run(request, runtime, company, work, users["charlie"])
    blocked = request("charlie", "GET", f"/runs/{work['run']['id']}").json()["data"]
    resumed = request(
        "charlie",
        "POST",
        f"/runs/{work['run']['id']}/resume",
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert resumed.status_code == 200, resumed.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("input_items", recording_item["id"])["status"] == "acquiring"
        failed_document = u.get("input_items", document_item["id"])
        assert failed_document["status"] == "failed"
        assert failed_document["error_code"] == "UPLOAD_FAILED"
        assert (
            u.get("upload_reservations", failed_document["upload_id"])["status"]
            == "released"
        )
        assert u.get("jobs", transcribe_job["id"])["status"] == "cancelled"
        assert u.get("jobs", extract_job["id"])["status"] == "cancelled"
        retried_transcription = u.one(
            "jobs",
            kind="transcribe",
            target_id=recording_id,
            status="pending",
        )
        assert retried_transcription
        assert retried_transcription["assignment_epoch"] == blocked["assignment_epoch"]
        assert (
            len(u.rows("jobs", kind="extract_document", target_id=document_item["id"]))
            == 1
        )


def test_불명확한_전사_결과는_재개해도_자동_재실행하지_않는다(
    company_case, monkeypatch
):
    request, users, runtime = company_case
    company, work, recording_id, recording_item, _, transcribe_job, _ = (
        _queue_company_recording_job(request, runtime, users)
    )

    def timeout_after_request(_adapter, _data, _container, _terms):
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", transcribe_job["id"])
            attempt = u.one(
                "job_attempts", job_id=job["id"], lease_epoch=job["lease_epoch"]
            )
            assert attempt["effect_started_at"] is not None
        _set_company_member(request, runtime, company["id"], users["bob"], False)
        raise TimeoutError("전사 제공자 응답 시간 초과")

    monkeypatch.setattr(type(runtime.adapters), "transcribe", timeout_after_request)
    assert execute(runtime, transcribe_job["id"]) is False
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", transcribe_job["id"])["status"] == "unknown"

    _reassign_company_run(request, runtime, company, work, users["charlie"])
    blocked = request("charlie", "GET", f"/runs/{work['run']['id']}").json()["data"]
    resumed = request(
        "charlie",
        "POST",
        f"/runs/{work['run']['id']}/resume",
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert resumed.status_code == 200, resumed.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        item = u.get("input_items", recording_item["id"])
        assert item["status"] == "failed"
        assert item["error_code"] == "RESULT_UNKNOWN"
        assert u.get("jobs", transcribe_job["id"])["status"] == "unknown"
        assert len(u.rows("jobs", kind="transcribe", target_id=recording_id)) == 1


def test_제외한_전사입력의_불명확결과가_보고서_생성_재개를_막지_않는다(
    company_case, monkeypatch
):
    request, users, runtime = company_case
    (
        company,
        work,
        _recording_id,
        recording_item,
        document_item,
        transcribe_job,
        extract_job,
    ) = _queue_company_recording_job(request, runtime, users)

    def timeout_after_request(_adapter, _data, _container, _terms):
        raise TimeoutError("전사 제공자 응답 시간 초과")

    monkeypatch.setattr(type(runtime.adapters), "transcribe", timeout_after_request)
    assert execute(runtime, transcribe_job["id"]) is False
    assert execute(runtime, extract_job["id"]) is True

    excluded = request(
        "bob",
        "POST",
        f"/inputs/{recording_item['id']}/actions",
        json={"action": "exclude"},
    )
    assert excluded.status_code == 200, excluded.json()
    completed = request(
        "bob",
        "POST",
        f"/runs/{work['run']['id']}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )
    assert completed.status_code == 200, completed.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        generation = u.one("jobs", run_id=work["run"]["id"], kind="generate_report")
        assert generation and generation["status"] == "pending"
        assert u.get("jobs", transcribe_job["id"])["status"] == "unknown"
        assert u.get("input_items", recording_item["id"])["status"] == "excluded"
        assert u.get("input_items", document_item["id"])["status"] == "valid"

    _set_company_member(request, runtime, company["id"], users["bob"], False)
    _reassign_company_run(request, runtime, company, work, users["charlie"])
    blocked = request("charlie", "GET", f"/runs/{work['run']['id']}").json()["data"]
    resumed = request(
        "charlie",
        "POST",
        f"/runs/{work['run']['id']}/resume",
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert resumed.status_code == 200, resumed.json()
    assert resumed.json()["data"]["status"] == "generating"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        jobs = u.rows("jobs", run_id=work["run"]["id"], kind="generate_report")
        assert len(jobs) == 2
        assert [job["status"] for job in jobs].count("pending") == 1
        assert u.get("jobs", generation["id"])["status"] == "cancelled"
        assert not u.rows("job_attempts", job_id=generation["id"])
        assert u.get("jobs", transcribe_job["id"])["status"] == "unknown"
        assert u.get("input_items", recording_item["id"])["status"] == "excluded"
        assert (
            u.get("input_items", recording_item["id"])["error_code"] == "RESULT_UNKNOWN"
        )
        assert u.get("workflow_runs", work["run"]["id"])["generation_input_snapshot"][
            "input_ids"
        ] == [document_item["id"]]


@pytest.mark.parametrize("stage", ["generation", "check"])
def test_현재_생성_또는_검수_job의_불명확결과는_명시재개를_차단한다(
    company_case, stage
):
    from app.modules.workflow import service as workflow_service

    request, users, runtime = company_case
    company, template, work = _start_company_run(request, users, runtime)
    run_id = work["run"]["id"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        if stage == "check":
            report_row = u.add(
                "reports",
                workflow_id=work["workflow"]["id"],
                owner_id=None,
                owner_company_id=company["id"],
                owner_kind="company",
                work_context={"kind": "company", "company_id": company["id"]},
                latest_revision_id=None,
                known_max_version=1,
                state_version=1,
            )
            revision = u.add(
                "report_revisions",
                owner_id=None,
                owner_company_id=company["id"],
                owner_kind="company",
                workflow_id=work["workflow"]["id"],
                report_id=report_row["id"],
                run_id=run_id,
                version_no=1,
                template_id=template["id"],
                title="검수 재개",
                body={"sections": [], "followups": []},
                source_refs=[],
                delivery_config={
                    "recipients": [],
                    "attachment_ref_ids": [],
                    "output_format": "pdf",
                    "output_source_ids": [],
                },
                created_by=users["bob"],
                completion_policy="independent_review",
                contributor_ids=[],
            )
            u.change(
                "reports",
                {"id": report_row["id"]},
                latest_revision_id=revision["id"],
            )
            target_id = revision["id"]
            kind = "check_report"
            run_status = "checking"
        else:
            target_id = run_id
            kind = "generate_report"
            run_status = "generating"
            u.change(
                "workflow_runs",
                {"id": run_id},
                generation_input_snapshot={"input_ids": []},
            )
        job = workflow_service.register_job(
            u,
            kind,
            target_id,
            users["bob"],
            workflow_id=work["workflow"]["id"],
            run_id=run_id,
        )
        u.change(
            "jobs",
            {"id": job["id"]},
            status="unknown",
            error_code="RESULT_UNKNOWN",
            error_info={"code": "RESULT_UNKNOWN", "external_result": "unknown"},
        )
        u.change("workflow_runs", {"id": run_id}, status=run_status)

    _set_company_member(request, runtime, company["id"], users["bob"], False)
    _reassign_company_run(request, runtime, company, work, users["charlie"])
    blocked = request("charlie", "GET", f"/runs/{run_id}").json()["data"]
    resumed = request(
        "charlie",
        "POST",
        f"/runs/{run_id}/resume",
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert resumed.status_code == 409, resumed.json()
    assert resumed.json()["error"]["code"] == "INVALID_STATE"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", job["id"])["status"] == "unknown"
        assert not u.one("active_slots", owner_id=users["charlie"])


def test_전사응답후_원본유실은_결과불명으로_분류하고_재실행하지_않는다(
    company_case, monkeypatch
):
    request, users, runtime = company_case
    company, work, recording_id, recording_item, _, transcribe_job, _ = (
        _queue_company_recording_job(request, runtime, users)
    )
    response_received = False
    transcription_calls = 0
    original_read = runtime.storage.read

    def transcribe(_adapter, _data, _container, _terms):
        nonlocal response_received, transcription_calls
        transcription_calls += 1
        response_received = True
        return [
            {
                "start_ms": 100,
                "end_ms": 3000,
                "raw_text": "응답 수신 후 원본 유실",
                "corrected_text": "응답 수신 후 원본 유실",
            }
        ]

    def read_after_response(key):
        if response_received:
            raise FileNotFoundError(key)
        return original_read(key)

    monkeypatch.setattr(type(runtime.adapters), "transcribe", transcribe)
    monkeypatch.setattr(runtime.storage, "read", read_after_response)
    assert execute(runtime, transcribe_job["id"]) is False
    assert transcription_calls == 1
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", transcribe_job["id"])
        assert job["status"] == "unknown"
        assert job["error_code"] == "RESULT_UNKNOWN"
        assert job["error_info"]["external_result"] == "unknown"
        item = u.get("input_items", recording_item["id"])
        assert item["status"] == "failed"
        assert item["error_code"] == "RESULT_UNKNOWN"
        attempt = u.one(
            "job_attempts", job_id=job["id"], lease_epoch=job["lease_epoch"]
        )
        assert attempt["effect_started_at"] is not None

    _set_company_member(request, runtime, company["id"], users["bob"], False)
    _reassign_company_run(request, runtime, company, work, users["charlie"])
    blocked = request("charlie", "GET", f"/runs/{work['run']['id']}").json()["data"]
    resumed = request(
        "charlie",
        "POST",
        f"/runs/{work['run']['id']}/resume",
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert resumed.status_code == 200, resumed.json()
    assert execute(runtime, transcribe_job["id"]) is False
    assert transcription_calls == 1
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", transcribe_job["id"])["status"] == "unknown"
        assert len(u.rows("jobs", kind="transcribe", target_id=recording_id)) == 1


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
