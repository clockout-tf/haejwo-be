from uuid import uuid4

import pytest

from app.modules.settings.service import initialize
from app.modules.transcription import audio
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from tests.test_company_workflows import _create, _set_company_member
from tests.test_transcription import upload_recording

pytest_plugins = ["tests.test_company_workflows"]


@pytest.mark.parametrize(
    "revoke", [None, "before", "preparing", "during", "classified"]
)
def test_회사_전사는_호출과_저장_전에_권한을_확인한다(
    company_case, monkeypatch, revoke
):
    request, ids, runtime = company_case
    company_id = _create(request, ids["alice"], f"회사 전사 {uuid4()}")["id"]
    actor = ids["bob"]
    _set_company_member(request, runtime, company_id, actor, True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("companies", {"id": company_id}, quota_bytes=50_000_000)
        initialize(u, actor)
        device = u.add("devices", user_id=actor, last_seen_at=u.timestamp)
        template = u.add(
            "report_templates",
            template_key=f"company-stt-{uuid4()}",
            schema={"title": "회사 보고", "sections": ["summary"]},
            version=1,
            enabled=True,
        )
    response = request(
        "bob",
        "POST",
        "/workflows",
        json={
            "work_context": {
                "kind": "company",
                "company_id": company_id,
                "org_id": None,
            },
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["recording"],
        },
    )
    assert response.status_code == 201, response.text
    run_id = response.json()["data"]["run"]["id"]
    runtime.config = runtime.config.model_copy(update={"use_test_adapters": False})
    job_id = upload_recording(runtime, actor, run_id, device["id"])
    calls = []

    def revoke_membership():
        with runtime.engine.begin() as connection:
            UnitOfWork(connection).change(
                "company_memberships",
                {"company_id": company_id, "user_id": actor},
                active=False,
            )

    def transcribe(*args):
        calls.append(True)
        if revoke == "during":
            revoke_membership()
        return [
            {
                "start_ms": 0,
                "end_ms": 10000,
                "raw_text": "회사 회의",
                "corrected_text": "회사 회의",
            }
        ]

    monkeypatch.setattr(
        audio,
        "prepare_audio",
        lambda data, codec, container: (data, container, None, {}),
    )
    runtime.adapters.prepare_transcription = (
        revoke_membership if revoke == "preparing" else lambda: None
    )
    runtime.adapters.transcribe = transcribe
    if revoke == "before":
        revoke_membership()
    if revoke == "classified":
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.change(
                "classification_policies",
                {
                    "resource_type": "recording",
                    "resource_id": u.get("jobs", job_id)["target_id"],
                },
                classification="L3",
            )
    success = execute(runtime, job_id)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", job_id)
        transcript = u.one("transcripts", recording_id=job["target_id"])
        assert len(calls) == int(revoke in {None, "during"}), job["error_code"]
        assert success is (revoke is None), job["error_code"]
        if revoke:
            assert transcript is None
        else:
            assert transcript["status"] == "ready"
            assert transcript["ownership_company_id"] == company_id
            assert transcript["ownership_user_id"] is None
