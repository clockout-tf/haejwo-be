"""Read-only data preflight before applying the frozen ERD to an older DB.

Counts only: no row values, credentials or automatic repairs. Missing tables
or columns are reported as pending migration rather than falsely validated.
Run against a quiesced copy with a read-only account before an upgrade.
"""

import json
import sys

import sqlalchemy as sa

from app.core.config import Config
from app.platform.database.schema import metadata
from app.platform.database.store import create_engine
from scripts.check_recovery_isolation import readonly


def inspect_data(conn) -> dict:
    inspector = sa.inspect(conn)
    names = set(inspector.get_table_names())
    columns = {
        name: {c["name"] for c in inspector.get_columns(name)}
        for name in names & set(metadata.tables)
    }
    pending = {}
    violations = {}

    def count(key, query):
        n = conn.execute(query).scalar_one()
        if n:
            violations[key] = n

    def unique(table, cols, predicate=None):
        conditions = [c.is_not(None) for c in cols]
        if predicate is not None:
            conditions.append(predicate)
        groups = (
            sa.select(*cols)
            .where(*conditions)
            .group_by(*cols)
            .having(sa.func.count() > 1)
        )
        count(
            f"{table.name}.unique." + ",".join(c.name for c in cols),
            sa.select(sa.func.count()).select_from(groups.subquery()),
        )

    for name, table in metadata.tables.items():
        missing = set(table.c.keys()) - columns.get(name, set())
        if missing:
            pending[name] = sorted(missing)
            continue
        for c in table.c:
            if not c.nullable:
                count(
                    f"{name}.not_null.{c.name}",
                    sa.select(sa.func.count()).select_from(table).where(c.is_(None)),
                )
        for constraint in table.constraints:
            if isinstance(constraint, (sa.UniqueConstraint, sa.PrimaryKeyConstraint)):
                unique(table, list(constraint.columns))
            elif isinstance(constraint, sa.CheckConstraint):
                expr = str(
                    constraint.sqltext.compile(
                        dialect=conn.dialect, compile_kwargs={"literal_binds": True}
                    )
                )
                count(
                    f"{name}.check.{constraint.name}",
                    sa.select(sa.func.count())
                    .select_from(table)
                    .where(sa.text(f"NOT ({expr})")),
                )
            elif isinstance(constraint, sa.ForeignKeyConstraint):
                parent = constraint.referred_table
                if (
                    parent.name not in columns
                    or not set(parent.c.keys()) <= columns[parent.name]
                ):
                    pending.setdefault(f"{name}.fk.{constraint.name}", [parent.name])
                    continue
                local = list(constraint.columns)
                remote = [element.column for element in constraint.elements]
                alias = parent.alias("parent")
                present = sa.exists(
                    sa.select(1)
                    .select_from(alias)
                    .where(*[c == alias.c[r.name] for c, r in zip(local, remote)])
                    .correlate(table)
                )
                count(
                    f"{name}.fk.{constraint.name}",
                    sa.select(sa.func.count())
                    .select_from(table)
                    .where(*[c.is_not(None) for c in local], ~present),
                )
        for index in table.indexes:
            if index.unique:
                predicate = index.dialect_options[conn.dialect.name].get("where")
                unique(table, list(index.columns), predicate)
    return {"violations": violations, "pending_schema": pending}


def main() -> int:
    with create_engine(Config().database_url).connect() as conn:
        readonly(conn)
        result = inspect_data(conn)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 1 if result["violations"] else 0


if __name__ == "__main__":
    sys.exit(main())
