"""Exercise the existing PC command protocol against a local temporary folder."""

from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4

from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from tests.test_poc_company import company_case
from tests.test_poc_company_delivery import _approve, _company_form
from tests.test_poc_company_registration import _change_member, _data

__all__ = ["company_case"]


def _connect(request, actor):
    device = str(uuid4())
    _data(request(actor, "POST", "/devices/heartbeat", json={"device_id": device}), 200)
    source = _data(
        request(
            actor,
            "POST",
            "/sources",
            json={
                "kind": "pc",
                "purpose": "output",
                "device_id": device,
                "locator": str(uuid4()),
            },
        ),
        201,
    )
    return device, source["id"]


def _commands(request, actor, device):
    return _data(request(actor, "GET", f"/devices/{device}/commands"), 200)["items"]


def _claim(request, actor, device, command):
    return _data(
        request(
            actor,
            "POST",
            f"/pc-commands/{command['id']}/claim",
            json={"device_id": device},
        ),
        200,
    )


def _submit(request, actor, device, lease, outcome, files=()):
    return request(
        actor,
        "POST",
        f"/pc-commands/{lease['command']['id']}/result",
        json={
            "device_id": device,
            "claim_token": lease["claim_token"],
            "outcome": outcome,
            "files": list(files),
        },
    )


def _setup_company(request, users, runtime):
    company = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": users["alice"],
                "name": "회사 PC 저장 폴더",
                "quota_bytes": 10_000_000,
            },
        ),
        201,
    )["id"]
    _change_member(request, users, company, "bob", revision=1, admin=True)
    _change_member(request, users, company, "charlie", revision=2)
    template, definition = _company_form(request, runtime, company)
    return company, template, definition


def _job(runtime, approval_id):
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        task = store.one("storage_tasks", approval_id=approval_id)
        return task, store.one("jobs", kind="store_backup", target_id=task["id"])


def _write(request, actor, lease, folder):
    target = lease["command"]["target"]
    response = request(actor, "GET", f"/files/{target['file_ref_id']}")
    assert response.status_code == 200, response.text
    assert sha256(response.content).hexdigest() == target["sha256"]
    path = folder / target["relative_locator"]
    path.write_bytes(response.content)
    return {
        "relative_locator": path.name,
        "filename": path.name,
        "size_bytes": path.stat().st_size,
        "sha256": sha256(path.read_bytes()).hexdigest(),
        "modified_at": datetime.now(timezone.utc).isoformat(),
    }


def test_회사_PC_승인_고정본만_저장하는_실제_로컬_명령(company_case, tmp_path):
    request, users, runtime = company_case
    company, template, definition = _setup_company(request, users, runtime)
    folder = tmp_path / "receiver"
    folder.mkdir()
    device, destination = _connect(request, "charlie")
    approved, _ = _approve(
        company_case,
        company,
        template,
        definition,
        [],
        actor="charlie",
        output_source_ids=[destination],
    )
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        task = store.one("storage_tasks", approval_id=approved["id"])
        job = store.one("jobs", kind="store_backup", target_id=task["id"])
        snapshot = store.get("approvals", approved["id"])
        assert (job["owner_id"], job["owner_company_id"], job["actor_user_id"]) == (
            None,
            company,
            users["charlie"],
        )
        assert snapshot["snapshot"]["pc_sender"] == {
            "user_id": users["charlie"],
            "source_ids": [destination],
        }
    assert execute(runtime, job["id"])
    commands = _commands(request, "charlie", device)
    assert len(commands) == 3
    assert request("bob", "GET", f"/devices/{device}/commands").status_code == 404
    for command in commands:
        target = command["target"]
        if target["relative_locator"].endswith(".json"):
            assert (
                request("charlie", "GET", f"/files/{target['file_ref_id']}").status_code
                == 404
            )
        lease = _claim(request, "charlie", device, command)
        facts = _write(request, "charlie", lease, folder)
        _data(_submit(request, "charlie", device, lease, "succeeded", [facts]), 200)
    assert len(list(folder.iterdir())) == 3
    assert not _commands(request, "charlie", device)
    assert not execute(runtime, job["id"])
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        assert store.get("storage_tasks", task["id"])["status"] == "succeeded"
        assert store.get("approvals", approved["id"]) == snapshot


