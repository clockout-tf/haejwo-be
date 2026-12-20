import hashlib
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Iterator, Protocol
from uuid import UUID

import sqlalchemy as sa

from app.core.contracts import dto
from app.core.exceptions import AppError, require
from app.platform.database.store import UnitOfWork, uid

if TYPE_CHECKING:
    from app.bootstrap import Runtime

MAX_FILE = 50_000_000
MAX_QUOTA = 2 * 1024**3
MANAGED_PREFIX = "haejwo-"
ORPHAN_GRACE = timedelta(hours=24)


def object_key() -> str:
    return MANAGED_PREFIX + uid()


def managed_object(key: str) -> bool:
    if not key.startswith(MANAGED_PREFIX):
        return False
    try:
        value = key.removeprefix(MANAGED_PREFIX)
        return str(UUID(value)) == value
    except ValueError:
        return False


def service_logical_usage(
    u: UnitOfWork, owner_ids: set[str] | None = None, *, as_of: datetime | None = None
) -> dict[str, int]:
    """조회 시점에 유효한 참조와 업로드 예약의 논리 저장량을 집계한다."""
    as_of = as_of or u.timestamp
    refs = u.table("file_refs")
    blobs = u.table("file_blobs")
    users = u.table("users")
    ref_query = (
        sa.select(sa.func.coalesce(sa.func.sum(blobs.c.size_bytes), 0))
        .select_from(
            refs.join(blobs, refs.c.blob_id == blobs.c.id).join(
                users, users.c.id == refs.c.owner_id
            )
        )
        .where(
            refs.c.access_state == "active",
            refs.c.expires_at > as_of,
            blobs.c.state == "available",
            users.c.status == "active",
        )
    )
    reservations = u.table("upload_reservations")
    reservation_query = sa.select(
        sa.func.coalesce(sa.func.sum(reservations.c.declared_bytes), 0)
    ).where(
        reservations.c.owner_company_id.is_(None),
        reservations.c.status.in_(["reserved", "staged"]),
        reservations.c.expires_at > as_of,
    )
    if owner_ids is not None:
        if not owner_ids:
            return {"used_bytes": 0, "reserved_bytes": 0}
        ref_query = ref_query.where(refs.c.owner_id.in_(owner_ids))
        reservation_query = reservation_query.where(
            reservations.c.owner_id.in_(owner_ids)
        )
    return {
        "used_bytes": int(u.connection.execute(ref_query).scalar_one()),
        "reserved_bytes": int(u.connection.execute(reservation_query).scalar_one()),
    }


def lock_object(u: UnitOfWork, key: str, *, wait: bool = True) -> bool:
    """Protect writes and orphan reconciliation with the same PG lock."""
    if u.connection.dialect.name != "postgresql":
        return True
    number = int.from_bytes(
        hashlib.sha256(key.encode()).digest()[:8], "big", signed=True
    )
    if wait:
        u.connection.execute(sa.select(sa.func.pg_advisory_xact_lock(number)))
        return True
    return bool(
        u.connection.execute(
            sa.select(sa.func.pg_try_advisory_xact_lock(number))
        ).scalar_one()
    )


class ObjectStorage(Protocol):
    def put(self, key: str, data: bytes) -> None: ...

    def put_if_absent(self, key: str, data: bytes) -> bool: ...

    def read(self, key: str) -> bytes: ...

    def read_if_exists(self, key: str) -> bytes | None: ...

    def delete(self, key: str) -> None: ...
    def old_objects(self, cutoff: datetime) -> Iterator[str]: ...

    def physical_usage(self) -> int | None: ...


class LocalStorage:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        path = PurePosixPath(key)
        template_asset_key = (
            len(path.parts) == 5
            and path.parts[:2] == ("system", "templates")
            and bool(path.parts[2])
            and path.parts[3].startswith("v")
            and path.parts[3][1:].isdigit()
            and path.parts[4] in {"template.md", "template.docx", "source.pdf"}
        )
        flat_key = "/" not in key and ".." not in key
        require(
            bool(key)
            and not path.is_absolute()
            and "\\" not in key
            and all(part not in {"", ".", ".."} for part in path.parts),
            "INVALID_STATE",
        )
        require(template_asset_key or flat_key, "INVALID_STATE")
        root = self.root.resolve()
        target = root.joinpath(*path.parts).resolve()
        require(root in target.parents, "INVALID_STATE")
        return target

    def put(self, key: str, data: bytes) -> None:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path(object_key())
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        os.replace(tmp, target)

    def put_if_absent(self, key: str, data: bytes) -> bool:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path(object_key())
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        try:
            os.link(tmp, target)
        except FileExistsError:
            return False
        finally:
            tmp.unlink(missing_ok=True)
        return True

    def read(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def read_if_exists(self, key: str) -> bytes | None:
        path = self._path(key)
        return self.read(key) if path.is_file() else None

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def old_objects(self, cutoff: datetime) -> Iterator[str]:
        for path in self.root.iterdir():
            if managed_object(path.name) and path.is_file() and not path.is_symlink():
                if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) <= cutoff:
                    yield path.name

    def physical_usage(self) -> int | None:
        return None


def _storage_read_error(*, retryable: bool) -> AppError:
    return AppError(
        "INTEGRATION_UNAVAILABLE",
        503,
        "파일 저장소에 접근할 수 없습니다.",
        stage="storage",
        origin="external_service",
        owner="backend",
        external_result="confirmed_failure",
        retryable=retryable,
    )


