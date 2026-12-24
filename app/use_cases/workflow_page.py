"""Batch reads for the personal rows of a single workflow list response."""

from collections import defaultdict
from typing import Any

from app.platform.database.store import UnitOfWork


class WorkflowPageReads(UnitOfWork):
    """Reuse exact live reads only. Locks and all other lookups go through the store."""

    def __init__(self, source: UnitOfWork, rows: list[dict], actor: str):
        self.connection = source.connection
        self.timestamp = source.timestamp
        self._records: dict[tuple, list[dict]] = {}
        self._policy_inputs: dict[str, list[dict]] = {}
        workflows = [row for row in rows if row["owner_id"] == actor]
        if not workflows:
            return
        for workflow in workflows:
            self._records["workflows", ("id", workflow["id"])] = [workflow]
        self._load("users", "id", [actor], status="active")
        reports = self._load("reports", "workflow_id", [w["id"] for w in workflows])
        for report in reports:
            self._records["reports", ("id", report["id"])] = [report]
        ids = [report["id"] for report in reports if report["owner_id"] == actor]
        self._load(
            "classification_policies", "resource_id", ids, resource_type="report"
        )
        self._policy_inputs = {report_id: [] for report_id in ids}
        for row in source.report_policy_inputs(ids):
            self._policy_inputs[row["report_id"]].append(row)

    def report_policy_inputs(self, report_ids: list[str]) -> list[dict]:
        if len(report_ids) == 1 and report_ids[0] in self._policy_inputs:
            return list(self._policy_inputs[report_ids[0]])
        return super().report_policy_inputs(report_ids)

    def _load(
        self, name: str, column: str, ids: list[str], **filters: str
    ) -> list[dict]:
        if not ids:
            return []
        query = self._select(name, lock=False, live=True, filters=filters)
        query = query.where(self.table(name).c[column].in_(ids))
        grouped = defaultdict(list)
        records = [
            self._normalize(r) for r in self.connection.execute(query).mappings()
        ]
        for record in records:
            grouped[record[column]].append(record)
        for value in ids:
            key = tuple(sorted((*filters.items(), (column, value))))
            self._records[name, *key] = grouped[value]
        return records

    def rows(
        self, name: str, *, lock: bool = False, live: bool = True, **filters: Any
    ) -> list[dict]:
        if live and not lock:
            rows = self._records.get((name, *sorted(filters.items())))
            if rows is not None:
                return list(rows)
        return super().rows(name, lock=lock, live=live, **filters)

    def one(
        self, name: str, *, lock: bool = False, live: bool = True, **filters: Any
    ) -> dict | None:
        if live and not lock:
            rows = self._records.get((name, *sorted(filters.items())))
            if rows is not None:
                return rows[0] if rows else None
        return super().one(name, lock=lock, live=live, **filters)

    def attach_history(self, items: list[dict]) -> None:
        """Only project IDs already authorized by _history_report_id for this page."""
        import sqlalchemy as sa

        by_report = {
            item["latest_report_id"]: item for item in items if item["latest_report_id"]
        }
        if not by_report:
            return
        reports = self.table("reports")
        revisions = self.table("report_revisions")
        approvals = self.table("approvals")
        current = (
            self._select("reports", lock=False, live=True, filters={})
            .with_only_columns(reports.c.id, reports.c.latest_revision_id)
            .where(reports.c.id.in_(by_report))
            .subquery()
        )
        versions = (
            self._select("report_revisions", lock=False, live=True, filters={})
            .with_only_columns(revisions.c.id, revisions.c.report_id, revisions.c.title)
            .where(revisions.c.report_id.in_(by_report))
            .subquery()
        )
        latest = (
            self._select("approvals", lock=False, live=True, filters={})
            .with_only_columns(
                versions.c.report_id,
                sa.func.max(approvals.c.approved_at).label("approved_at"),
            )
            .join_from(approvals, versions, approvals.c.revision_id == versions.c.id)
            .group_by(versions.c.report_id)
            .subquery()
        )
        query = (
            sa.select(current.c.id, versions.c.title, latest.c.approved_at)
            .select_from(current)
            .outerjoin(
                versions,
                (current.c.latest_revision_id == versions.c.id)
                & (current.c.id == versions.c.report_id),
            )
            .outerjoin(latest, latest.c.report_id == current.c.id)
        )
        for report_id, title, approved_at in self.connection.execute(query):
            by_report[report_id]["history_summary"] = {
                "title": title or "",
                "latest_approved_at": approved_at,
            }
