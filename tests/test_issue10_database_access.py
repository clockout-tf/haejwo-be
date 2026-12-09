"""PostgreSQL 트랜잭션 경계와 동기 DB 접근 회귀 테스트."""

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from threading import Barrier, Event, Thread
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, OperationalError

from app.bootstrap import Runtime
from app.core.config import Config
from app.main import create_app
from app.modules.auth.service import issue_session
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine, run_db_transaction
from scripts.seed import seed


@contextmanager
def _blocked_users_table(
    database: Engine, runtime: Runtime
) -> Iterator[dict[str, Any]]:
    with ExitStack() as cleanup:
        users_query_started = Event()

        def observe_users_query(
            _conn, _cursor, statement, _parameters, _context, _many
        ):
            if "from users" in statement.lower():
                users_query_started.set()

        event.listen(runtime.engine, "before_cursor_execute", observe_users_query)
        cleanup.callback(
            event.remove, runtime.engine, "before_cursor_execute", observe_users_query
        )

        blocker = database.connect()
        cleanup.callback(blocker.close)
        blocker_transaction = blocker.begin()

        def rollback_blocker():
            if blocker_transaction.is_active:
                try:
                    blocker_transaction.rollback()
                except DBAPIError:
                    if not blocker.invalidated:
                        raise

        cleanup.callback(rollback_blocker)
        blocker_pid = blocker.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
        blocker.exec_driver_sql("LOCK TABLE users IN ACCESS EXCLUSIVE MODE")
        health_requested = Event()
        health_completed = Event()
        forced_unlock = Event()

        def release_lock_if_event_loop_stalls():
            if health_requested.wait(timeout=5) and not health_completed.wait(
                timeout=2
            ):
                forced_unlock.set()
                with database.begin() as control:
                    control.execute(
                        sa.text("SELECT pg_terminate_backend(:pid)"),
                        {"pid": blocker_pid},
                    )

        watchdog = Thread(target=release_lock_if_event_loop_stalls, daemon=True)
        watchdog.start()

        def stop_watchdog():
            health_requested.set()
            health_completed.set()
            watchdog.join(timeout=3)
            assert not watchdog.is_alive()

        cleanup.callback(stop_watchdog)
        yield {
            "blocker": blocker,
            "blocker_transaction": blocker_transaction,
            "forced_unlock": forced_unlock,
            "health_completed": health_completed,
            "health_requested": health_requested,
            "listener": observe_users_query,
            "users_query_started": users_query_started,
            "watchdog": watchdog,
        }


@pytest.fixture
def database(postgres_database_url):
    engine = create_engine(postgres_database_url)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE issue10_rows (id integer PRIMARY KEY, value integer NOT NULL)"
        )
        connection.exec_driver_sql("INSERT INTO issue10_rows VALUES (1, 0), (2, 0)")
    try:
        yield engine
    finally:
        engine.dispose()


def test_업무_트랜잭션은_격리_수준과_변경을_함께_관리한다(database):
    from app.platform.database.store import run_uow_transaction

    def action(u):
        isolation = u.connection.exec_driver_sql(
            "SHOW transaction_isolation"
        ).scalar_one()
        u.connection.exec_driver_sql(
            "UPDATE issue10_rows SET value = value + 1 WHERE id = 1"
        )
        return isolation

    assert (
        run_uow_transaction(database, action, repeatable_read=True) == "repeatable read"
    )
    with database.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT value FROM issue10_rows WHERE id = 1"
            ).scalar_one()
            == 1
        )


def test_업무_트랜잭션_재시도는_변경을_되돌리고_격리_수준을_유지한다(database):
    from app.platform.database.store import run_uow_transaction

    isolations = []

    def action(u):
        isolations.append(
            u.connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
        )
        u.connection.exec_driver_sql(
            "UPDATE issue10_rows SET value = value + 1 WHERE id = 1"
        )
        if len(isolations) == 1:
            u.connection.exec_driver_sql(
                "DO $$ BEGIN RAISE EXCEPTION '재시도 검증' "
                "USING ERRCODE = '40001'; END $$"
            )

    run_uow_transaction(database, action, repeatable_read=True)

    assert isolations == ["repeatable read", "repeatable read"]
    with database.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT value FROM issue10_rows WHERE id = 1"
            ).scalar_one()
            == 1
        )