class S3Storage:
    def __init__(self, bucket: str, key_id: str, region: str):
        import boto3

        self.client = boto3.client("s3", region_name=region)
        self.bucket = bucket
        self.key_id = key_id

    def put(self, key: str, data: bytes) -> None:
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=self.key_id,
        )

    def put_if_absent(self, key: str, data: bytes) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ServerSideEncryption="aws:kms",
                SSEKMSKeyId=self.key_id,
                IfNoneMatch="*",
            )
        except ClientError as error:
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = error.response.get("Error", {}).get("Code")
            if status in {409, 412} or code in {
                "ConditionalRequestConflict",
                "PreconditionFailed",
            }:
                return False
            raise
        return True

    def read(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def read_if_exists(self, key: str) -> bytes | None:
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            HTTPClientError,
            IncompleteReadError,
        )
        from botocore.exceptions import ConnectionError as BotocoreConnectionError

        try:
            return self.read(key)
        except ClientError as error:
            response = error.response
            code = response.get("Error", {}).get("Code")
            if code in {"NoSuchKey", "NotFound", "404"}:
                return None
            status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            retryable = (
                status in {408, 429}
                or (status is not None and status >= 500)
                or code
                in {
                    "RequestTimeout",
                    "RequestTimeoutException",
                    "SlowDown",
                    "Throttling",
                    "ThrottlingException",
                    "InternalError",
                    "ServiceUnavailable",
                }
            )
            raise _storage_read_error(retryable=retryable) from None
        except BotocoreConnectionError, HTTPClientError, IncompleteReadError:
            raise _storage_read_error(retryable=True) from None
        except BotoCoreError:
            raise _storage_read_error(retryable=False) from None

    def delete(self, key: str) -> None:
        # A plain DELETE in a versioned or suspended bucket can leave all
        # previous bytes behind. Enumerate before deleting so pagination does
        # not race our own removals; never delete another matching prefix.
        pages = self.client.get_paginator("list_object_versions").paginate(
            Bucket=self.bucket, Prefix=key
        )
        versions = {
            item["VersionId"]
            for page in pages
            for group in ("Versions", "DeleteMarkers")
            for item in page.get(group, [])
            if item["Key"] == key
        }
        for version_id in sorted(versions):
            self.client.delete_object(Bucket=self.bucket, Key=key, VersionId=version_id)

    def old_objects(self, cutoff: datetime) -> Iterator[str]:
        # Include keys hidden behind a delete marker and all older versions.
        # A recently changed key is ineligible even if some versions are old.
        pages = self.client.get_paginator("list_object_versions").paginate(
            Bucket=self.bucket, Prefix=MANAGED_PREFIX
        )
        newest: dict[str, datetime] = {}
        for page in pages:
            for group in ("Versions", "DeleteMarkers"):
                for item in page.get(group, []):
                    key, modified = item["Key"], item["LastModified"]
                    if managed_object(key) and (
                        key not in newest or modified > newest[key]
                    ):
                        newest[key] = modified
        yield from (key for key, modified in newest.items() if modified <= cutoff)

    def physical_usage(self) -> int | None:
        """Return stored bytes across current and noncurrent S3 object versions."""
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return sum(
                int(version["Size"])
                for page in self.client.get_paginator("list_object_versions").paginate(
                    Bucket=self.bucket
                )
                for version in page.get("Versions", [])
            )
        except BotoCoreError, ClientError:
            return None


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def usage(u: UnitOfWork, actor: str) -> dict:
    u.get("users", actor, lock=True)
    return u.one("storage_usage", owner_id=actor, lock=True) or u.add(
        "storage_usage", owner_id=actor, used_bytes=0, reserved_bytes=0
    )


def initialize_company_usage(u: UnitOfWork, company_id: str) -> None:
    u.add(
        "company_storage_usage", company_id=company_id, used_bytes=0, reserved_bytes=0
    )


def _quota_scope(u: UnitOfWork, actor: str | None, company_id: str | None) -> tuple:
    if company_id is None:
        return "storage_usage", {"owner_id": actor}, MAX_QUOTA, usage(u, actor)
    company = u.get("companies", company_id, lock=True)
    key = {"company_id": company_id}
    return (
        "company_storage_usage",
        key,
        company["quota_bytes"],
        u.one("company_storage_usage", lock=True, **key),
    )


def _pc_result_company_scope(u: UnitOfWork, actor: str, command_id: str) -> str | None:
    command = u.owner("pc_commands", command_id, actor)
    require(
        command["status"] == "claimed" and command["action"] == "read", "INVALID_STATE"
    )
    job = u.get("jobs", command["job_id"])
    company_id = job.get("owner_company_id")
    if company_id is None:
        return None
    require(
        job["kind"] == "pc_command"
        and job["input_ref"].get("automatic_input_collection"),
        "RESOURCE_NOT_FOUND",
        404,
    )
    from app.modules.workflow import run_access

    run = run_access(u, job["run_id"], actor, True)
    require(
        run["owner_company_id"] == company_id
        and run["generation_input_snapshot"] is None
        and run["status"] in {"collecting", "blocked"},
        "RESOURCE_NOT_FOUND",
        404,
    )
    source = u.owner("sources", command["source_id"], actor, "user_id")
    require(
        source["kind"] == "pc"
        and source["purpose"] == "input"
        and source["status"] == "active"
        and source["device_id"] == command["device_id"],
        "PC_PERMISSION_REVOKED",
    )
    return company_id


