from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine

from app.core.exceptions import require
from app.platform.database.schema import metadata
from app.platform.database.scope_metadata import schedule_fields, template_fields

T = TypeVar("T")


def now() -> datetime:
    return datetime.now(timezone.utc)


def utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def uid() -> str:
    return str(uuid4())


def create_engine(url: str) -> Engine:
    engine = sa.create_engine(url, pool_pre_ping=True, hide_parameters=True)
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def foreign_keys(dbapi, _):
            dbapi.execute("PRAGMA foreign_keys=ON")

    return engine


def run_db_transaction(
    engine: Engine, action: Callable[[Connection], Any], *, retry: bool = True
) -> Any:
    """Retry only PG errors that establish transaction rollback.

    The callback must contain database-only effects. Network calls and any
    uncertain commit/connection errors must never be replayed here.
    """
    from time import sleep

    from sqlalchemy.exc import DBAPIError

    for attempt in range(3 if retry else 1):
        try:
            with engine.begin() as conn:
                return action(conn)
        except DBAPIError as exc:
            state = getattr(exc.orig, "sqlstate", None) or getattr(
                exc.orig, "pgcode", None
            )
            if (
                not retry
                or exc.connection_invalidated
                or state not in {"40P01", "40001"}
                or attempt == 2
            ):
                raise
            sleep(0.025 * (attempt + 1))


def run_uow_transaction(
    engine: Engine,
    action: Callable[["UnitOfWork"], T],
    *,
    retry: bool = True,
    repeatable_read: bool = False,
) -> T:
    """업무 작업을 하나의 DB 트랜잭션에서 실행한다.

    재시도할 수 있으므로 콜백에는 외부 효과를 포함하지 않는다.
    """

    def execute(connection: Connection) -> T:
        if repeatable_read and connection.dialect.name == "postgresql":
            connection.exec_driver_sql(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
            )
        return action(UnitOfWork(connection))

    return run_db_transaction(engine, execute, retry=retry)


