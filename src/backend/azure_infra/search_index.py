"""The Azure AI Search index - its schema, plus uploading, deleting and searching (hybrid + semantic).

Each chunk (text or an image description) is its own search document. We also
store the full section text alongside every chunk, so the answer model always
gets to see whole sections. The index name comes from AZURE_SEARCH_INDEX_NAME.
"""
import logging
from typing import Any

from core.config import Settings

LOGGER = logging.getLogger("document-qna.azure.search")

SEMANTIC_CONFIGURATION = "default"
VECTOR_PROFILE = "vector-profile"
VECTOR_ALGORITHM = "hnsw"
UPLOAD_BATCH_SIZE = 500
VECTOR_NEIGHBOURS = 50

RESULT_FIELDS = [
    "id", "document_id", "filename", "chunk_index", "content_type", "content",
    "section_index", "section_number", "section_title", "part_title",
    "page_number", "section_content", "image_blob",
]


def index_definition(config: Settings) -> dict:
    """The index schema, written in REST format (the SDK is happy to take it as a dict)."""
    def simple(name: str, type_: str = "Edm.String", **extra) -> dict:
        return {"name": name, "type": type_, "filterable": True, **extra}

    return {
        "name": config.azure_search_index_name,
        "fields": [
            simple("id", key=True),
            simple("document_id"),
            {"name": "filename", "type": "Edm.String", "searchable": True, "filterable": True},
            simple("chunk_index", "Edm.Int32", sortable=True),
            simple("content_type"),  # "text" or "image"
            {"name": "content", "type": "Edm.String", "searchable": True,
             "analyzer": "en.microsoft"},
            simple("section_index", "Edm.Int32"),
            simple("section_number"),
            {"name": "section_title", "type": "Edm.String", "searchable": True,
             "analyzer": "en.microsoft"},
            {"name": "part_title", "type": "Edm.String", "searchable": True,
             "analyzer": "en.microsoft"},
            simple("page_number", "Edm.Int32"),
            {"name": "section_content", "type": "Edm.String", "searchable": False},
            {"name": "image_blob", "type": "Edm.String", "searchable": False},
            {"name": "content_vector", "type": "Collection(Edm.Single)", "searchable": True,
             "retrievable": False, "dimensions": config.azure_embedding_dimensions,
             "vectorSearchProfile": VECTOR_PROFILE},
        ],
        "vectorSearch": {
            "algorithms": [{"name": VECTOR_ALGORITHM, "kind": "hnsw",
                            "hnswParameters": {"metric": "cosine"}}],
            "profiles": [{"name": VECTOR_PROFILE, "algorithm": VECTOR_ALGORITHM}],
        },
        "semantic": {
            "defaultConfiguration": SEMANTIC_CONFIGURATION,
            "configurations": [{
                "name": SEMANTIC_CONFIGURATION,
                "prioritizedFields": {
                    "titleField": {"fieldName": "section_title"},
                    "prioritizedContentFields": [{"fieldName": "content"}],
                    "prioritizedKeywordsFields": [{"fieldName": "part_title"},
                                                  {"fieldName": "filename"}],
                },
            }],
        },
    }


def ensure_index(search_indexes: Any, config: Settings) -> None:
    search_indexes.create_or_update_index(index_definition(config))


def _quote(value: str) -> str:
    # OData string literal: wrap in single quotes and double up any quotes inside.
    return "'" + str(value).replace("'", "''") + "'"


def upload_chunks(search: Any, chunks: list) -> None:
    # AI Search caps how many documents one request can carry, so we send them in batches.
    for start in range(0, len(chunks), UPLOAD_BATCH_SIZE):
        results = search.merge_or_upload_documents(documents=chunks[start:start + UPLOAD_BATCH_SIZE])
        failed = [result.key for result in results if not result.succeeded]
        if failed:
            raise RuntimeError(f"AI Search rejected {len(failed)} chunks, e.g. {failed[:3]}")


def chunk_ids_for_document(search: Any, document_id: str) -> list:
    results = search.search(
        search_text="*", filter=f"document_id eq {_quote(document_id)}",
        select=["id"], top=100000,
    )
    return [result["id"] for result in results]


def delete_document_chunks(search: Any, document_id: str, keep_ids: frozenset = frozenset()) -> int:
    stale = [chunk_id for chunk_id in chunk_ids_for_document(search, document_id)
             if chunk_id not in keep_ids]
    for start in range(0, len(stale), UPLOAD_BATCH_SIZE):
        search.delete_documents(documents=[{"id": chunk_id}
                                           for chunk_id in stale[start:start + UPLOAD_BATCH_SIZE]])
    return len(stale)


def _vector_query(vector: list) -> Any:
    try:
        from azure.search.documents.models import VectorizedQuery
    except ImportError:  # the tests don't install the SDK
        return {"kind": "vector", "vector": vector, "k": VECTOR_NEIGHBOURS, "fields": "content_vector"}
    return VectorizedQuery(vector=vector, k_nearest_neighbors=VECTOR_NEIGHBOURS, fields="content_vector")


def hybrid_search(search: Any, config: Settings, query: str, vector: list) -> list:
    """Runs a keyword + vector search and lets the semantic ranker re-order it. Best results come first."""
    results = search.search(
        search_text=query,
        vector_queries=[_vector_query(vector)],
        query_type="semantic",
        semantic_configuration_name=SEMANTIC_CONFIGURATION,
        top=config.azure_search_candidates,
        select=RESULT_FIELDS,
    )
    hits = []
    for result in results:
        hit = {field: result.get(field) for field in RESULT_FIELDS}
        hit["score"] = result.get("@search.score")
        hit["reranker_score"] = result.get("@search.reranker_score")
        hits.append(hit)
    hits.sort(key=lambda hit: -(hit["reranker_score"] if hit["reranker_score"] is not None else -1))
    return hits
