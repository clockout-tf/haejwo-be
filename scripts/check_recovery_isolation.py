"""Read-only gate for an isolated recovery DB and local object export.

A current, trusted, post-deletion database is mandatory. Without that evidence
an older backup cannot establish that a deleted record should be restored.
The check is deliberately strict: even ordinary newer edits or missing newer
records block reopening until reconciled in isolation. It never prints row
keys, content, paths or credentials, and never changes the restored data.
"""

import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

import sqlalchemy as sa

from app.platform.database.retention import MINIMUM_TABLES
from app.platform.database.schema import MINIMUM_FIELDS, metadata
from app.platform.database.store import utc


def identity(connection):
    if connection.dialect.name == "sqlite":
        filename = next(
            row[2]
            for row in connection.exec_driver_sql("PRAGMA database_list")
            if row[1] == "main"
        )
        if not filename:
            raise ValueError("Recovery requires separate persisted databases.")
        stat = Path(filename).stat()
        return "sqlite", stat.st_dev, stat.st_ino
    if connection.dialect.name == "postgresql":
        return (
            "postgresql",
            *connection.exec_driver_sql(
                "SELECT inet_server_addr()::text, inet_server_port(), "
                "current_database()"
            ).one(),
        )
    raise ValueError("Unsupported recovery database.")


def row_values(connection, table):
    for row in connection.execute(sa.select(table)).mappings():
        normalized = {
            key: utc(value) if isinstance(value, datetime) else value
            for key, value in row.items()
        }
        yield tuple(normalized[c.name] for c in table.primary_key), normalized


def expiry_violation(name, row, at):
    if name == "integrations":
        # This expiry is an access-token lifetime, not the R90 content deadline.
        return False
    if name == "sessions":
        return row["revoked_at"] is None and (
            row["expires_at"] <= at
            or row["last_activity_at"] <= at - timedelta(hours=2)
        )
    if row.get("expires_at") is None or row["expires_at"] > at:
        return False
    if name in MINIMUM_TABLES and row.get("access_state") == "purged":
        return any(
            value is not None for key, value in row.items() if key not in MINIMUM_FIELDS
        )
    return True


def check_objects(connection, directory, at):
    counts = Counter()
    if not directory.is_dir() or directory.is_symlink():
        return {"missing_object_export": 1}
    refs = metadata.tables["file_refs"]
    blobs = metadata.tables["file_blobs"]
    pending = metadata.tables["pending_object_deletions"]
    live_refs = sa.exists(
        sa.select(refs.c.id).where(
            refs.c.blob_id == blobs.c.id,
            refs.c.access_state == "active",
            refs.c.expires_at > at,
        )
    )
    expected = {}
    for row in connection.execute(sa.select(blobs).where(live_refs)).mappings():
        if row["state"] != "available":
            counts["unavailable_live_blob"] += 1
            continue
        if row["object_key"] in expected:
            counts["ambiguous_key"] += 1
        expected[row["object_key"]] = (row["size_bytes"], row["sha256"])
    if connection.execute(
        sa.select(sa.func.count())
        .select_from(refs.outerjoin(blobs))
        .where(
            refs.c.access_state == "active",
            refs.c.expires_at > at,
            blobs.c.id.is_(None),
        )
    ).scalar_one():
        counts["missing_live_blob"] += 1
    uploads = metadata.tables["upload_reservations"]
    for row in connection.execute(
        sa.select(uploads).where(
            uploads.c.status == "staged", uploads.c.expires_at > at
        )
    ).mappings():
        if row["staged_object_key"] and row["sha256"]:
            if row["staged_object_key"] in expected:
                counts["ambiguous_key"] += 1
            expected[row["staged_object_key"]] = (row["actual_bytes"], row["sha256"])
        else:
            counts["invalid_staged_reference"] += 1
    for key in connection.execute(sa.select(pending.c.object_key)).scalars():
        if key in expected:
            counts["pending_live_conflict"] += 1
    for item in directory.iterdir():
        if item.is_symlink() or not item.is_file() or item.name not in expected:
            counts["unexpected"] += 1
            continue
        size, digest = expected.pop(item.name)
        actual = sha256()
        with item.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                actual.update(chunk)
        if item.stat().st_size != size or actual.hexdigest() != digest:
            counts["content_mismatch"] += 1
    if expected:
        counts["missing"] += len(expected)
    return dict(counts)


def check_isolation(restored, current, object_dir: Path, at: datetime) -> dict:
    if identity(restored) == identity(current):
        raise ValueError(
            "The restored database must differ from the trusted reference."
        )
    findings = {}
    schema = set(metadata.tables)
    for role, connection in [("restored", restored), ("reference", current)]:
        inspector = sa.inspect(connection)
        names = set(inspector.get_table_names()) - {"alembic_version"}
        missing = len(schema - names)
        unexpected = len(names - schema)
        columns = sum(
            set(c["name"] for c in inspector.get_columns(name))
            != set(metadata.tables[name].c.keys())
            for name in schema & names
        )
        if missing or unexpected or columns:
            findings[f"{role}_schema"] = dict(
                missing_tables=missing,
                unexpected_tables=unexpected,
                different_columns=columns,
            )
    if findings:
        return {"safe_to_reopen": False, "findings": findings}
    for name, table in metadata.tables.items():
        # Only one table is held in memory at a time. This is an offline check,
        # not a request-path query. Both copies must be quiesced for comparison.
        reference = dict(row_values(current, table))
        counts = Counter()
        for key, row in row_values(restored, table):
            baseline = reference.pop(key, None)
            if baseline is None:
                counts["restored_only"] += 1
            elif row != baseline:
                counts["changed"] += 1
            if expiry_violation(name, row, at):
                counts["expired"] += 1
        if reference:
            counts["reference_only"] += len(reference)
        if counts:
            findings[name] = dict(counts)
    objects = check_objects(restored, object_dir, at)
    if objects:
        findings["objects"] = objects
    return {"safe_to_reopen": not findings, "findings": findings}


def readonly(connection):
    if connection.dialect.name == "postgresql":
        connection.exec_driver_sql(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        )
    elif connection.dialect.name == "sqlite":
        connection.exec_driver_sql("PRAGMA query_only=ON")
    else:
        raise ValueError("Unsupported recovery database.")


def main():
    # Use credentials supplied by the operator, never a default product DB.
    try:
        urls = [
            os.environ[name]
            for name in ("HAEJWO_RESTORED_DATABASE_URL", "HAEJWO_TRUSTED_DATABASE_URL")
        ]
        directory = Path(os.environ["HAEJWO_RESTORED_OBJECT_DIR"])
        # Refuse to create a missing SQLite file before opening a connection.
        for url in urls:
            parsed = sa.engine.make_url(url)
            if parsed.get_backend_name() == "sqlite" and (
                not parsed.database or not Path(parsed.database).is_file()
            ):
                raise ValueError("SQLite copy must already exist.")
        restored, current = (
            sa.create_engine(url, poolclass=sa.pool.NullPool) for url in urls
        )
        with restored.connect() as r, current.connect() as c:
            readonly(r)
            readonly(c)
            result = check_isolation(r, c, directory, datetime.now(timezone.utc))
        print(
            json.dumps(
                {
                    **result,
                    "scope": "isolated_db_and_local_object_export_only",
                    "production_reopen_approved": False,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 0 if result["safe_to_reopen"] else 1
    except Exception as exc:
        # Exception messages from a DB driver may contain connection details or
        # data. Only a type is safe to include in the evidence output.
        print(json.dumps({"safe_to_reopen": False, "error_type": type(exc).__name__}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
