"""Elasticsearch 문서 색인의 저장 및 조회."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from elasticsearch import Elasticsearch

Row = dict[str, object]

INDEX = "haejwo-document-versions-v1"


class DocumentIndex:
    def __init__(self, url: str, *, ca_certs: str = "") -> None:
        from elasticsearch import Elasticsearch

        tls_options = {"ca_certs": ca_certs} if ca_certs else {}
        self.client: Elasticsearch = Elasticsearch(
            url, request_timeout=10, max_retries=0, **tls_options
        )

    def ensure(self) -> None:
        if not self.client.indices.exists(index=INDEX):
            # Concurrent workers may create the same mapping.
            self.client.options(ignore_status=400).indices.create(
                index=INDEX,
                mappings={
                    "dynamic": "strict",
                    "properties": {
                        "owner_id": {"type": "keyword"},
                        "document_id": {"type": "keyword"},
                        "title": {"type": "text", "analyzer": "nori"},
                        "title_folded": {"type": "keyword"},
                        "version_no": {"type": "integer"},
                        "expires_at": {"type": "date"},
                    },
                },
            )

    def put(self, id: str, document: Row) -> None:
        self.ensure()
        self.client.index(index=INDEX, id=id, document=document, refresh="wait_for")

    def remove(self, id: str) -> None:
        self.client.options(ignore_status=404).delete(
            index=INDEX, id=id, refresh="wait_for"
        )

    def matching_ids(self, query: Row) -> set[str]:
        from elasticsearch.helpers import scan

        if not self.client.indices.exists(index=INDEX):
            return set()
        return {
            hit["_id"]
            for hit in scan(
                self.client,
                index=INDEX,
                query={"query": query, "_source": False},
                size=500,
            )
        }

    def ids(self) -> set[str]:
        return self.matching_ids({"match_all": {}})

    def search(self, owner_id: str, title: str) -> set[str]:
        term = (
            title.casefold()
            .replace("\\", "\\\\")
            .replace("*", "\\*")
            .replace("?", "\\?")
        )
        return self.matching_ids(
            {
                "bool": {
                    "filter": [
                        {"term": {"owner_id": owner_id}},
                        {"range": {"expires_at": {"gt": "now"}}},
                        {"wildcard": {"title_folded": {"value": f"*{term}*"}}},
                    ]
                }
            }
        )
