"""Restricted row retention operations, shared by the owning modules.

Lifecycle selects and orders rows; only the owning contract mutates them.
Do not expose this maintenance capability as a user-facing CRUD endpoint.
"""

from dataclasses import dataclass

from app.core.exceptions import require
from app.platform.database.schema import MINIMUM_FIELDS, SPEC
from app.platform.database.store import UnitOfWork

MINIMUM_TABLES = frozenset(
    table
    for table, spec in SPEC.items()
    if MINIMUM_FIELDS <= spec["columns"].keys()
    and all(
        field["nullable"]
        for name, field in spec["columns"].items()
        if name not in MINIMUM_FIELDS
    )
)


@dataclass(frozen=True)
class RetentionOwner:
    owner: str
    tables: frozenset[str]

    def _require_identity(self, u: UnitOfWork, table: str, pk: dict) -> None:
        require(table in self.tables, message="소유 범위를 벗어난 보존 작업입니다.")
        keys = {column.name for column in u.table(table).primary_key.columns}
        require(
            bool(keys)
            and keys == set(pk)
            and all(value is not None for value in pk.values()),
            message="보존 작업에는 전체 기본키가 필요합니다.",
        )

    def block(self, u: UnitOfWork, table: str, pk: dict) -> None:
        self._require_identity(u, table, pk)
        require("access_state" in u.table(table).c)
        u.change(table, {**pk, "access_state": "active"}, access_state="inaccessible")

    def minimize(
        self, u: UnitOfWork, table: str, pk: dict, *, independent: bool
    ) -> None:
        self._require_identity(u, table, pk)
        require(independent and table in MINIMUM_TABLES)
        row = u.one(table, live=False, lock=True, **pk)
        require(
            row is not None and row["expires_at"] <= u.timestamp,
            message="독립 만료가 확인된 부모만 최소 관계로 보존합니다.",
        )
        values = {
            name: None for name in SPEC[table]["columns"] if name not in MINIMUM_FIELDS
        }
        u.change(table, pk, **values, access_state="purged")

    def remove(self, u: UnitOfWork, table: str, pk: dict) -> None:
        self._require_identity(u, table, pk)
        u.remove(table, **pk)