@pytest.mark.parametrize("sqlstate", ["40P01", "40001"])
def test_허용된_postgresql_오류는_실패한_트랜잭션을_롤백하고_재시도한다(
    database, sqlstate
):
    attempts = 0

    def action(connection):
        nonlocal attempts
        attempts += 1
        connection.exec_driver_sql(
            "UPDATE issue10_rows SET value = value + 1 WHERE id = 1"
        )
        if attempts == 1:
            connection.exec_driver_sql(
                "DO $$ BEGIN RAISE EXCEPTION '재시도 검증' "
                f"USING ERRCODE = '{sqlstate}'; END $$"
            )
        return connection.exec_driver_sql(
            "SELECT value FROM issue10_rows WHERE id = 1"
        ).scalar_one()

    result = run_db_transaction(database, action)

    assert attempts == 2
    assert result == 1
    with database.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT value FROM issue10_rows WHERE id = 1"
            ).scalar_one()
            == 1
        )


def test_허용된_오류가_반복되면_세_번째_시도에서_중단한다(database):
    attempts = 0

    def action(connection):
        nonlocal attempts
        attempts += 1
        connection.exec_driver_sql(
            "UPDATE issue10_rows SET value = value + 1 WHERE id = 1"
        )
        connection.exec_driver_sql(
            "DO $$ BEGIN RAISE EXCEPTION '재시도 한도 검증' "
            "USING ERRCODE = '40001'; END $$"
        )

    with pytest.raises(DBAPIError) as captured:
        run_db_transaction(database, action)

    assert captured.value.orig.sqlstate == "40001"
    assert attempts == 3
    with database.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT value FROM issue10_rows WHERE id = 1"
            ).scalar_one()
            == 0
        )


@pytest.mark.parametrize(("sqlstate", "retry"), [("23505", True), ("40001", False)])
def test_허용되지_않은_오류와_재시도_비활성화는_한번만_실행한다(
    database, sqlstate, retry
):
    attempts = 0

    def action(connection):
        nonlocal attempts
        attempts += 1
        connection.exec_driver_sql(
            "UPDATE issue10_rows SET value = value + 1 WHERE id = 1"
        )
        connection.exec_driver_sql(
            "DO $$ BEGIN RAISE EXCEPTION '재시도 금지 검증' "
            f"USING ERRCODE = '{sqlstate}'; END $$"
        )

    with pytest.raises(DBAPIError):
        run_db_transaction(database, action, retry=retry)

    assert attempts == 1
    with database.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT value FROM issue10_rows WHERE id = 1"
            ).scalar_one()
            == 0
        )


def test_postgresql_행_잠금_경합은_잠금_해제_후_한번만_커밋한다(database):
    started = Event()
    finished = Event()
    attempts = 0
    result = []

    def update_row():
        nonlocal attempts

        def action(connection):
            nonlocal attempts
            attempts += 1
            started.set()
            connection.exec_driver_sql(
                "UPDATE issue10_rows SET value = value + 1 WHERE id = 1"
            )
            return "saved"

        try:
            result.append(run_db_transaction(database, action))
        finally:
            finished.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with database.begin() as blocker:
            blocker.exec_driver_sql(
                "SELECT id FROM issue10_rows WHERE id = 1 FOR UPDATE"
            ).one()
            future = executor.submit(update_row)
            assert started.wait(timeout=2)
            assert not finished.wait(timeout=0.1)
            blocker.exec_driver_sql(
                "UPDATE issue10_rows SET value = value WHERE id = 1"
            )
        future.result(timeout=2)

    assert result == ["saved"]
    assert attempts == 1
    with database.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT value FROM issue10_rows WHERE id = 1"
            ).scalar_one()
            == 1
        )