def reserve(
    u: UnitOfWork,
    actor: str,
    body: dict,
    command_key: str,
) -> dict:
    owner = body.get("owner")
    purpose = body["purpose"]
    company_id = None
    if purpose == "template_registration":
        allowed = owner and (
            owner.get("kind") == "company"
            or owner == {"kind": "user", "user_id": actor}
        )
        require(allowed, "RESOURCE_NOT_FOUND", 404)
        if owner["kind"] == "company":
            from app.modules.auth import authorize_company

            company_id = owner["company_id"]
            authorize_company(u, company_id, actor, admin=True, write=True)
        require(
            body["media_type"]
            in {
                "application/pdf",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            },
            "INVALID_CONTENT",
            422,
        )
    elif purpose == "company_library" or (
        purpose == "backup" and owner and owner["kind"] == "company"
    ):
        from app.modules.auth import companies

        require(owner and owner["kind"] == "company", "RESOURCE_NOT_FOUND", 404)
        company_id = owner["company_id"]
        companies.authorize(u, company_id, actor, admin=True, write=True)
    elif purpose == "backup" and owner is not None:
        require(
            owner == {"kind": "user", "user_id": actor},
            "RESOURCE_NOT_FOUND",
            404,
        )
    elif purpose == "pc_result":
        company_id = _pc_result_company_scope(u, actor, body.get("target_id"))
    elif purpose != "input":
        require(
            owner is None and purpose == "backup",
            "INVALID_STATE",
        )
    size = body["size_bytes"]
    require(0 < size <= MAX_FILE, "FILE_SIZE_LIMIT", 413)
    if body["purpose"] == "input":
        from app.modules.workflow import run_access

        run = run_access(u, body.get("run_id"), actor, True)
        company_id = run["owner_company_id"]
        item = u.get("input_items", body.get("input_id"))
        if company_id:
            require(
                not (
                    run["status"] == "blocked"
                    and run["blocked_stage"] == "assignee_unavailable"
                ),
                "INVALID_STATE",
            )
        require(
            item["run_id"] == run["id"] and item["status"] in {"selected", "failed"},
            "INVALID_STATE",
        )
        if company_id:
            require(
                owner == {"kind": "company", "company_id": company_id}
                and item["source_kind"] == "direct"
                and item["ownership_company_id"] == company_id
                and run["status"] in {"collecting", "blocked"}
                and run["generation_input_snapshot"] is None,
                "RESOURCE_NOT_FOUND",
                404,
            )
        else:
            require(owner is None, "INVALID_STATE")
    elif body["purpose"] == "pc_result":
        c = u.owner("pc_commands", body.get("target_id"), actor)
        require(c["status"] == "claimed" and c["action"] == "read", "INVALID_STATE")
    ledger, key, quota, used = _quota_scope(u, actor, company_id)
    require(
        used["used_bytes"] + used["reserved_bytes"] + size <= quota,
        "STORAGE_QUOTA_EXCEEDED",
        413,
    )
    u.change(ledger, key, reserved_bytes=used["reserved_bytes"] + size)
    values = {k: v for k, v in body.items() if k not in {"size_bytes", "owner"}}
    return u.add(
        "upload_reservations",
        owner_id=actor if company_id is None else None,
        owner_company_id=company_id,
        owner_kind="company" if company_id else "user",
        actor_user_id=actor if company_id else None,
        upload_key=command_key,
        declared_bytes=size,
        status="reserved",
        expires_at=u.timestamp + timedelta(hours=1),
        **values,
    )


def upload_dto(row: dict) -> dict:
    return dto(
        "Upload",
        row,
        reserved_bytes=row["declared_bytes"]
        if row["status"] in {"reserved", "staged"}
        else 0,
        **(
            {"owner": {"kind": "company", "company_id": row["owner_company_id"]}}
            if row["owner_company_id"]
            else {}
        ),
    )


@dataclass(frozen=True)
class PreparedObject:
    key: str
    digest: str
    size: int
    created_at: datetime


def prepare_object(storage: ObjectStorage, data: bytes) -> PreparedObject:
    prepared = PreparedObject(
        object_key(), sha(data), len(data), datetime.now(timezone.utc)
    )
    storage.put(prepared.key, data)
    return prepared


def validate_prepared(u: UnitOfWork, prepared: PreparedObject, data: bytes) -> None:
    require(
        prepared.size == len(data) and prepared.digest == sha(data),
        "INVALID_CONTENT",
        422,
    )
    require(prepared.created_at + ORPHAN_GRACE > u.timestamp)
    lock_object(u, prepared.key)
    require(not u.one("pending_object_deletions", object_key=prepared.key))


def validate_stage(
    u: UnitOfWork, actor: str, upload_id: str, data: bytes, *, lock: bool = False
) -> dict:
    row = upload_reservation(u, upload_id, actor, lock=lock)
    require(row["status"] in {"reserved", "staged"})
    require(
        len(data) == row["declared_bytes"] and len(data) <= MAX_FILE,
        "INVALID_CONTENT",
        422,
    )
    require(not row["sha256"] or row["sha256"] == sha(data), "INVALID_CONTENT", 422)
    return row


def stage(
    u: UnitOfWork,
    actor: str,
    upload_id: str,
    data: bytes,
    storage: ObjectStorage,
    *,
    prepared: PreparedObject | None = None,
) -> dict:
    row = validate_stage(u, actor, upload_id, data, lock=True)
    prepared = prepared or prepare_object(storage, data)
    validate_prepared(u, prepared, data)
    if row["staged_object_key"] and row["staged_object_key"] != prepared.key:
        queue_object_deletion(u, row["staged_object_key"])
    u.change(
        "upload_reservations",
        {"id": upload_id},
        status="staged",
        actual_bytes=prepared.size,
        sha256=prepared.digest,
        staged_object_key=prepared.key,
    )
    return upload_dto(u.get("upload_reservations", upload_id))


