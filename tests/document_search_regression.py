"""Run explicitly with PostgreSQL and the Nori-enabled Elasticsearch service."""

import os
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.modules.document import service as document
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.document_index import INDEX, DocumentIndex
from app.platform.storage.files import LocalStorage, create_ref
from scripts.seed import seed


def _isolated_document_index() -> DocumentIndex:
    url = os.environ.get("HAEJWO_TEST_ELASTICSEARCH_URL")
    cluster = os.environ.get("HAEJWO_TEST_ELASTICSEARCH_CLUSTER", "")
    if url != "http://127.0.0.1:9200" or not re.fullmatch(
        r"haejwo-test-[0-9a-f]{12}", cluster
    ):
        pytest.fail(
            "격리된 Elasticsearch만 사용할 수 있습니다. 격리 테스트 스크립트를 실행하세요.",
            pytrace=False,
        )

    search = DocumentIndex(url)
    try:
        if search.client.info()["cluster_name"] != cluster:
            pytest.fail(
                "Elasticsearch 클러스터 이름이 격리 실행과 다릅니다.", pytrace=False
            )
    except BaseException:
        search.client.close()
        raise
    return search


@pytest.fixture
def document_search_case(postgres_database_url, tmp_path):
    search = _isolated_document_index()
    engine = create_engine(postgres_database_url)
    projections = []
    try:
        metadata.create_all(engine)
        users = seed(engine)
        case = {"engine": engine, "users": users, "search": search}
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            storage = LocalStorage(tmp_path / "objects")
            docs = {}
            versions = {}
            expiration_dates = {}
            for owner, external_id in (
                (users["author"], "owner-document"),
                (users["reviewer"], "other-user-document"),
            ):
                doc = u.add(
                    "documents",
                    owner_id=owner,
                    source_id=None,
                    external_id=external_id,
                    title="분기별 매출 계획",
                    latest_version_id=None,
                    tracked=False,
                    expires_at=u.timestamp + timedelta(days=90),
                )
                version_id = str(uuid4())
                ref = create_ref(
                    u,
                    storage,
                    owner,
                    "source",
                    version_id,
                    "계획.txt",
                    "text/plain",
                    f"내용 {external_id}".encode(),
                )
                version = u.add(
                    "document_versions",
                    id=version_id,
                    owner_id=owner,
                    document_id=doc["id"],
                    version_no=1,
                    parent_version_id=None,
                    source_version_ref=None,
                    file_ref_id=ref["id"],
                    extraction_version=None,
                    extracted_text="테스트 문서",
                    extraction_metadata={},
                    source_modified_at=None,
                )
                u.change(
                    "documents", {"id": doc["id"]}, latest_version_id=version["id"]
                )
                projection = {
                    "owner_id": owner,
                    "document_id": doc["id"],
                    "title": doc["title"],
                    "title_folded": doc["title"].casefold(),
                    "version_no": version["version_no"],
                    "expires_at": doc["expires_at"].isoformat(),
                }
                projections.append((version_id, projection))
                docs[owner] = doc
                versions[owner] = version_id
                expiration_dates[owner] = projection["expires_at"]
            case["docs"] = docs
            case["versions"] = versions
            case["expiration_dates"] = expiration_dates
        for version_id, projection in projections:
            search.put(version_id, projection)
        yield case
    finally:
        try:
            for version_id, _ in projections:
                search.remove(version_id)
        finally:
            search.client.close()
            engine.dispose()


def test_소유자검색은실제색인히트를반환하고접근불가와만료문서를제외한다(
    document_search_case,
):
    case = document_search_case
    author = case["users"]["author"]
    runtime = SimpleNamespace(search=case["search"])
    observed_hits = []
    search = case["search"].search

    def observe_real_search(owner_id, term):
        hits = search(owner_id, term)
        observed_hits.append(hits)
        return hits

    case["search"].search = observe_real_search

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        result = document.list_documents(u, author, {}, {}, {"q": "매출 계획"}, runtime)
        assert [item["id"] for item in result["items"]] == [case["docs"][author]["id"]]
        assert len(observed_hits) == 1
        assert observed_hits[-1] == {case["versions"][author]}

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "documents",
            {"id": case["docs"][author]["id"]},
            access_state="inaccessible",
        )
        result = document.list_documents(u, author, {}, {}, {"q": "매출 계획"}, runtime)
        assert result["items"] == []
        assert len(observed_hits) == 2
        assert observed_hits[-1] == {case["versions"][author]}

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "documents",
            {"id": case["docs"][author]["id"]},
            access_state="active",
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        result = document.list_documents(u, author, {}, {}, {"q": "매출 계획"}, runtime)
        assert result["items"] == []
        assert len(observed_hits) == 3
        assert observed_hits[-1] == {case["versions"][author]}

    indexed_projection = case["search"].client.get(
        index=INDEX, id=case["versions"][author]
    )["_source"]
    assert indexed_projection["document_id"] == case["docs"][author]["id"]
    assert indexed_projection["version_no"] == 1
    assert indexed_projection["expires_at"] == case["expiration_dates"][author]
    assert datetime.fromisoformat(
        indexed_projection["expires_at"].replace("Z", "+00:00")
    ) > datetime.now(timezone.utc)
