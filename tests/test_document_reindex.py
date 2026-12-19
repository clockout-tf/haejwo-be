from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from scripts import reindex_documents


class _Database:
    def __init__(self, versions, projections):
        self.versions = versions
        self.projections = projections

    @contextmanager
    def begin(self):
        yield self


class _UnitOfWork:
    def __init__(self, database):
        self.database = database

    def rows(self, table, *, live=True):
        assert table == "document_versions"
        if not live:
            return self.database.versions
        now = datetime.now(timezone.utc)
        return [
            version for version in self.database.versions if version["expires_at"] > now
        ]

    def one(self, table, *, id):
        assert table == "document_versions"
        now = datetime.now(timezone.utc)
        return next(
            (
                version
                for version in self.database.versions
                if version["id"] == id and version["expires_at"] > now
            ),
            None,
        )


class _SearchIndex:
    def __init__(self, docs=None, *, failing_ids=(), on_put=None):
        self.docs = dict(docs or {})
        self.failing_ids = set(failing_ids)
        self.on_put = on_put
        self.ensure_calls = 0
        self.put_calls = 0
        self.remove_calls = 0

    def ensure(self):
        self.ensure_calls += 1

    def ids(self):
        return set(self.docs)

    def put(self, version_id, document):
        self.put_calls += 1
        if version_id in self.failing_ids:
            raise RuntimeError("index unavailable")
        if self.on_put:
            self.on_put(version_id, document)
        self.docs[version_id] = document

    def remove(self, version_id):
        self.remove_calls += 1
        self.docs.pop(version_id, None)

    def search(self, owner_id, term):
        return {
            version_id
            for version_id, document in self.docs.items()
            if document["owner_id"] == owner_id
            and term.casefold() in document["title_folded"]
        }


def _version(version_id, *, expires_at=None):
    return {
        "id": version_id,
        "expires_at": expires_at or datetime.now(timezone.utc) + timedelta(days=10),
    }


def _projection(version_id, title="가상 문서"):
    return {
        "owner_id": "owner-1",
        "document_id": f"document-{version_id}",
        "title": title,
        "title_folded": title.casefold(),
        "version_no": 1,
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(),
    }


@pytest.fixture(autouse=True)
def _use_fake_database(monkeypatch):
    monkeypatch.setattr(reindex_documents, "UnitOfWork", _UnitOfWork)


def test_빈색인을재구성하면유효한버전만검색된다(monkeypatch):
    database = _Database(
        [_version("valid"), _version("unauthorized")],
        {"valid": _projection("valid"), "unauthorized": None},
    )
    monkeypatch.setattr(
        reindex_documents, "projection", lambda _u, v: database.projections[v["id"]]
    )
    index = _SearchIndex()

    summary = reindex_documents.rebuild(database, index)

    assert summary.versions_scanned == 2
    assert summary.indexed == 1
    assert summary.removed == 0
    assert summary.failed == 0
    assert index.ensure_calls == 1
    assert index.search("owner-1", "가상") == {"valid"}


def test_재실행은같은ID를덮어써검색결과와건수를유지한다(monkeypatch):
    version = _version("valid")
    database = _Database([version], {"valid": _projection("valid")})
    monkeypatch.setattr(
        reindex_documents, "projection", lambda _u, v: database.projections[v["id"]]
    )
    index = _SearchIndex()

    first = reindex_documents.rebuild(database, index)
    first_results = index.search("owner-1", "가상")
    second = reindex_documents.rebuild(database, index)

    assert first.indexed == second.indexed == 1
    assert first_results == index.search("owner-1", "가상") == {"valid"}
    assert set(index.docs) == {"valid"}


def test_만료삭제권한없는버전은색인에서제거된다(monkeypatch):
    active = _version("valid")
    expired = _version(
        "expired", expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
    )
    unauthorized = _version("unauthorized")
    database = _Database(
        [active, expired, unauthorized],
        {"valid": _projection("valid"), "unauthorized": None},
    )
    monkeypatch.setattr(
        reindex_documents, "projection", lambda _u, v: database.projections[v["id"]]
    )
    index = _SearchIndex(
        {
            "expired": _projection("expired"),
            "deleted": _projection("deleted"),
            "unauthorized": _projection("unauthorized"),
        }
    )

    summary = reindex_documents.rebuild(database, index)

    assert summary.versions_scanned == 3
    assert summary.removed == 3
    assert set(index.docs) == {"valid"}