def settle_reservation(
    u: UnitOfWork,
    reservation: dict,
    status: str,
    *,
    ref_id: str | None = None,
    added_bytes: int = 0,
) -> bool:
    """용량 반환/확정을 한 번만 수행한다. 사용량과 상태는 같은 TX에 저장한다."""
    owner = reservation["owner_id"]
    company_id = reservation["owner_company_id"]
    ledger, key, _, used = _quota_scope(u, owner, company_id)
    current = u.one("upload_reservations", id=reservation["id"], lock=True, live=False)
    require(
        current is not None
        and current["owner_id"] == owner
        and current["owner_company_id"] == company_id
    )
    if current["status"] == status:
        require(status != "committed" or current["committed_file_ref_id"] == ref_id)
        return False
    require(current["status"] in {"reserved", "staged"})
    require(status in {"committed", "released", "expired"})
    if status == "committed":
        require(
            current["status"] == "staged"
            and ref_id
            and current["expires_at"] > u.timestamp
        )
    elif status == "expired":
        require(current["expires_at"] <= u.timestamp)
    reserved = used["reserved_bytes"] - current["declared_bytes"]
    require(reserved >= 0)
    u.change(
        ledger,
        key,
        used_bytes=used["used_bytes"] + added_bytes,
        reserved_bytes=reserved,
    )
    changes = {"status": status}
    if ref_id:
        changes["committed_file_ref_id"] = ref_id
    u.change("upload_reservations", {"id": current["id"]}, **changes)
    return True


def release_company_actor_reservations(
    u: UnitOfWork, company_id: str, actor: str
) -> None:
    reservations = u.rows(
        "upload_reservations",
        owner_company_id=company_id,
        actor_user_id=actor,
        live=False,
        lock=True,
    )
    for reservation in reservations:
        if reservation["status"] not in {"reserved", "staged"}:
            continue
        settle_reservation(u, reservation, "released")
        if key := reservation["staged_object_key"]:
            queue_object_deletion(u, key)
            u.change(
                "upload_reservations", {"id": reservation["id"]}, staged_object_key=None
            )


def release_related_reservations(u: UnitOfWork, column: str, target_id: str) -> None:
    """Return capacity and queue bytes before an input/run loses its FK."""
    require(column in {"run_id", "input_id"})
    for row in u.rows("upload_reservations", live=False, **{column: target_id}):
        if row["status"] not in {"reserved", "staged"}:
            continue
        settle_reservation(u, row, "released")
        if row["staged_object_key"]:
            queue_object_deletion(u, row["staged_object_key"])
            u.change("upload_reservations", {"id": row["id"]}, staged_object_key=None)


def queue_object_deletion(u: UnitOfWork, key: str) -> None:
    """논리 삭제와 같은 TX에서 물리 삭제를 예약한다."""
    if not u.one("pending_object_deletions", object_key=key):
        u.add("pending_object_deletions", object_key=key)


def clear_staged_object(
    u: UnitOfWork, storage: ObjectStorage, reservation: dict
) -> None:
    current = u.one("upload_reservations", id=reservation["id"], lock=True, live=False)
    if (
        current
        and current["status"] in {"committed", "released", "expired"}
        and current["staged_object_key"]
    ):
        queue_object_deletion(u, current["staged_object_key"])
        u.change("upload_reservations", {"id": current["id"]}, staged_object_key=None)


def release_staged_uploads(
    u: UnitOfWork, storage: ObjectStorage, uploads: Iterable[dict]
) -> None:
    """Release only the unchanged staged uploads previously authorized by the caller."""
    locked = [
        (upload, u.one("upload_reservations", id=upload["id"], lock=True, live=False))
        for upload in sorted(uploads, key=lambda row: row["id"])
    ]
    for upload, current in locked:
        if (
            current
            and current["status"] == "staged"
            and current["staged_object_key"] == upload["staged_object_key"]
            and current["sha256"] == upload["sha256"]
        ):
            settle_reservation(u, current, "released")
            clear_staged_object(u, storage, current)


def purge_staged_objects(runtime: "Runtime", keys: set[str] | None = None) -> bool:
    import logging

    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        pending = [
            r["object_key"]
            for r in u.rows("pending_object_deletions")
            if keys is None or r["object_key"] in keys
        ]
    completed = True
    for key in pending:
        try:
            runtime.storage.delete(key)
        except Exception:
            completed = False
            logging.getLogger("haejwo").warning("staged object purge pending")
            continue
        with runtime.engine.begin() as conn:
            UnitOfWork(conn).remove("pending_object_deletions", object_key=key)
    return completed


def queue_orphan_objects(runtime: "Runtime") -> None:
    """Recover bytes left by a failed put/DB commit or crashed worker.

    Only application-managed keys in a dedicated store are eligible. Legacy
    bare UUIDs are not guessed to be ours. A live writer and this scan share
    a transaction-scoped advisory lock; recent objects are never collected.
    """
    import logging
    from time import monotonic

    if (
        not runtime.config.use_test_adapters
        and monotonic() - getattr(runtime, "_orphan_scan_at", -10000) < 3600
    ):
        return
    try:
        cutoff = datetime.now(timezone.utc) - ORPHAN_GRACE
        for key in runtime.storage.old_objects(cutoff):
            with runtime.engine.begin() as conn:
                if conn.dialect.name == "sqlite":
                    # SQLite exists only in the test environment. Serialize
                    # the check with its writer before inspecting references.
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
                u = UnitOfWork(conn)
                if not lock_object(u, key, wait=False):
                    continue
                if u.one("file_blobs", object_key=key, live=False):
                    continue
                if u.one("upload_reservations", staged_object_key=key, live=False):
                    continue
                queue_object_deletion(u, key)
        runtime._orphan_scan_at = monotonic()
    except Exception:
        logging.getLogger("haejwo").warning("orphan object scan pending")


