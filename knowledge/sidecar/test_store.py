"""Store tests — query builder is pure; the rest mocks the httpx transport."""

import json

import httpx
import pytest

from store import (
    ALIAS,
    PIPELINE,
    EmbedModelMismatch,
    Store,
    StoreError,
    build_query,
    collapse_per_path,
)

VEC = [0.1] * 1024


# --- query builder (pure, no cluster) ---------------------------------------


def test_hybrid_has_both_clauses_and_excludes_embedding():
    body = build_query("pairing", VEC, k=10)

    queries = body["query"]["hybrid"]["queries"]
    assert len(queries) == 2
    assert "bool" in queries[0] and "knn" in queries[1]
    assert body["size"] == 10
    assert body["_source"]["excludes"] == ["embedding"]


def test_keyword_mode_is_single_clause_and_needs_no_vector():
    body = build_query("requireMention", None, k=5, mode="keyword")

    assert "hybrid" not in body["query"] and "bool" in body["query"]
    fields = body["query"]["bool"]["must"]["multi_match"]["fields"]
    assert fields == ["text^2", "text.code", "path.text"]


def test_semantic_mode_is_knn_only():
    body = build_query("anything", VEC, k=5, mode="semantic")
    assert "knn" in body["query"] and "hybrid" not in body["query"]


def test_knn_k_floors_at_50_and_scales_with_k():
    assert build_query("q", VEC, k=3, mode="semantic")["query"]["knn"]["embedding"]["k"] == 50
    assert build_query("q", VEC, k=20, mode="semantic")["query"]["knn"]["embedding"]["k"] == 200


def test_filters_apply_to_both_clauses():
    body = build_query("q", VEC, k=10, kind="code", source="repo:n3ppy", path_prefix="wikis/")

    bm25, knn = body["query"]["hybrid"]["queries"]
    assert len(bm25["bool"]["filter"]) == 3
    assert len(knn["knn"]["embedding"]["filter"]["bool"]["filter"]) == 3
    assert {"prefix": {"path": "wikis/"}} in bm25["bool"]["filter"]


def test_no_filter_key_when_no_filters():
    body = build_query("q", VEC, k=10)
    bm25, knn = body["query"]["hybrid"]["queries"]
    assert "filter" not in bm25["bool"]
    assert "filter" not in knn["knn"]["embedding"]


def test_hybrid_and_semantic_require_a_vector():
    with pytest.raises(ValueError, match="requires a query vector"):
        build_query("q", None, k=5, mode="hybrid")
    with pytest.raises(ValueError, match="requires a query vector"):
        build_query("q", None, k=5, mode="semantic")


def test_unknown_mode_rejected():
    with pytest.raises(ValueError, match="hybrid\\|keyword\\|semantic"):
        build_query("q", VEC, k=5, mode="fuzzy")


# --- collapse ---------------------------------------------------------------


def test_collapse_keeps_best_per_path_in_order():
    hits = [
        {"id": "1", "path": "a.py", "chunk": 0, "score": 9.0},
        {"id": "2", "path": "b.py", "chunk": 0, "score": 8.0},
        {"id": "3", "path": "a.py", "chunk": 4, "score": 7.0},
    ]
    kept = collapse_per_path(hits)

    assert [h["path"] for h in kept] == ["a.py", "b.py"]
    assert kept[0]["also_matched"] == [{"id": "3", "chunk": 4, "score": 7.0}]
    assert kept[1]["also_matched"] == []


def test_collapse_drops_nothing():
    hits = [{"id": str(i), "path": "a.py", "chunk": i, "score": 10.0 - i} for i in range(5)]
    kept = collapse_per_path(hits)
    assert len(kept) == 1
    assert len(kept[0]["also_matched"]) == 4


# --- ensure_index (idempotent) ----------------------------------------------


def _store(handler, **kwargs) -> Store:
    return Store(
        "http://opensearch:9200",
        index_template={"settings": {}, "mappings": {}},
        pipeline_body={"phase_results_processors": []},
        embed_model="bge-m3@v1",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        **kwargs,
    )


def test_ensure_index_creates_everything_when_cluster_is_empty():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.method in ("HEAD", "GET"):
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"acknowledged": True})

    _store(handler).ensure_index()

    puts = [path for method, path in calls if method in ("PUT", "POST")]
    assert "/n3ppy-knowledge-v1" in puts
    assert "/_aliases" in puts
    assert f"/_search/pipeline/{PIPELINE}" in puts
    assert "/_snapshot/n3ppy" in puts


def test_ensure_index_is_a_no_op_on_a_warm_cluster():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"status": "green"})

    _store(handler).ensure_index()

    assert [m for m, _ in calls if m in ("PUT", "POST")] == []