def test_드라이런은매핑생성색인쓰기삭제를하지않는다(monkeypatch):
    version = _version("valid")
    database = _Database([version], {"valid": _projection("valid")})
    monkeypatch.setattr(
        reindex_documents, "projection", lambda _u, v: database.projections[v["id"]]
    )
    index = _SearchIndex({"deleted": _projection("deleted")})

    summary = reindex_documents.rebuild(database, index, dry_run=True)

    assert summary.would_index == 1
    assert summary.would_remove == 1
    assert summary.indexed == summary.removed == summary.failed == 0
    assert index.ensure_calls == index.put_calls == index.remove_calls == 0
    assert set(index.docs) == {"deleted"}


def test_색인실패는실패건수에포함된다(monkeypatch):
    version = _version("failed")
    database = _Database([version], {"failed": _projection("failed")})
    monkeypatch.setattr(
        reindex_documents, "projection", lambda _u, v: database.projections[v["id"]]
    )
    index = _SearchIndex(failing_ids={"failed"})

    summary = reindex_documents.rebuild(database, index)

    assert summary.indexed == 0
    assert summary.failed == 1


@pytest.mark.parametrize("change", ["revoke", "delete"])
def test_색인중권한회수또는삭제되면새색인을제거한다(monkeypatch, change):
    version = _version("raced")
    database = _Database([version], {"raced": _projection("raced")})
    monkeypatch.setattr(
        reindex_documents, "projection", lambda _u, v: database.projections[v["id"]]
    )

    def invalidate(_version_id, _document):
        if change == "revoke":
            database.projections["raced"] = None
        else:
            database.versions.clear()

    index = _SearchIndex(on_put=invalidate)

    summary = reindex_documents.rebuild(database, index)

    assert summary.indexed == 0
    assert summary.removed == 1
    assert summary.failed == 0
    assert "raced" not in index.docs


def test_색인중유효한투영이바뀌면최신값으로수렴하고일반잡과중복되지않는다(
    monkeypatch,
):
    version = _version("changed")
    old_projection = _projection("changed", "이전 제목")
    new_projection = _projection("changed", "최신 제목")
    database = _Database([version], {"changed": old_projection})
    monkeypatch.setattr(
        reindex_documents, "projection", lambda _u, v: database.projections[v["id"]]
    )
    normal_job_writes = 0

    def normal_index_job(version_id, _document):
        nonlocal normal_job_writes
        if normal_job_writes:
            return
        normal_job_writes += 1
        database.projections[version_id] = new_projection
        index.docs[version_id] = new_projection

    index = _SearchIndex(on_put=normal_index_job)

    summary = reindex_documents.rebuild(database, index)

    assert normal_job_writes == 1
    assert summary.indexed == 1
    assert summary.failed == 0
    assert index.docs["changed"] == new_projection
    assert len(index.docs) == 1


def test_재시도한계에도권한회수가확인되면기존투영을삭제한다(monkeypatch):
    version = _version("revoked-late")
    database = _Database([version], {"revoked-late": _projection("revoked-late")})
    monkeypatch.setattr(
        reindex_documents, "projection", lambda _u, v: database.projections[v["id"]]
    )
    write_count = 0

    def revoke_on_last_write(version_id, _document):
        nonlocal write_count
        write_count += 1
        if write_count == reindex_documents.MAX_RECONCILIATION_ATTEMPTS:
            database.projections[version_id] = None
        else:
            database.projections[version_id] = _projection(
                version_id, f"변경 {write_count}"
            )

    index = _SearchIndex(on_put=revoke_on_last_write)

    summary = reindex_documents.rebuild(database, index)

    assert write_count == reindex_documents.MAX_RECONCILIATION_ATTEMPTS
    assert summary.removed == 1
    assert summary.failed == 0
    assert "revoked-late" not in index.docs


def test_같은버전ID의동시성색인은중복없이멱등하다():
    index = _SearchIndex()
    document = _projection("same-id")

    with ThreadPoolExecutor(max_workers=2) as workers:
        writes = [workers.submit(index.put, "same-id", document) for _ in range(2)]
        for write in writes:
            write.result()

    assert index.put_calls == 2
    assert set(index.docs) == {"same-id"}
    assert index.search("owner-1", "가상") == {"same-id"}


def test_요약에는문서제목을포함하지않는다():
    output = reindex_documents._format_summary(
        reindex_documents.ReindexSummary(versions_scanned=1, indexed=1),
        dry_run=False,
    )

    assert "versions_scanned=1" in output
    assert "indexed=1" in output
    assert "가상 문서" not in output