def create_ref(
    u: UnitOfWork,
    storage: ObjectStorage,
    actor: str,
    kind: str,
    resource_id: str,
    filename: str,
    media_type: str,
    data: bytes,
    *,
    reservation: dict | None = None,
    prepared: PreparedObject | None = None,
    company_id: str | None = None,
    expires_at: datetime | None = None,
) -> dict:
    ledger, key, quota, used = _quota_scope(u, actor, company_id)
    if reservation:
        reservation = upload_reservation(u, reservation["id"], actor, lock=True)
        require(
            reservation["owner_company_id"] == company_id
            and reservation["status"] == "staged"
        )
    reserved = reservation["declared_bytes"] if reservation else 0
    require(
        used["used_bytes"] + used["reserved_bytes"] - reserved + len(data) <= quota,
        "STORAGE_QUOTA_EXCEEDED",
        413,
    )
    digest = sha(data)
    # A row lock cannot serialize an absent digest across distinct owners.
    lock_object(u, f"blob:{digest}:{len(data)}")
    blob = u.one("file_blobs", sha256=digest, size_bytes=len(data), lock=True)
    if prepared is not None:
        validate_prepared(u, prepared, data)
    if not blob or blob["state"] == "purged":
        if prepared is None:
            prepared = prepare_object(storage, data)
            validate_prepared(u, prepared, data)
        if not blob:
            blob = u.add(
                "file_blobs",
                sha256=digest,
                size_bytes=len(data),
                object_key=prepared.key,
                state="available",
            )
        else:
            u.change(
                "file_blobs",
                {"id": blob["id"]},
                object_key=prepared.key,
                state="available",
            )
            blob = u.get("file_blobs", blob["id"])
    elif prepared is not None and prepared.key != blob["object_key"]:
        queue_object_deletion(u, prepared.key)
    require(blob["state"] == "available")
    ref = u.add(
        "file_refs",
        blob_id=blob["id"],
        owner_id=actor if company_id is None else None,
        owner_kind="company" if company_id else "user",
        owner_company_id=company_id,
        created_by=actor if company_id else None,
        kind=kind,
        resource_id=resource_id,
        filename=filename,
        media_type=media_type,
        **({"expires_at": expires_at} if expires_at else {}),
    )
    if reservation:
        settle_reservation(
            u, reservation, "committed", ref_id=ref["id"], added_bytes=len(data)
        )
    else:
        u.change(
            ledger,
            key,
            used_bytes=used["used_bytes"] + len(data),
        )
    return ref


def _require_template_owner(ref: dict, actor: str) -> None:
    require(
        ref["kind"] != "report_template"
        or ref["owner_id"] == actor
        or ref["owner_company_id"] is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )


def _authorize_source_classification(u: UnitOfWork, actor: str, ref: dict) -> None:
    if ref["kind"] == "source":
        version = u.one(
            "document_versions", id=ref["resource_id"], file_ref_id=ref["id"]
        )
        require(version is not None, "RESOURCE_NOT_FOUND", 404)
        resource_type, resource_id = "document", version["document_id"]
    elif ref["kind"] == "audio":
        resource_type, resource_id = "recording", ref["resource_id"]
    elif ref["kind"] == "chunk":
        chunk = u.one("audio_chunks", file_ref_id=ref["id"])
        require(chunk is not None, "RESOURCE_NOT_FOUND", 404)
        resource_type, resource_id = "recording", chunk["recording_id"]
    else:
        return
    from app.modules.classification import authorize_resource_access

    authorize_resource_access(u, actor, resource_type, resource_id, capability="read")


def _has_recipient_grant(
    u: UnitOfWork, actor: str, ref_id: str, required_role: str | None
) -> bool:
    """회사 수신자별 PDF는 발송 시 해당 파일에 부여한 권한만 인정한다."""
    from app.platform.database.store import utc

    grants = u.rows(
        "resource_grants", resource_kind="file_ref", resource_id=ref_id, user_id=actor
    )
    return any(
        grant["role"].startswith("recipient:")
        and (required_role is None or grant["role"] == required_role)
        and grant["revoked_at"] is None
        and utc(grant["valid_until"]) > u.timestamp
        for grant in grants
    )


