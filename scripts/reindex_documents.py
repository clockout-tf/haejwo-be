"""Rebuild the Elasticsearch document projection from PostgreSQL."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.engine import Engine

from app.core.config import Config
from app.modules.document.search import projection
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.document_index import DocumentIndex

MAX_RECONCILIATION_ATTEMPTS = 3


@dataclass
class ReindexSummary:
    versions_scanned: int = 0
    indexed: int = 0
    removed: int = 0
    failed: int = 0
    would_index: int = 0
    would_remove: int = 0


def _current_projection(engine: Engine, version_id: str) -> dict[str, object] | None:
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        version = u.one("document_versions", id=version_id)
        return projection(u, version) if version else None


def _reconcile_version(
    engine: Engine,
    search: DocumentIndex,
    version_id: str,
    *,
    indexed: bool,
    dry_run: bool,
) -> Literal["indexed", "removed", "unchanged", "failed"]:
    if dry_run:
        current = _current_projection(engine, version_id)
        if current is not None:
            return "indexed"
        return "removed" if indexed else "unchanged"

    was_indexed = indexed
    for _ in range(MAX_RECONCILIATION_ATTEMPTS):
        current = _current_projection(engine, version_id)
        if current is None:
            search.remove(version_id)
            if _current_projection(engine, version_id) is None:
                return "removed" if was_indexed else "unchanged"
            continue

        # Same-ID indexing is an upsert, so retries converge with index_document jobs.
        search.put(version_id, current)
        was_indexed = True
        if _current_projection(engine, version_id) == current:
            return "indexed"

    if _current_projection(engine, version_id) is None:
        search.remove(version_id)
        if _current_projection(engine, version_id) is None:
            return "removed" if was_indexed else "unchanged"
    return "failed"


def rebuild(
    engine: Engine, search: DocumentIndex, *, dry_run: bool = False
) -> ReindexSummary:
    summary = ReindexSummary()

    if not dry_run:
        try:
            search.ensure()
        except Exception:
            summary.failed += 1
            return summary

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        versions = u.rows("document_versions", live=False)
        summary.versions_scanned = len(versions)
        version_ids = [version["id"] for version in versions]

    try:
        indexed_ids = search.ids()
    except Exception:
        summary.failed += 1
        return summary
    for version_id in set(version_ids) | indexed_ids:
        try:
            outcome = _reconcile_version(
                engine,
                search,
                version_id,
                indexed=version_id in indexed_ids,
                dry_run=dry_run,
            )
        except Exception:
            outcome = "failed"
        if outcome == "indexed":
            if dry_run:
                summary.would_index += 1
            else:
                summary.indexed += 1
        elif outcome == "removed":
            if dry_run:
                summary.would_remove += 1
            else:
                summary.removed += 1
        elif outcome == "failed":
            summary.failed += 1

    return summary


def _format_summary(summary: ReindexSummary, *, dry_run: bool) -> str:
    result = (
        f"versions_scanned={summary.versions_scanned} "
        f"indexed={summary.indexed} removed={summary.removed} "
        f"failed={summary.failed}"
    )
    if dry_run:
        result += (
            f" would_index={summary.would_index} would_remove={summary.would_remove}"
        )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="PostgreSQL 기준으로 Elasticsearch 문서 색인을 재구성합니다."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="색인 변경 없이 처리 건수만 확인합니다."
    )
    args = parser.parse_args()

    engine = None
    search = None
    try:
        config = Config()
        engine = create_engine(config.database_url)
        search = DocumentIndex(
            config.elasticsearch_url, ca_certs=config.elasticsearch_ca_certs
        )
        summary = rebuild(engine, search, dry_run=args.dry_run)
    except Exception:
        summary = ReindexSummary(failed=1)
        print(
            "문서 색인 재구성 실패: 데이터베이스 또는 색인 연결 오류", file=sys.stderr
        )
        print(_format_summary(summary, dry_run=args.dry_run))
        return 1
    finally:
        if search is not None:
            search.client.close()
        if engine is not None:
            engine.dispose()

    print(_format_summary(summary, dry_run=args.dry_run))
    return 1 if summary.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