def test_postgresql_serializable_경합은_충돌_트랜잭션을_재실행한다(database):
    first_read = Barrier(2)
    attempts = [0, 0]

    def update_after_read(worker_id):
        def action(connection):
            attempts[worker_id] += 1
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
            value = connection.exec_driver_sql(
                "SELECT value FROM issue10_rows WHERE id = 1"
            ).scalar_one()
            if attempts[worker_id] == 1:
                first_read.wait(timeout=5)
            connection.execute(
                sa.text("UPDATE issue10_rows SET value = :value WHERE id = 1"),
                {"value": value + 1},
            )

        return run_db_transaction(database, action)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(update_after_read, 0)
        second = executor.submit(update_after_read, 1)
        first.result(timeout=5)
        second.result(timeout=5)

    assert sorted(attempts) == [1, 2]
    with database.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT value FROM issue10_rows WHERE id = 1"
            ).scalar_one()
            == 2
        )


def test_commit_완료후_연결오류_모의주입시_콜백을_재실행하지_않는다(database):
    attempts = 0

    def fail_after_database_commit(connection):
        if not connection.info.pop("issue10_drop_commit_ack", False):
            return
        # DBAPI 수준에서 PostgreSQL 커밋을 완료한 뒤 연결 오류를 모의 주입한다.
        connection.connection.driver_connection.commit()
        raise OperationalError(
            "COMMIT",
            None,
            OSError("테스트용 커밋 후 연결 오류"),
            connection_invalidated=True,
        )

    event.listen(database, "commit", fail_after_database_commit)

    def action(connection):
        nonlocal attempts
        attempts += 1
        connection.exec_driver_sql(
            "UPDATE issue10_rows SET value = value + 1 WHERE id = 1"
        )
        connection.info["issue10_drop_commit_ack"] = True
        return "commit outcome unknown"

    try:
        with pytest.raises(DBAPIError):
            run_db_transaction(database, action)

        assert attempts == 1
        with database.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT value FROM issue10_rows WHERE id = 1"
                ).scalar_one()
                == 1
            )
    finally:
        event.remove(database, "commit", fail_after_database_commit)


@pytest.mark.asyncio
async def test_실제_api의_동기_DB_대기_중_다른_api_요청은_응답한다(database, tmp_path):
    metadata.create_all(database)
    ids = seed(database)
    with database.begin() as connection:
        session_token = issue_session(UnitOfWork(connection), ids["author"])

    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        database_url=database.url.render_as_string(hide_password=False),
        document_index_backend="memory",
        storage_dir=tmp_path,
        session_secret="issue10-test-session-secret",
        origin="http://testserver",
        cookie_secure=False,
    )
    with ExitStack() as cleanup:
        runtime = Runtime(config)
        cleanup.callback(runtime.engine.dispose)
        cleanup.callback(runtime.telemetry.shutdown)
        app = create_app(config)
        app.state.runtime = runtime
        with _blocked_users_table(database, runtime) as probe:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                client.cookies.set("haejwo_session", session_token)
                me_request = asyncio.create_task(client.get("/api/v1/me"))
                assert await asyncio.to_thread(
                    probe["users_query_started"].wait, timeout=3
                )
                assert not me_request.done()

                probe["health_requested"].set()
                health_response = await client.get("/api/v1/health")
                probe["health_completed"].set()
                assert health_response.status_code == 200
                assert not me_request.done()

                probe["blocker_transaction"].commit()
                me_response = await me_request
                assert me_response.status_code == 200
                assert not probe["forced_unlock"].is_set()


def test_api_잠금_준비후_오류가나도_리소스와_잠금을_정리한다(database, tmp_path):
    metadata.create_all(database)
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        database_url=database.url.render_as_string(hide_password=False),
        document_index_backend="memory",
        storage_dir=tmp_path,
        session_secret="issue10-test-session-secret",
        origin="http://testserver",
        cookie_secure=False,
    )

    runtime = Runtime(config)
    probe = None
    try:
        with pytest.raises(RuntimeError, match="injected setup failure"):
            with _blocked_users_table(database, runtime) as probe:
                raise RuntimeError("injected setup failure")

        with database.begin() as connection:
            connection.exec_driver_sql(
                "LOCK TABLE users IN ACCESS EXCLUSIVE MODE NOWAIT"
            )
        assert probe["blocker"].closed
        assert not probe["blocker_transaction"].is_active
        assert not probe["watchdog"].is_alive()
        assert not event.contains(
            runtime.engine,
            "before_cursor_execute",
            probe["listener"],
        )
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()
