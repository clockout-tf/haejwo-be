"""삭제 범위와 최종 확인. 현재 지원되는 서버 원본/보고서 삭제는 즉시 접근 차단한다."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from app.core.contracts import digest, dto
from app.core.exceptions import require
from app.modules.lifecycle.purge import KINDS, block_rows, expand, identity, purge_rows

if TYPE_CHECKING:
    from app.bootstrap import Runtime
    from app.platform.database.store import UnitOfWork

Row = dict[str, object]


def serialize_resources(resources: set[tuple[str, str]]) -> list[Row]:
    """미리보기와 멱등 재조회가 동일한 순서와 효과를 반환한다."""
    return [
        {
            "kind": kind,
            "id": resource_id,
            "access_effect": (
                "retained_source_unavailable"
                if kind == "affected_revision"
                else "disconnect"
                if kind in {"source", "integration"}
                else "access_blocked"
            ),
        }
        for kind, resource_id in sorted(resources)
    ]


def selected_rows(u: UnitOfWork, items: list[Row]) -> dict[tuple[str, str], Row]:
    selected = {}
    for item in items:
        table = KINDS.get(item["kind"])
        if table is None:
            continue
        row = u.one(table, id=item["id"], live=False)
        if row:
            selected[identity(u, table, row)] = row
    return selected


def document_impact(
    u: UnitOfWork, actor: str, doc: Row, scope: str
) -> set[tuple[str, str]]:
    resources = {("document", doc["id"])}
    version_ids = {
        v["id"] for v in u.rows("document_versions", document_id=doc["id"], live=False)
    }
    for revision in u.rows("report_revisions", owner_id=actor):
        if any(
            ref.get("kind") == "document" and ref.get("version_id") in version_ids
            for ref in revision["source_refs"] or []
        ):
            effect = (
                "report_revision" if scope == "include_derived" else "affected_revision"
            )
            resources.add((effect, revision["id"]))
    return resources


def impact(u: UnitOfWork, actor: str, kind: str, target: str, scope: str) -> list[Row]:
    resources: set[tuple[str, str]] = set()
    if kind == "document":
        doc = u.owner("documents", target, actor)
        require(scope in {"source_only", "include_derived"}, "VALIDATION_ERROR", 422)
        resources.update(document_impact(u, actor, doc, scope))
    elif kind == "report":
        u.owner("reports", target, actor)
        require(scope in {"source_only", "include_derived"}, "VALIDATION_ERROR", 422)
        resources.add((kind, target))
    elif kind == "file_ref":
        u.owner("file_refs", target, actor)
        require(scope == "source_only", "VALIDATION_ERROR", 422)
        resources.add((kind, target))
    elif kind in {"source", "integration"}:
        table = "sources" if kind == "source" else "integrations"
        u.owner(table, target, actor, "user_id")
        require(
            scope in {"connection_only", "source_only", "include_derived"},
            "VALIDATION_ERROR",
            422,
        )
        resources.add((kind, target))
        source_ids = (
            [target]
            if kind == "source"
            else [
                row["id"]
                for row in u.rows("sources", integration_id=target, user_id=actor)
            ]
        )
        resources.update(("source", sid) for sid in source_ids)
        if scope != "connection_only":
            for sid in source_ids:
                for doc in u.rows("documents", source_id=sid, owner_id=actor):
                    resources.update(document_impact(u, actor, doc, scope))
    else:
        require(
            kind == "account" and target == actor and scope == "account",
            "RESOURCE_NOT_FOUND",
            404,
        )
        resources.add(("account", actor))
        for table, key, label in (
            ("documents", "owner_id", "document"),
            ("reports", "owner_id", "report"),
            ("file_refs", "owner_id", "file_ref"),
            ("sources", "user_id", "source"),
            ("integrations", "user_id", "integration"),
        ):
            resources.update(
                (label, row["id"]) for row in u.rows(table, **{key: actor})
            )
        # Include every owned business record, not just already created
        # documents/reports. Internal command keys, sessions and the preview
        # itself are covered by account scope, not individual UI resources.
        labels = {table: label for label, table in KINDS.items()}
        for (table, _), row in expand(u, [("users", u.get("users", actor))]).items():
            if (
                table in labels
                and table not in {"deletion_tasks", "deletion_items"}
                and row.get("id")
            ):
                resources.add((labels[table], row["id"]))
        return serialize_resources(resources)

    roots = selected_rows(u, serialize_resources(resources))
    labels = {table: label for label, table in KINDS.items()}
    for (table, _), row in expand(
        u, list((key[0], row) for key, row in roots.items())
    ).items():
        # 명시 삭제 계획의 모든 물리 삭제 대상은 사용자 확인 가능한 UUID를 가진다.
        require(
            table in labels and row.get("id"),
            "INVALID_STATE",
            409,
            "삭제 계획의 관계를 확인할 수 없습니다.",
        )
        resources.add((labels[table], row["id"]))
    return serialize_resources(resources)


def preview_response(u: UnitOfWork, row: Row) -> Row:
    resources = {
        (item["target_kind"], item["target_id"])
        for item in u.rows("deletion_items", deletion_task_id=row["id"])
    }
    return {
        "id": row["id"],
        "scope": row["scope"],
        "affected_resources": serialize_resources(resources),
        "impact_digest": row["impact_digest"],
        "requires_confirmation": True,
        **({"last_admin_teams": []} if row["scope"] != "account" else {}),
    }


def preview(
    u: UnitOfWork, actor: str, body: Row, path: Row, query: Row, app: Runtime
) -> Row:
    items = impact(u, actor, body["target_kind"], body["target_id"], body["scope"])
    row = u.add(
        "deletion_tasks",
        requested_by=actor,
        owner_id=actor,
        reason=json.dumps(body, sort_keys=True),
        scope=body["scope"],
        status="pending",
        impact_digest=digest(items),
    )
    for item in items:
        u.add(
            "deletion_items",
            deletion_task_id=row["id"],
            target_kind=item["kind"],
            target_id=item["id"],
            status="pending",
        )
    return preview_response(u, row)


def disconnect_rows(
    u: UnitOfWork, kind: str, id: str, a: str, deletion_id: str | None = None
) -> None:
    if kind == "integration":
        from app.modules.auth.service import disconnect_integration

        disconnect_integration(u, id, a, deletion_id)
        from app.modules.settings.service import disable_integration_channels

        disable_integration_channels(u, id)
    else:
        from app.modules.settings.service import disconnect_source

        disconnect_source(u, id, a)
        from app.modules.workflow.pc import disconnect_source_commands

        disconnect_source_commands(u, id)


def confirm(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    r = u.owner("deletion_tasks", p["deletion_id"], a, lock=True)
    require(r["confirmed_at"] is None and b["confirmed"], "INVALID_STATE")
    spec = json.loads(r["reason"])
    items = impact(u, a, spec["target_kind"], spec["target_id"], spec["scope"])
    require(
        digest(items) == r["impact_digest"] == b["impact_digest"],
        "DELETE_IMPACT_CHANGED",
    )
    if b["remember_scope"] and spec["target_kind"] == "document":
        from app.modules.settings.service import remember_deletion_scope

        remember_deletion_scope(u, a, r["scope"])
    if spec["target_kind"] == "account":
        for integration in u.rows("integrations", user_id=a, lock=True):
            disconnect_rows(u, "integration", integration["id"], a)
        for source in u.rows("sources", user_id=a):
            disconnect_rows(u, "source", source["id"], a)
        from app.modules.auth.service import begin_withdrawal

        begin_withdrawal(u, a)
        from app.modules.lifecycle.purge import detach_account_participation

        detach_account_participation(u, a)
        from app.modules.workflow.service import invalidate_job

        for job in u.rows("jobs", owner_id=a, lock=True):
            invalidate_job(u, job)
        from app.platform.storage.files import block_owner_refs

        block_owner_refs(u, a)
    else:
        for item in items:
            if item["kind"] in {"source", "integration"}:
                disconnect_rows(u, item["kind"], item["id"], a, r["id"])
        block_rows(u, selected_rows(u, items))
    u.change(
        "deletion_tasks", {"id": r["id"]}, confirmed_at=u.timestamp, status="pending"
    )
    from app.modules.workflow.service import register_job

    if spec["target_kind"] != "account":
        register_job(u, "purge_data", r["id"], a)
    return deletion_dto(u, u.get("deletion_tasks", r["id"]))


def deletion_dto(u: UnitOfWork, row: Row) -> Row:
    from app.modules.auth.revocation import status_for

    return dto("Deletion", row, provider_revocation=status_for(u, row["id"]))


def get_deletion(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    return deletion_dto(u, u.owner("deletion_tasks", p["deletion_id"], a))


def purge_job(u: UnitOfWork, j: Row, app: Runtime) -> tuple[set[str], set[str]]:
    r = u.get("deletion_tasks", j["target_id"], lock=True)
    require(r["confirmed_at"] is not None)
    _items = u.rows("deletion_items", deletion_task_id=r["id"])
    plan = preview_response(u, r)["affected_resources"]
    require(digest(plan) == r["impact_digest"], "DELETE_IMPACT_CHANGED")
    selected = selected_rows(u, plan)
    # 확인 뒤 신규 관계가 추가되면 무단 확장하지 않고 실패를 기록한다.
    current = expand(u, [(key[0], row) for key, row in selected.items()])
    require(current.keys() <= selected.keys(), "DELETE_IMPACT_CHANGED")
    staged_keys = set(j["input_ref"].get("purge_staged_keys", []))
    staged_keys.update(
        row["staged_object_key"]
        for (table, _), row in selected.items()
        if table == "upload_reservations" and row["staged_object_key"]
    )
    pending = purge_rows(u, app, selected, independent=False)
    pending.update(j["input_ref"].get("purge_blob_ids", []))
    from app.modules.workflow.service import record_purge_targets

    record_purge_targets(u, j, pending, staged_keys)
    return pending, staged_keys


def execute_purge(runtime: Runtime, job: Row) -> None:
    from app.core.exceptions import AppError
    from app.modules.lifecycle.purge import purge_pending_blobs
    from app.modules.workflow.jobs import live_job, success
    from app.platform.database.store import UnitOfWork
    from app.platform.storage.files import purge_staged_objects

    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, job)
        pending, staged_keys = purge_job(u, job, runtime)
    if not purge_pending_blobs(runtime, pending) or not purge_staged_objects(
        runtime, staged_keys
    ):
        raise AppError(
            "INTEGRATION_UNAVAILABLE",
            503,
            retryable=True,
            external_result="confirmed_failure",
            stage="deletion",
        )
    from app.modules.auth.revocation import process_due, status_for

    process_due(runtime, job["target_id"])
    with runtime.engine.begin() as conn:
        u = UnitOfWork(conn)
        live_job(u, job)
        r = u.get("deletion_tasks", job["target_id"], lock=True)
        if status_for(u, r["id"]) == "pending":
            raise AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                retryable=True,
                external_result="confirmed_failure",
                stage="deletion",
            )
        items = u.rows("deletion_items", deletion_task_id=r["id"])
        finish_purge(u, r, items)
        success(u, job, r["id"])


def finish_purge(u: UnitOfWork, r: Row, items: list[Row]) -> str:
    for item in items:
        u.change("deletion_items", {"id": item["id"]}, status="succeeded")
    u.change("deletion_tasks", {"id": r["id"]}, status="succeeded")
    return r["id"]


def disconnect(u: UnitOfWork, a: str, b: Row, p: Row, q: Row, app: Runtime) -> Row:
    kind = "integration" if "integration_id" in p else "source"
    target = p[f"{kind}_id"]
    if b["delete_collected_data"]:
        require(
            b.get("impact_id") and b.get("impact_digest"),
            "INVALID_STATE",
            409,
            "수집 자료 삭제 범위를 먼저 확인하세요.",
        )
        task = u.owner("deletion_tasks", b["impact_id"], a, lock=True)
        spec = json.loads(task["reason"])
        require(
            spec["target_kind"] == kind
            and spec["target_id"] == target
            and spec["scope"] in {"source_only", "include_derived"},
            "DELETE_IMPACT_CHANGED",
        )
        r = {"id": task["id"], "impact_digest": b["impact_digest"]}
    else:
        spec = {"target_kind": kind, "target_id": target, "scope": "connection_only"}
        r = preview(u, a, spec, {}, q, app)
    return confirm(
        u,
        a,
        {
            "confirmed": True,
            "impact_digest": r["impact_digest"],
            "remember_scope": False,
        },
        {"deletion_id": r["id"]},
        q,
        app,
    )


OPERATIONS = {
    "previewDeletion": preview,
    "confirmDeletion": confirm,
    "getDeletion": get_deletion,
    "disconnectSource": disconnect,
    "disconnectIntegration": disconnect,
}


def record_purge_failure(u: UnitOfWork, deletion_id: str, status: str) -> None:
    if status not in {"pending", "retry_wait"}:
        u.change("deletion_tasks", {"id": deletion_id}, status="failed")
