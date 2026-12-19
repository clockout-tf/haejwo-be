"""Rebuild the Elasticsearch document projection from PostgreSQL."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass

from sqlalchemy.engine import Engine

from app.core.config import Config
from app.modules.document.search import projection
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.document_index import DocumentIndex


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
    for version_id in version_ids:
        try:
            current = _current_projection(engine, version_id)
            if current is None:
                continue
            if dry_run:
                summary.would_index += 1
                continue
            search.put(version_id, current)
            summary.indexed += 1
        except Exception:
            summary.failed += 1

    for version_id in indexed_ids:
        if dry_run:
            try:
                stale = _current_projection(engine, version_id) is None
            except Exception:
                summary.failed += 1
                continue
            if stale:
                summary.would_remove += 1
            continue
        try:
            if _current_projection(engine, version_id) is not None:
                continue
            search.remove(version_id)
            summary.removed += 1
        except Exception:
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