def file_access(
    u: UnitOfWork,
    actor: str,
    ref_id: str,
    *,
    required_role: str | None = None,
    allow_pc_output: bool = False,
) -> dict:
    ref = u.get("file_refs", ref_id)
    _require_template_owner(ref, actor)
    require(
        u.get("file_blobs", ref["blob_id"])["state"] == "available",
        "RESOURCE_NOT_FOUND",
        404,
    )
    if ref["owner_company_id"]:
        from app.modules.auth import authorize_company
        from app.platform.storage.company_grants import readable

        company_id = ref["owner_company_id"]
        _, member = authorize_company(u, company_id, actor)
        if ref["kind"] == "recipient_pdf" and _has_recipient_grant(
            u, actor, ref_id, required_role
        ):
            return ref
        require(required_role is None, "RESOURCE_NOT_FOUND", 404)
        if member["is_admin"]:
            _authorize_source_classification(u, actor, ref)
            return ref
        if allow_pc_output and ref["kind"] in {
            "backup_json",
            "backup_manifest",
            "report_pdf",
        }:
            from app.modules.workflow.pc import claimed_storage_file

            if claimed_storage_file(u, actor, ref):
                return ref
        require(
            ref["kind"] not in {"backup_json", "backup_manifest"},
            "RESOURCE_NOT_FOUND",
            404,
        )
        if ref["kind"] in {"report_pdf", "recipient_pdf"}:
            require(
                _company_report_pdf_access(u, ref, actor), "RESOURCE_NOT_FOUND", 404
            )
            return ref
        if ref["kind"] in {"chunk", "audio"}:
            require(_company_audio_access(u, ref, actor), "RESOURCE_NOT_FOUND", 404)
            _authorize_source_classification(u, actor, ref)
            return ref
        version = u.one(
            "document_versions",
            id=ref["resource_id"],
            owner_company_id=company_id,
            file_ref_id=ref["id"],
        )
        require(
            version
            and (
                readable(u, company_id, "document", version["document_id"], actor)
                or _company_direct_source_access(u, company_id, version["id"], actor)
            ),
            "RESOURCE_NOT_FOUND",
            404,
        )
        _authorize_source_classification(u, actor, ref)
        return ref
    require(
        u.one("users", id=ref["owner_id"], status="active"), "RESOURCE_NOT_FOUND", 404
    )
    if ref["owner_id"] != actor or required_role is not None:
        grants = u.rows(
            "resource_grants",
            resource_kind="file_ref",
            resource_id=ref_id,
            user_id=actor,
        )
        from app.platform.database.store import utc

        def valid(grant):
            role = grant["role"]
            if (
                grant["revoked_at"] is not None
                or utc(grant["valid_until"]) <= u.timestamp
            ):
                return False
            if required_role is not None and role != required_role:
                return False
            if role.startswith("review:"):
                return bool(
                    u.one(
                        "review_assignments",
                        workflow_id=role.split(":", 1)[1],
                        reviewer_id=actor,
                    )
                )
            return True

        require(any(valid(g) for g in grants), "RESOURCE_NOT_FOUND", 404)
    _authorize_source_classification(u, actor, ref)
    return ref


def _company_audio_access(u: UnitOfWork, ref: dict, actor: str) -> bool:
    company_id = ref["owner_company_id"]
    if ref["kind"] == "chunk":
        chunk = u.one(
            "audio_chunks",
            id=ref["resource_id"],
            file_ref_id=ref["id"],
            ownership_company_id=company_id,
        )
        recording = (
            u.one("recordings", id=chunk["recording_id"], owner_company_id=company_id)
            if chunk
            else None
        )
    else:
        recording = u.one(
            "recordings",
            id=ref["resource_id"],
            file_ref_id=ref["id"],
            owner_company_id=company_id,
        )
    return bool(
        recording
        and u.one(
            "workflow_runs",
            id=recording["run_id"],
            owner_company_id=company_id,
            assignee_user_id=actor,
        )
    )


def _company_direct_source_access(
    u: UnitOfWork, company_id: str, version_id: str, actor: str
) -> bool:
    from app.modules.workflow import run_access

    for item in u.rows(
        "input_items",
        document_version_id=version_id,
        ownership_company_id=company_id,
        status="valid",
    ):
        if item["source_kind"] not in {"direct", "drive", "pc"}:
            continue
        try:
            run = run_access(u, item["run_id"], actor, write=True)
        except AppError as error:
            if error.status in {403, 404}:
                continue
            raise
        if run["owner_company_id"] == company_id:
            return True
    return False


def _company_report_pdf_access(u: UnitOfWork, ref: dict, actor: str) -> bool:
    output = u.one("report_outputs", id=ref["resource_id"], file_ref_id=ref["id"])
    if not output:
        return False
    revision = u.one(
        "report_revisions",
        id=output["revision_id"],
        owner_company_id=ref["owner_company_id"],
    )
    if not revision:
        return False
    workflow = u.one(
        "workflows",
        id=revision["workflow_id"],
        owner_company_id=ref["owner_company_id"],
    )
    if workflow and workflow["assignee_user_id"] == actor:
        return True
    if not u.one(
        "review_assignments", workflow_id=revision["workflow_id"], reviewer_id=actor
    ):
        return False
    return any(
        review["status"] in {"pending", "approved", "rejected"}
        and u.one(
            "review_request_outputs",
            review_request_id=review["id"],
            output_id=output["id"],
        )
        for review in u.rows(
            "review_requests", revision_id=revision["id"], reviewer_id=actor
        )
    )


def owned_file_ref(u: UnitOfWork, ref_id: str, owner_id: str) -> dict:
    """소유자만 허용하는 파일 참조 조회를 수행한다."""
    return u.owner("file_refs", ref_id, owner_id)


def upload_reservation(
    u: UnitOfWork, upload_id: str, owner_id: str, *, lock: bool = False
) -> dict:
    """현재 개인 소유자 또는 회사 예약 요청자의 최근 역할을 다시 확인한다."""
    row = u.get("upload_reservations", upload_id)
    if company_id := row["owner_company_id"]:
        from app.modules.auth import companies

        require(row["actor_user_id"] == owner_id, "RESOURCE_NOT_FOUND", 404)
        if row["purpose"] == "input":
            from app.modules.workflow import run_access

            run = run_access(u, row["run_id"], owner_id, True)
            require(run["owner_company_id"] == company_id, "RESOURCE_NOT_FOUND", 404)
        elif row["purpose"] == "pc_result":
            require(
                _pc_result_company_scope(u, owner_id, row["target_id"]) == company_id,
                "RESOURCE_NOT_FOUND",
                404,
            )
        else:
            companies.authorize(u, company_id, owner_id, admin=True, write=lock)
    else:
        require(row["owner_id"] == owner_id, "RESOURCE_NOT_FOUND", 404)
    return u.get("upload_reservations", upload_id, lock=True) if lock else row