class UnitOfWork:
    def __init__(self, connection: Connection):
        self.connection = connection
        self.timestamp = self.clock()

    def clock(self) -> datetime:
        if self.connection.dialect.name == "postgresql":
            return utc(
                self.connection.execute(
                    sa.select(sa.func.clock_timestamp())
                ).scalar_one()
            )
        return now()

    def table(self, name: str) -> sa.Table:
        return metadata.tables[name]

    def _select(self, name: str, *, lock: bool, live: bool, filters: dict) -> Any:
        table = self.table(name)
        query = sa.select(table)
        for key, value in filters.items():
            query = query.where(table.c[key] == value)
        if live:
            if "access_state" in table.c:
                query = query.where(table.c.access_state == "active")
            if "expires_at" in table.c and name != "integrations":
                query = query.where(table.c.expires_at > self.timestamp)
        return (
            query.order_by(*table.primary_key.columns).with_for_update()
            if lock
            else query
        )

    @staticmethod
    def _normalize(row) -> dict:
        return {
            key: utc(value) if isinstance(value, datetime) else value
            for key, value in row.items()
        }

    def company_member_window(
        self, company_id: str, cursor: str | None, limit: int
    ) -> list[dict]:
        """Keep the cursor for page validation and one extra row for next_cursor."""
        members = self.table("company_memberships")
        query = self._select(
            "company_memberships",
            lock=False,
            live=True,
            filters={"company_id": company_id},
        )
        if cursor:
            query = query.where(members.c.user_id >= cursor)
        query = query.order_by(members.c.user_id).limit(limit + 1 + bool(cursor))
        return [
            self._normalize(row) for row in self.connection.execute(query).mappings()
        ]

    def active_user_names(self, user_ids: list[str]) -> dict[str, str]:
        if not user_ids:
            return {}
        users = self.table("users")
        query = self._select(
            "users", lock=False, live=True, filters={"status": "active"}
        )
        names = query.with_only_columns(users.c.id, users.c.display_name).where(
            users.c.id.in_(user_ids)
        )
        return dict(self.connection.execute(names).all())

    def personal_run_contexts(self, ids: set[str]) -> list[dict]:
        """Include inactive runs and workflows for historical ownership checks."""
        runs = self.table("workflow_runs")
        workflows = self.table("workflows")
        query = (
            sa.select(
                runs.c.id,
                runs.c.owner_id,
                runs.c.owner_company_id,
                runs.c.work_context,
                workflows.c.owner_id.label("workflow_owner"),
                workflows.c.owner_company_id.label("workflow_company"),
                workflows.c.work_context.label("workflow_context"),
            )
            .select_from(runs.join(workflows, runs.c.workflow_id == workflows.c.id))
            .where(runs.c.id.in_(ids))
        )
        return [dict(row) for row in self.connection.execute(query).mappings()]

    def assigned_reviewers(self, workflow_ids: set[str]) -> set[str]:
        if not workflow_ids:
            return set()
        columns = self.table("review_assignments").c
        query = self._select("review_assignments", lock=False, live=True, filters={})
        query = (
            query.with_only_columns(columns.reviewer_id)
            .where(
                columns.workflow_id.in_(workflow_ids), columns.reviewer_id.is_not(None)
            )
            .distinct()
        )
        return set(self.connection.execute(query).scalars())

    def revision_rows(
        self,
        *fields: str,
        live: bool = True,
        ids: list[str] | None = None,
        expires_by: datetime | None = None,
        **filters: Any,
    ) -> list[dict]:
        """수정본 목록의 유효 기간과 소유 범위를 유지하며 필요한 열만 읽는다."""
        columns = self.table("report_revisions").c
        query = self._select("report_revisions", lock=False, live=live, filters=filters)
        if fields:
            query = query.with_only_columns(*(columns[field] for field in fields))
        if ids is not None:
            if not ids:
                return []
            query = query.where(columns.id.in_(ids))
        if expires_by is not None:
            query = query.where(columns.expires_at <= expires_by)
        return [
            self._normalize(row) for row in self.connection.execute(query).mappings()
        ]

    def rows_for_revisions(
        self, name: str, *, revision_filters: dict[str, str], **filters: Any
    ) -> list[dict]:
        revisions = self._select(
            "report_revisions", lock=False, live=True, filters=revision_filters
        ).with_only_columns(self.table("report_revisions").c.id)
        query = self._select(name, lock=False, live=True, filters=filters).where(
            self.table(name).c.revision_id.in_(revisions)
        )
        return [
            self._normalize(row) for row in self.connection.execute(query).mappings()
        ]

    def report_policy_inputs(self, report_ids: list[str]) -> list[dict]:
        """모든 유효 버전의 정책 원본을 조회하되 본문과 전달 설정은 읽지 않는다."""
        if not report_ids:
            return []
        columns = self.table("report_revisions").c
        query = (
            self._select("report_revisions", lock=False, live=True, filters={})
            .with_only_columns(
                columns.id, columns.report_id, columns.source_refs, columns.model_meta
            )
            .where(columns.report_id.in_(report_ids))
        )
        return [dict(row) for row in self.connection.execute(query).mappings()]

    def latest_enabled_public_templates(self) -> list[dict]:
        table = self.table("report_templates")
        columns = table.c
        public = sa.and_(columns.owner_id.is_(None), columns.owner_company_id.is_(None))
        # 비활성 최신 버전도 이전 버전의 노출을 막는다.
        latest = (
            sa.select(
                columns.template_key, sa.func.max(columns.version).label("version")
            )
            .where(public)
            .group_by(columns.template_key)
            .subquery()
        )
        query = (
            sa.select(
                columns.id,
                columns.template_key,
                columns.version,
                columns.owner_id,
                columns.owner_company_id,
                columns.catalog_visibility,
                sa.cast(columns.schema, sa.Text).label("schema_json"),
            )
            .join(
                latest,
                sa.and_(
                    columns.template_key == latest.c.template_key,
                    columns.version == latest.c.version,
                ),
            )
            .where(public, columns.enabled.is_(True))
        )
        return [dict(row) for row in self.connection.execute(query).mappings()]

    def rows(
        self, name: str, *, lock: bool = False, live: bool = True, **filters: Any
    ) -> list[dict]:
        query = self._select(name, lock=lock, live=live, filters=filters)
        return [
            self._normalize(row) for row in self.connection.execute(query).mappings()
        ]

    def one(
        self, name: str, *, lock: bool = False, live: bool = True, **filters: Any
    ) -> dict | None:
        query = self._select(name, lock=lock, live=live, filters=filters)
        # 기존 FOR UPDATE 잠금 범위를 변경하지 않는다. 실제 PostgreSQL 경합 시험 후 제한한다.
        if lock:
            rows = self.connection.execute(query).mappings().all()
            row = rows[0] if rows else None
        else:
            row = self.connection.execute(query.limit(1)).mappings().first()
        return self._normalize(row) if row is not None else None

    def get(self, name: str, id: str, *, lock: bool = False) -> dict:
        row = self.one(name, id=id, lock=lock)
        require(
            row is not None, "RESOURCE_NOT_FOUND", 404, "조회할 수 없는 자원입니다."
        )
        return row

    def add(self, name: str, /, **values: Any) -> dict:
        table = self.table(name)
        defaults = {
            "id": uid(),
            "created_at": self.timestamp,
            "updated_at": self.timestamp,
            "expires_at": self.timestamp + timedelta(days=90),
            "access_state": "active",
        }
        data = {k: v for k, v in defaults.items() if k in table.c}
        data.update(values)
        if "owner_kind" in table.c and name in {
            "file_refs",
            "upload_reservations",
            "documents",
            "document_versions",
            "reports",
            "report_revisions",
            "jobs",
            "backup_packages",
            "schedules",
            "recordings",
            "backup_checks",
            "backup_preservation_choices",
            "deletion_tasks",
        }:
            if data.get("owner_id") is not None:
                data.setdefault("owner_kind", "user")
            elif data.get("owner_company_id") is not None:
                data.setdefault("owner_kind", "company")
        if name == "report_templates" and "definition_format" in table.c:
            kind = (
                "company"
                if data.get("owner_company_id")
                else "user"
                if data.get("owner_id")
                else "public"
            )
            data.update(owner_kind=kind, **template_fields(data["schema"]))
        if name == "schedules" and "work_context" in table.c:
            data.update(
                schedule_fields(data["settings_ref"], data.get("owner_company_id"))
            )
        self.connection.execute(table.insert().values(**data))
        return self.one(
            name,
            live=False,
            **{c.name: data[c.name] for c in table.primary_key.columns},
        )

    def change(self, name: str, /, filters: dict, **values: Any) -> None:
        table = self.table(name)
        stmt = table.update().where(*(table.c[k] == v for k, v in filters.items()))
        if "updated_at" in table.c and "updated_at" not in values:
            values["updated_at"] = self.timestamp
        if (
            name == "report_templates"
            and "definition_format" in table.c
            and "schema" in values
        ):
            values.update(template_fields(values["schema"]))
        if (
            name == "schedules"
            and "work_context" in table.c
            and "settings_ref" in values
        ):
            values.update(schedule_fields(values["settings_ref"]))
        self.connection.execute(stmt.values(**values))

    def remove(self, name: str, **filters: Any) -> None:
        table = self.table(name)
        if not filters:
            raise ValueError("삭제 범위 필수")
        self.connection.execute(
            table.delete().where(*(table.c[k] == v for k, v in filters.items()))
        )

    def lock_users(self, *users: str) -> None:
        ids = sorted({user for user in users if user})
        if ids:
            table = self.table("users")
            self.connection.execute(
                sa.select(table.c.id)
                .where(table.c.id.in_(ids))
                .order_by(table.c.id)
                .with_for_update()
            ).all()

    def bump(self, *users: str) -> None:
        table = self.table("users")
        ids = sorted({user for user in users if user})
        if not ids:
            return
        if len(ids) > 1:
            self.lock_users(*ids)
        self.connection.execute(
            table.update()
            .where(table.c.id.in_(ids))
            .values(state_version=table.c.state_version + 1)
        )

    def owner(
        self,
        name: str,
        id: str,
        actor: str,
        field: str = "owner_id",
        lock: bool = False,
    ) -> dict:
        row = self.get(name, id, lock=lock)
        require(row.get(field) == actor, "RESOURCE_NOT_FOUND", 404)
        return row