def test_ensure_index_survives_a_missing_snapshot_repo():
    """A bad path.repo must not stop indexing — snapshots only guard agent-*."""

    def handler(request):
        if request.url.path == "/_snapshot/n3ppy":
            if request.method == "GET":
                return httpx.Response(404, json={})
            return httpx.Response(500, json={"error": "path.repo not set"})
        return httpx.Response(200, json={})

    _store(handler).ensure_index()  # must not raise


# --- embed model guard ------------------------------------------------------


def test_assert_embed_model_refuses_a_foreign_index():
    def handler(request):
        return httpx.Response(
            200,
            json={"aggregations": {"models": {"buckets": [{"key": "nomic-embed@v1", "doc_count": 10}]}}},
        )

    with pytest.raises(EmbedModelMismatch, match="FRESH=1"):
        _store(handler).assert_embed_model()


def test_assert_embed_model_accepts_a_matching_index():
    def handler(request):
        return httpx.Response(
            200, json={"aggregations": {"models": {"buckets": [{"key": "bge-m3@v1", "doc_count": 10}]}}}
        )

    _store(handler).assert_embed_model()


def test_assert_embed_model_accepts_an_empty_index():
    def handler(request):
        return httpx.Response(200, json={"aggregations": {"models": {"buckets": []}}})

    _store(handler).assert_embed_model()


# --- writes -----------------------------------------------------------------


def test_bulk_upsert_sends_ndjson_and_counts():
    seen = {}

    def handler(request):
        seen["body"] = request.read().decode()
        seen["ctype"] = request.headers.get("Content-Type")
        return httpx.Response(200, json={"errors": False, "items": []})

    n = _store(handler).bulk_upsert([("id1", {"text": "a"}), ("id2", {"text": "b"})])

    assert n == 2
    assert seen["ctype"] == "application/x-ndjson"
    lines = [json.loads(l) for l in seen["body"].strip().split("\n")]
    assert lines[0]["index"]["_id"] == "id1"
    assert lines[1]["text"] == "a"


def test_bulk_upsert_raises_on_item_errors():
    def handler(request):
        return httpx.Response(
            200,
            json={"errors": True, "items": [{"index": {"error": {"reason": "mapper_parsing"}}}]},
        )

    with pytest.raises(StoreError, match="failures"):
        _store(handler).bulk_upsert([("id1", {"text": "a"})])


def test_bulk_upsert_empty_makes_no_call():
    def handler(request):  # pragma: no cover
        raise AssertionError("empty bulk must not reach the network")

    assert _store(handler).bulk_upsert([]) == 0


def test_stale_delete_targets_the_alias_and_the_source():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.read())
        return httpx.Response(200, json={"deleted": 3})

    deleted = _store(handler).stale_delete("repo:n3ppy", ["a.py", "b.py"])

    assert deleted == 3
    # Scoped to our alias — this can never reach an agent-* index.
    assert seen["path"] == f"/{ALIAS}/_delete_by_query"
    bool_q = seen["body"]["query"]["bool"]
    assert bool_q["filter"] == [{"term": {"source": "repo:n3ppy"}}]
    assert bool_q["must_not"] == [{"terms": {"path": ["a.py", "b.py"]}}]


def test_stale_delete_with_no_seen_paths_clears_the_source():
    def handler(request):
        assert json.loads(request.read())["query"]["bool"]["must_not"] == []
        return httpx.Response(200, json={"deleted": 7})

    assert _store(handler).stale_delete("inbox", []) == 7


# --- reads ------------------------------------------------------------------


def test_search_flattens_hits_and_uses_the_pipeline_only_when_asked():
    seen = {}

    def handler(request):
        seen["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={"hits": {"hits": [{"_id": "x", "_score": 1.5, "_source": {"path": "a.py"}}]}},
        )

    store = _store(handler)
    hits = store.search({"size": 1}, use_pipeline=True)

    assert hits == [{"path": "a.py", "id": "x", "score": 1.5}]
    assert seen["params"]["search_pipeline"] == PIPELINE

    store.search({"size": 1}, use_pipeline=False)
    assert "search_pipeline" not in seen["params"]


def test_transport_failure_becomes_store_error():
    def handler(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(StoreError, match="unreachable"):
        _store(handler).search({"size": 1}, use_pipeline=False)


def test_health_reports_rather_than_raises():
    def handler(request):
        raise httpx.ConnectError("refused")

    health = _store(handler).health()
    assert health["reachable"] is False and "error" in health


def test_get_chunk_returns_none_on_404():
    def handler(request):
        return httpx.Response(404, json={})

    assert _store(handler).get_chunk("missing") is None


def test_get_chunk_strips_the_embedding():
    def handler(request):
        return httpx.Response(200, json={"_id": "x", "_source": {"text": "a", "embedding": VEC}})

    doc = _store(handler).get_chunk("x")
    assert "embedding" not in doc and doc["id"] == "x"