def upload_reservation_for_owner(
    u: UnitOfWork,
    upload_id: str,
    owner_id: str,
    *,
    live: bool = True,
    lock: bool = False,
) -> dict | None:
    """소유자 조건을 적용한 업로드 예약 조회를 수행한다."""
    return u.one(
        "upload_reservations",
        id=upload_id,
        owner_id=owner_id,
        live=live,
        lock=lock,
    )


def blob_for_ref(u: UnitOfWork, ref: dict) -> dict | None:
    """파일 참조가 가리키는 blob 메타데이터를 storage 모듈에서 조회한다."""
    return u.get("file_blobs", ref["blob_id"]) if ref else None


def file_ref_by_id(u: UnitOfWork, ref_id: str) -> dict:
    """파일 참조 원본 행을 조회한다."""
    return u.get("file_refs", ref_id)


def file_ref_record(u: UnitOfWork, ref_id: str, *, live: bool = False) -> dict | None:
    """삭제 영향 확장용 파일 참조 행을 반환한다."""
    return u.one("file_refs", id=ref_id, live=live)


def source_ref_is_available(u: UnitOfWork, ref_id: str | None, actor: str) -> bool:
    ref = u.one("file_refs", id=ref_id, owner_id=actor, kind="source")
    return bool(ref and u.one("file_blobs", id=ref["blob_id"], state="available"))


def grants_for_resource(
    u: UnitOfWork,
    resource_kind: str,
    resource_id: str,
    *,
    live: bool = False,
) -> list[dict]:
    """파일 자원 접근 권한 행을 반환한다."""
    return u.rows(
        "resource_grants",
        resource_kind=resource_kind,
        resource_id=resource_id,
        live=live,
    )


def review_file_grants_for_user(
    u: UnitOfWork, user_id: str, workflow_id: str
) -> list[dict]:
    """사용자에게 부여된 특정 업무의 활성 검토 파일 권한을 반환한다."""
    return u.rows(
        "resource_grants",
        user_id=user_id,
        role=f"review:{workflow_id}",
        resource_kind="file_ref",
    )


def ref_snapshot(u: UnitOfWork, ref: dict) -> tuple[str, str, str, str, str, int]:
    current = u.get("file_refs", ref["id"])
    blob = u.get("file_blobs", current["blob_id"])
    require(blob["state"] == "available", "RESOURCE_NOT_FOUND", 404)
    return (
        current["id"],
        current["owner_id"],
        blob["id"],
        blob["object_key"],
        blob["sha256"],
        blob["size_bytes"],
    )


def verify_snapshot(
    storage: ObjectStorage, snapshot: tuple[str, str, str, str, str, int]
) -> None:
    """작업 재등록 전에 원본을 읽고 무결성을 확인한다."""
    _, _, _, key, digest, size = snapshot
    try:
        data = storage.read_if_exists(key)
    except PermissionError, FileNotFoundError:
        raise AppError("RESOURCE_NOT_FOUND", 404) from None
    except OSError:
        raise _storage_read_error(retryable=True) from None
    require(data is not None, "RESOURCE_NOT_FOUND", 404)
    require(sha(data) == digest and len(data) == size, "INVALID_CONTENT", 422)


def read_snapshot(
    storage: ObjectStorage, snapshot: tuple[str, str, str, str, str, int]
) -> bytes:
    _, _, _, key, digest, size = snapshot
    try:
        data = storage.read(key)
    except FileNotFoundError:
        raise AppError(
            "RESOURCE_NOT_FOUND", 404, "저장된 파일 바이트가 없습니다."
        ) from None
    require(sha(data) == digest and len(data) == size, "INVALID_CONTENT", 422)
    return data


def fetch_refs(
    storage: ObjectStorage, snapshots: Iterable[tuple[str, str, str, str, str, int]]
) -> dict[str, tuple[tuple[str, str, str, str, str, int], bytes]]:
    return {
        snapshot[0]: (snapshot, read_snapshot(storage, snapshot))
        for snapshot in snapshots
    }


def read_ref(
    u: UnitOfWork,
    storage: ObjectStorage,
    ref: dict,
    *,
    verified: dict[str, tuple[tuple[str, str, str, str, str, int], bytes]]
    | None = None,
) -> bytes:
    snapshot = ref_snapshot(u, ref)
    if verified is None:
        return read_snapshot(storage, snapshot)
    previous = verified.get(snapshot[0])
    require(
        previous is not None and previous[0] == snapshot,
        "INVALID_STATE",
        409,
        "검증 중 파일이 변경되었습니다.",
    )
    return previous[1]


def file_dto(u: UnitOfWork, ref: dict | None) -> dict | None:
    if not ref:
        return None
    blob = u.get("file_blobs", ref["blob_id"])
    return dto("FileRef", ref, size_bytes=blob["size_bytes"], sha256=blob["sha256"])


def file_dto_for_id(u: UnitOfWork, ref_id: str) -> dict | None:
    """호출자가 이미 권한을 확인한 파일 참조의 메타데이터를 반환한다."""
    return file_dto(u, u.one("file_refs", id=ref_id))


def grant(u: UnitOfWork, ref: dict, actor: str, role: str) -> None:
    _require_template_owner(ref, actor)
    existing = u.one(
        "resource_grants",
        resource_kind="file_ref",
        resource_id=ref["id"],
        user_id=actor,
        role=role,
        live=False,
    )
    if not existing:
        u.add(
            "resource_grants",
            resource_kind="file_ref",
            resource_id=ref["id"],
            user_id=actor,
            role=role,
            scope={},
            valid_until=ref["expires_at"],
            expires_at=ref["expires_at"],
        )
    else:
        u.change(
            "resource_grants",
            {"id": existing["id"]},
            revoked_at=None,
            access_state="active",
            valid_until=ref["expires_at"],
            expires_at=ref["expires_at"],
        )


