"""Company draft ownership and authorization through the actual registration API."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.platform.database.store import UnitOfWork
from app.use_cases import template_registrations as registrations
from app.use_cases.template_candidate import DOCX
from app.workers.engine import claim, execute
from tests.test_company_workflows import company_case

__all__ = ["company_case"]

ORIGINAL = Path(__file__).parent / "fixtures" / "reports" / "blank-weekly.docx"


def _data(response, expected):
    assert response.status_code == expected, response.text
    return response.json()["data"]


def _change_member(
    request, users, company_id, target, *, revision, previous=None, admin=False
):
    return _data(
        request(
            "alice",
            "PUT",
            f"/admin/companies/{company_id}/members/{users[target]}",
            json={
                "active": True,
                "is_admin": admin,
                "expected_company_revision": revision,
                "expected_member_revision": previous,
            },
        ),
        200,
    )


def _use_company_template(
    request, runtime, company_id, foreign_company_id, template_id
):
    command = {"template_id": template_id, "input_modes": ["direct"], "source_ids": []}
    assert request("charlie", "POST", "/workflows", json=command).status_code == 404
    foreign_scope = {
        "kind": "company",
        "company_id": foreign_company_id,
        "org_id": None,
    }
    assert (
        request(
            "charlie",
            "POST",
            "/workflows",
            json={**command, "work_context": foreign_scope},
        ).status_code
        == 404
    )
    scope = {"kind": "company", "company_id": company_id, "org_id": None}
    work = _data(
        request(
            "charlie", "POST", "/workflows", json={**command, "work_context": scope}
        ),
        201,
    )
    run = work["run"]["id"]
    input_id = _data(
        request(
            "charlie",
            "POST",
            f"/runs/{run}/inputs",
            json={
                "source_kind": "direct",
                "client_filename": "company.txt",
            },
        ),
        201,
    )["id"]
    data = "회사의 업무 현황을 작성합니다.".encode()
    upload = _data(
        request(
            "charlie",
            "POST",
            "/uploads",
            json={
                "media_type": "text/plain",
                "filename": "company.txt",
                "size_bytes": len(data),
                "purpose": "input",
                "run_id": run,
                "input_id": input_id,
                "owner": {"kind": "company", "company_id": company_id},
            },
        ),
        201,
    )["id"]
    _data(request("charlie", "PUT", f"/uploads/{upload}/content", content=data), 200)
    _data(
        request(
            "charlie",
            "POST",
            f"/inputs/{input_id}/upload",
            json={"upload_id": upload, "initial_classification": "L1"},
        ),
        202,
    )
    with runtime.engine.begin() as connection:
        extract = UnitOfWork(connection).one(
            "jobs", target_id=input_id, kind="extract_document"
        )
    assert extract and execute(runtime, extract["id"])
    _data(
        request(
            "charlie",
            "POST",
            f"/runs/{run}/input-selection/complete",
            json={"input_modes": ["direct"]},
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
    summary = _data(
        request("charlie", "GET", f"/workflows/{work['workflow']['id']}"), 200
    )
    revision = _data(
        request("charlie", "GET", f"/reports/{summary['latest_report_id']}"), 200
    )["current_revision"]
    assert revision["document"]["template_version_id"] == template_id
    assert revision["actor_scope"]["owner"] == {
        "kind": "company",
        "company_id": company_id,
    }
    return f"/reports/{summary['latest_report_id']}"


def test_회사_양식의_원본과_검증본은_회사_소유이며_권한_회수_후_이전_작업을_반영하지_않는다(
    company_case,
    monkeypatch,
):
    request, users, runtime = company_case
    original = ORIGINAL.read_bytes()
    company = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": users["alice"],
                "name": "회사 양식",
                "quota_bytes": len(original) * 12,
            },
        ),
        201,
    )
    company_id = company["id"]
    owner = {"kind": "company", "company_id": company_id}
    foreign = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": users["charlie"],
                "name": "다른 회사",
                "quota_bytes": len(original) * 12,
            },
        ),
        201,
    )["id"]
    _change_member(request, users, company_id, "bob", revision=1, admin=True)
    _change_member(request, users, company_id, "charlie", revision=2)
    upload = {
        "filename": ORIGINAL.name,
        "media_type": DOCX,
        "size_bytes": len(original),
        "purpose": "template_registration",
        "owner": owner,
    }
    assert request("charlie", "POST", "/uploads", json=upload).status_code in {403, 404}

    def stage(actor):
        reservation = _data(request(actor, "POST", "/uploads", json=upload), 201)["id"]
        _data(
            request(actor, "PUT", f"/uploads/{reservation}/content", content=original),
            200,
        )
        return reservation

    def register(actor, reservation):
        return _data(
            request(
                actor,
                "POST",
                "/template-registrations",
                json={
                    "title": "부서 보고 양식",
                    "owner": owner,
                    "source_upload_id": reservation,
                    "previous_template_id": None,
                    "example_upload_ids": [],
                },
            ),
            201,
        )

    draft = register("bob", stage("bob"))
    untouched = stage("bob")
    path = f"/template-registrations/{draft['id']}"
    assert request("charlie", "GET", path).status_code in {403, 404}
    assert request("charlie", "GET", f"/jobs/{draft['job_id']}").status_code in {
        403,
        404,
    }
    job = claim(runtime, draft["job_id"], "test-company-registration")
    assert (
        job
        and job["owner_company_id"] == company_id
        and job["actor_user_id"] == users["bob"]
    )

    parsed, resume_work = Event(), Event()
    analyze = registrations._analyze

    def delay_after_parsing(*arguments):
        candidate = analyze(*arguments)
        parsed.set()
        assert resume_work.wait(5)
        return candidate

    with monkeypatch.context() as worker, ThreadPoolExecutor(max_workers=1) as executor:
        worker.setattr(registrations, "_analyze", delay_after_parsing)
        result = executor.submit(registrations.execute, runtime, job)
        try:
            assert parsed.wait(5)
            _change_member(request, users, company_id, "bob", revision=3, previous=1)
        finally:
            resume_work.set()
        with pytest.raises(AppError):
            result.result(timeout=5)
    assert request("bob", "GET", path).status_code in {403, 404}
    assert request(
        "bob", "PUT", f"/uploads/{untouched}/content", content=original
    ).status_code in {403, 404, 409}
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        row = store.get("template_registration_drafts", draft["id"])
        assert (
            row["revision"] == draft["revision"] and row["candidate_definition"] is None
        )
        original_ref = row["source_ref_id"]
        assert store.get("file_refs", original_ref)["owner_company_id"] == company_id
        usage = store.one("company_storage_usage", company_id=company_id)
        assert (usage["used_bytes"], usage["reserved_bytes"]) == (len(original), 0)
    assert request("alice", "GET", f"/files/{original_ref}").content == original
    assert request("bob", "GET", f"/files/{original_ref}").status_code == 404

    resumed = _data(
        request(
            "alice",
            "POST",
            f"{path}/analyze",
            json={"expected_revision": draft["revision"]},
        ),
        202,
    )
    assert execute(runtime, resumed["job_id"])

    def validate_current():
        candidate = _data(request("alice", "GET", path), 200)
        assert candidate["owner"] == owner and candidate["candidate"]["owner"] == owner
        answers = {
            question["id"]: question["options"][0]
            for question in candidate["questions"]
        }
        edited = _data(
            request(
                "alice",
                "PATCH",
                path,
                json={
                    "answers": answers,
                    "candidate": candidate["candidate"],
                    "expected_revision": candidate["revision"],
                },
            ),
            200,
        )
        queued = _data(
            request(
                "alice",
                "POST",
                f"{path}/validate",
                json={
                    "candidate_digest": edited["candidate_digest"],
                    "expected_revision": edited["revision"],
                },
            ),
            202,
        )
        assert execute(runtime, queued["job_id"])
        ready = _data(request("alice", "GET", path), 200)
        assert ready["status"] == "ready"
        return {
            "expected_revision": ready["revision"],
            "validated_digest": ready["validated_digest"],
        }

    old_validation = validate_current()
    _change_member(
        request, users, company_id, "bob", revision=4, previous=2, admin=True
    )
    assert (
        request("alice", "POST", f"{path}/activate", json=old_validation).status_code
        == 409
    )
    template = _data(
        request("alice", "POST", f"{path}/activate", json=validate_current()), 201
    )
    assert template["owner"] == owner
    report_path = _use_company_template(
        request, runtime, company_id, foreign, template["id"]
    )
    assert (
        _data(request("charlie", "GET", f"/templates/{template['id']}"), 200)["owner"]
        == owner
    )
    setting = {
        "expected_definition_digest": template["definition_digest"],
        "enabled": False,
    }
    href = f"/admin/companies/{company_id}/templates/{template['id']}"
    assert request("charlie", "PATCH", href, json=setting).status_code in {403, 404}
    assert (
        request(
            "charlie",
            "PATCH",
            f"/admin/companies/{foreign}/templates/{template['id']}",
            json=setting,
        ).status_code
        == 404
    )
    key = str(uuid4())
    disabled = _data(request("alice", "PATCH", href, key=key, json=setting), 200)
    assert (
        not disabled["enabled"]
        and disabled["definition_digest"] == template["definition_digest"]
    )
    assert (
        _data(request("alice", "PATCH", href, key=key, json=setting), 200) == disabled
    )
    assert request("charlie", "GET", f"/templates/{template['id']}").status_code == 404
    assert request("charlie", "GET", report_path).status_code == 200
    listed = _data(
        request(
            "alice",
            "GET",
            "/template-registrations",
            params={"owner_kind": "company", "company_id": company_id},
        ),
        200,
    )
    assert [row["id"] for row in listed["items"]] == [draft["id"]]