def test_회사_PC_연결과_소속을_해제하면_미실행만_막고_새_담당자는_새_승인을_받는다(
    company_case, tmp_path
):
    request, users, runtime = company_case
    company, template, definition = _setup_company(request, users, runtime)
    device, destination = _connect(request, "charlie")

    def approve(actor, source):
        approved, _ = _approve(
            company_case,
            company,
            template,
            definition,
            [],
            actor=actor,
            output_source_ids=[source],
        )
        task, job = _job(runtime, approved["id"])
        return approved, task, job

    fixed, fixed_task, fixed_job = approve("charlie", destination)
    assert execute(runtime, fixed_job["id"])
    leases = [
        _claim(request, "charlie", device, command)
        for command in _commands(request, "charlie", device)
    ]
    assert len(leases) == 3
    data = _write(request, "charlie", leases[0], tmp_path)
    _data(_submit(request, "charlie", device, leases[0], "succeeded", [data]), 200)
    _data(_submit(request, "charlie", device, leases[1], "unknown"), 200)
    _data(_submit(request, "charlie", device, leases[2], "failed"), 200)
    _, not_started, not_started_job = approve("charlie", destination)
    _data(
        request(
            "charlie",
            "POST",
            f"/sources/{destination}/disconnect",
            json={"delete_collected_data": False},
        ),
        202,
    )
    assert not execute(runtime, not_started_job["id"])
    next_device, next_source = _connect(request, "charlie")
    _, departing, departing_job = approve("charlie", next_source)
    assert execute(runtime, departing_job["id"])
    pending = _commands(request, "charlie", next_device)
    assert len(pending) == 3
    claimed = _claim(request, "charlie", next_device, pending[0])
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        current = store.get("companies", company)
        member = store.one(
            "company_memberships", company_id=company, user_id=users["charlie"]
        )
        fixed_approval = store.get("approvals", fixed["id"])
    _data(
        request(
            "alice",
            "PUT",
            f"/admin/companies/{company}/members/{users['charlie']}",
            json={
                "active": False,
                "is_admin": False,
                "expected_company_revision": current["revision"],
                "expected_member_revision": member["revision"],
            },
        ),
        200,
    )
    assert not _commands(request, "charlie", next_device)
    assert _submit(request, "charlie", next_device, claimed, "unknown").status_code in {
        404,
        409,
    }
    successor_device, successor_source = _connect(request, "alice")
    assert not _commands(request, "alice", successor_device)
    assert (
        request(
            "alice",
            "POST",
            f"/pc-commands/{pending[1]['id']}/claim",
            json={"device_id": successor_device},
        ).status_code
        == 404
    )
    replacement, _, replacement_job = approve("alice", successor_source)
    assert replacement["id"] != fixed["id"] and execute(runtime, replacement_job["id"])
    assert len(_commands(request, "alice", successor_device)) == 3
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        assert store.get("approvals", fixed["id"]) == fixed_approval
        assert store.get("storage_tasks", not_started["id"])["status"] == "failed"
        assert store.get("jobs", not_started_job["id"])["status"] == "cancelled"
        assert store.get("storage_tasks", departing["id"])["status"] == "unknown"
        assert store.get("jobs", departing_job["id"])["next_reconcile_at"] is None
        assert {
            entry["status"]
            for entry in store.rows("storage_items", storage_task_id=fixed_task["id"])
        } == {"succeeded", "unknown", "failed"}
        assert {
            entry["status"]
            for entry in store.rows("pc_commands", job_id=departing_job["id"])
        } == {"unknown", "cancelled"}