def expire_uploads(u: UnitOfWork, runtime: "Runtime") -> None:
    """Expire reservations and stage physical deletion in the same transaction."""
    for row in u.rows("upload_reservations", live=False):
        if row["status"] in {"reserved", "staged"} and row["expires_at"] <= u.timestamp:
            # 소유자 잠금 뒤 현재 상태를 확인하여 반복 정리에 안전하다.
            _quota_scope(u, row["owner_id"], row["owner_company_id"])
            current = u.one("upload_reservations", id=row["id"], live=False, lock=True)
            if (
                current
                and current["status"] in {"reserved", "staged"}
                and current["expires_at"] <= u.timestamp
            ):
                if settle_reservation(u, current, "expired") and row["owner_id"]:
                    u.bump(row["owner_id"])
                clear_staged_object(u, runtime.storage, current)
        elif (
            row["status"] in {"committed", "released", "expired"}
            and row["staged_object_key"]
        ):
            clear_staged_object(u, runtime.storage, row)
        # 예약 이력은 원본 논리 참조와 별개다. R90 이후 파일명·해시 등
        # 임시 메타데이터를 남기지 않고 FK만 해제한다.
        if row["created_at"] + timedelta(days=90) <= u.timestamp:
            current = u.one("upload_reservations", id=row["id"], live=False, lock=True)
            if (
                current
                and current["status"] in {"committed", "released", "expired"}
                and not current["staged_object_key"]
            ):
                u.remove("upload_reservations", id=current["id"])


def mark_unreferenced_blobs(u: UnitOfWork, affected_blobs: set[str]) -> set[str]:
    """Prevent new references before physical removal."""
    pending = set()
    for blob_id in sorted(affected_blobs):
        blob = u.one("file_blobs", id=blob_id, lock=True, live=False)
        if blob and not u.rows("file_refs", blob_id=blob_id, live=False):
            u.change("file_blobs", {"id": blob_id}, state="purge_pending")
            pending.add(blob_id)
    return pending


def recalculate_usage(u: UnitOfWork, company_ids: set[str] | None = None) -> None:
    """Reconcile quota after logical reference removal."""
    for used in u.rows("storage_usage", lock=True):
        owner = used["owner_id"]
        size = sum(
            u.get("file_blobs", r["blob_id"])["size_bytes"]
            for r in u.rows("file_refs", owner_id=owner)
        )
        reserved = sum(
            r["declared_bytes"]
            for r in u.rows("upload_reservations", owner_id=owner)
            if r["status"] in {"reserved", "staged"}
        )
        if used["used_bytes"] != size or used["reserved_bytes"] != reserved:
            u.change(
                "storage_usage",
                {"owner_id": owner},
                used_bytes=size,
                reserved_bytes=reserved,
            )
            u.bump(owner)
    for company_id in sorted(company_ids or ()):
        ledger, key, _, current = _quota_scope(u, None, company_id)
        size = sum(
            u.get("file_blobs", ref["blob_id"])["size_bytes"]
            for ref in u.rows("file_refs", owner_company_id=company_id, live=False)
        )
        reserved = sum(
            upload["declared_bytes"]
            for upload in u.rows(
                "upload_reservations", owner_company_id=company_id, live=False
            )
            if upload["status"] in {"reserved", "staged"}
        )
        if size != current["used_bytes"] or reserved != current["reserved_bytes"]:
            u.change(ledger, key, used_bytes=size, reserved_bytes=reserved)


def purge_pending_blobs(runtime: "Runtime", ids: set[str] | None = None) -> bool:
    """DB 접근 차단 커밋 이후 물리 객체만 정리한다.

    purge_pending은 신규 참조를 금지하므로 삭제 요청을 재전달해도 안전하다.
    실패한 객체는 같은 상태로 남겨 다음 복구 때 재처리한다.
    """
    import logging

    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        pending = [
            (r["id"], r["object_key"])
            for r in u.rows("file_blobs", state="purge_pending", live=False)
            if (ids is None or r["id"] in ids)
            and not u.rows("file_refs", blob_id=r["id"], live=False)
        ]
    completed = True
    for blob_id, key in pending:
        try:
            runtime.storage.delete(key)
        except Exception:
            completed = False
            logging.getLogger("haejwo").warning("object purge pending")
            continue
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            current = u.one("file_blobs", id=blob_id, live=False, lock=True)
            if (
                current
                and current["state"] == "purge_pending"
                and not u.rows("file_refs", blob_id=blob_id, live=False)
            ):
                u.remove("file_blobs", id=blob_id)
    if ids is not None:
        with runtime.engine.begin() as conn:
            u = UnitOfWork(conn)
            completed = completed and not any(
                u.one("file_blobs", id=id, live=False) for id in ids
            )
    return completed


def revoke_file_grants(u: UnitOfWork, ref_id: str) -> None:
    u.change(
        "resource_grants",
        {"resource_kind": "file_ref", "resource_id": ref_id},
        revoked_at=u.timestamp,
    )


def revoke_review_grants(u: UnitOfWork, reviewer: str, workflow_id: str) -> None:
    for grant_row in u.rows(
        "resource_grants", user_id=reviewer, role=f"review:{workflow_id}"
    ):
        u.change("resource_grants", {"id": grant_row["id"]}, revoked_at=u.timestamp)


def block_owner_refs(u: UnitOfWork, owner: str) -> None:
    for ref in u.rows("file_refs", owner_id=owner):
        u.change("file_refs", {"id": ref["id"]}, access_state="inaccessible")
