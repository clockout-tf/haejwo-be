"""수동 업무의 독립적인 시작·조회·종료 및 기존 DB 이관 검증."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig

from app.modules.settings.service import initialize
from app.platform.database.store import UnitOfWork, create_engine

pytest_plugins = ["tests.test_company_workflows"]


def test_이관은_기존_슬롯을_보존하고_중복_소유자_롤백을_차단한다(
    postgres_database_url, monkeypatch
):
    monkeypatch.setenv("DATABASE_URL", postgres_database_url)
    config = AlembicConfig("alembic.ini")
    engine = create_engine(postgres_database_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "CREATE TABLE active_slots(owner_id uuid PRIMARY KEY, run_id uuid NOT NULL UNIQUE, acquired_at timestamptz NOT NULL DEFAULT now())"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO active_slots(owner_id,run_id) VALUES (gen_random_uuid(), gen_random_uuid())"
                )
            )
        command.stamp(config, "0046_warning_ack")
        command.upgrade(config, "0047_concurrent_workflows")
        with engine.begin() as conn:
            assert sa.inspect(conn).get_pk_constraint("active_slots")[
                "constrained_columns"
            ] == ["owner_id", "run_id"]
            assert conn.scalar(sa.text("SELECT count(*) FROM active_slots")) == 1
            conn.execute(
                sa.text(
                    "INSERT INTO active_slots(owner_id,run_id) SELECT owner_id,gen_random_uuid() FROM active_slots"
                )
            )
        with pytest.raises(RuntimeError, match="여러 업무"):
            command.downgrade(config, "0046_warning_ack")
        with engine.begin() as conn:
            assert conn.scalar(sa.text("SELECT count(*) FROM active_slots")) == 2
    finally:
        engine.dispose()


def test_두_업무의_목록과_종료_권한을_검증한다(company_case):
    request, ids, runtime = company_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["alice"])
        template = u.add(
            "report_templates",
            template_key=f"manual-{uuid4()}",
            schema={"title": "업무 보고", "sections": ["summary"]},
            version=1,
            enabled=True,
        )
    created = []
    for mode in ["direct", "recording"]:
        response = request(
            "alice",
            "POST",
            "/workflows",
            json={
                "template_id": template["id"],
                "source_ids": [],
                "input_modes": [mode],
            },
        )
        assert response.status_code == 201, response.text
        created.append(response.json()["data"]["run"]["id"])

    def active(actor):
        return {
            row["active_run_id"]
            for row in request(actor, "GET", "/workflows").json()["data"]["items"]
            if row["active_run_id"]
        }

    assert active("alice") == set(created)
    assert not active("bob")
    assert (
        request("alice", "GET", "/dashboard").json()["data"]["active_run"]["id"]
        == created[-1]
    )
    assert request("bob", "POST", f"/runs/{created[1]}/end", json={}).status_code in {
        403,
        404,
    }
    assert (
        request("alice", "POST", f"/runs/{created[1]}/end", json={}).status_code == 200
    )
    assert active("alice") == {created[0]}
    assert (
        request("alice", "GET", "/dashboard").json()["data"]["active_run"]["id"]
        == created[0]
    )


@pytest.mark.parametrize("status", ["generating", "checking"])
def test_생성과_검수_중에는_종료할_수_없다(company_case, status):
    from tests.test_company_workflows import _start_private_run

    request, ids, runtime = company_case
    run = _start_private_run(request, runtime, ids["alice"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("workflow_runs", {"id": run["id"]}, status=status)
    response = request("alice", "POST", f"/runs/{run['id']}/end", json={})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_STATE"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("workflow_runs", run["id"])["status"] == status
        assert u.one("active_slots", owner_id=ids["alice"], run_id=run["id"])


def test_같은_업무와_기기에서_동시_녹음_요청은_한_건만_생성한다(company_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    request, ids, runtime = company_case
    actor = ids["alice"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, actor)
        template = u.add(
            "report_templates",
            template_key=f"recording-{uuid4()}",
            schema={"title": "회의록", "sections": ["summary"]},
            version=1,
            enabled=True,
        )
        device = u.add("devices", user_id=actor, last_seen_at=u.timestamp)
    response = request(
        "alice",
        "POST",
        "/workflows",
        json={
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["recording"],
        },
    )
    assert response.status_code == 201
    run_id = response.json()["data"]["run"]["id"]
    barrier = Barrier(2)

    def start():
        barrier.wait(timeout=10)
        return request(
            "alice",
            "POST",
            f"/runs/{run_id}/recordings",
            json={
                "device_id": device["id"],
                "mode": "meeting",
                "codec": "opus",
                "container": "webm",
                "initial_classification": "L1",
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        submissions = [pool.submit(start) for _ in range(2)]
        responses = [result.result(timeout=30) for result in submissions]
    assert sorted(response.status_code for response in responses) == [201, 409]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert len(u.rows("recordings", run_id=run_id)) == 1
        assert len(u.rows("input_items", run_id=run_id)) == 1
