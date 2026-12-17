"""OpenSearch access — index lifecycle, writes, and the hybrid query.

Plain REST over httpx rather than opensearch-py: this is about eight calls and
a JSON query builder, so a client library would be a dependency that buys
nothing and a second thing to mock in tests.

Two invariants live here:

  * **Write scope is `n3ppy-knowledge*` and nothing else.** stale_delete
    targets the alias by name. The agent's own `agent-*` indices are never
    touched by this code — that separation is what makes "the agent has full
    CRUD" survivable (OPENSEARCH-SPEC).
  * **The index is derived and self-healing.** ensure_index() is idempotent
    and runs on startup *and* before every job, so deleting the index costs a
    reindex, never data.
"""

import json
import logging
from datetime import datetime, timezone

import httpx

from embed import EXPECTED_DIM

log = logging.getLogger("knowledge.store")

INDEX_PREFIX = "n3ppy-knowledge"
ALIAS = INDEX_PREFIX
PIPELINE = "n3ppy-hybrid"
SNAPSHOT_REPO = "n3ppy"
SNAPSHOT_PATH = "/usr/share/opensearch/snapshots"

# Recall-first: the kNN clause walks well past `size` before the top-k cut, so
# a filtered query does not starve. Same rationale as an earlier project's numCandidates.
_MIN_KNN_K = 50


class StoreError(Exception):
    """OpenSearch is unusable for this operation."""


class EmbedModelMismatch(StoreError):
    """The live index was built by a different embedder — refuse to write.

    Mixing embedding models in one index degrades recall silently, which is
    the failure mode that hurts most (OPENSEARCH-SPEC). The fix is an explicit
    rebuild: `make knowledge-reindex FRESH=1`.
    """


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def build_query(
    query: str,
    vector: list[float] | None,
    k: int,
    *,
    mode: str = "hybrid",
    kind: str | None = None,
    source: str | None = None,
    path_prefix: str | None = None,
) -> dict:
    """The search body. Pure — unit-tested without a cluster.

    `hybrid` needs the search pipeline to normalise and fuse the two clauses;
    `keyword` and `semantic` are single-clause and deliberately skip it, so a
    keyword search costs no embedding round-trip at all.
    """
    if mode not in ("hybrid", "keyword", "semantic"):
        raise ValueError(f"mode must be hybrid|keyword|semantic, got {mode!r}")
    if mode in ("hybrid", "semantic") and vector is None:
        raise ValueError(f"mode {mode!r} requires a query vector")

    filters: list[dict] = []
    if kind:
        filters.append({"term": {"kind": kind}})
    if source:
        filters.append({"term": {"source": source}})
    if path_prefix:
        filters.append({"prefix": {"path": path_prefix}})

    def bm25() -> dict:
        clause: dict = {
            "must": {
                "multi_match": {
                    "query": query,
                    # text^2 carries the meaning; .code catches identifiers the
                    # english analyser mangles; path.text finds files by name.
                    "fields": ["text^2", "text.code", "path.text"],
                }
            }
        }
        if filters:
            clause["filter"] = filters
        return {"bool": clause}

    def knn() -> dict:
        inner: dict = {"vector": vector, "k": max(_MIN_KNN_K, k * 10)}
        if filters:
            inner["filter"] = {"bool": {"filter": filters}}
        return {"knn": {"embedding": inner}}

    if mode == "keyword":
        body: dict = {"size": k, "query": bm25()}
    elif mode == "semantic":
        body = {"size": k, "query": knn()}
    else:
        body = {"size": k, "query": {"hybrid": {"queries": [bm25(), knn()]}}}

    # Never ship 1024 floats back to the caller.
    body["_source"] = {"excludes": ["embedding"]}
    return body


def collapse_per_path(hits: list[dict]) -> list[dict]:
    """Best chunk per file wins; the rest ride along in `also_matched`.

    Recall survives — nothing is dropped — but one big file stops crowding
    every other result off the page.
    """
    kept: list[dict] = []
    by_path: dict[str, dict] = {}
    for hit in hits:  # already best-first
        path = hit.get("path")
        if path in by_path:
            by_path[path]["also_matched"].append(
                {"id": hit.get("id"), "chunk": hit.get("chunk"), "score": hit.get("score")}
            )
            continue
        hit["also_matched"] = []
        by_path[path] = hit
        kept.append(hit)
    return kept


class Store:
    def __init__(
        self,
        opensearch_url: str,
        index_template: dict,
        pipeline_body: dict,
        embed_model: str,
        index_name: str = f"{INDEX_PREFIX}-v1",
        client: httpx.Client | None = None,
        timeout_s: float = 30.0,
    ):
        self._url = opensearch_url.rstrip("/")
        self._template = index_template
        self._pipeline = pipeline_body
        self._embed_model = embed_model
        self._index = index_name
        self._timeout = timeout_s
        self._client = client or httpx.Client(timeout=timeout_s)

    # -- transport ----------------------------------------------------------

    def _request(self, method: str, path: str, body=None, **params) -> httpx.Response:
        try:
            return self._client.request(
                method,
                f"{self._url}{path}",
                json=body,
                params=params or None,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise StoreError(f"opensearch unreachable: {type(exc).__name__}") from exc

    def _json(self, method: str, path: str, body=None, **params) -> dict:
        resp = self._request(method, path, body, **params)
        if resp.status_code >= 400:
            raise StoreError(f"{method} {path} -> {resp.status_code}: {resp.text[:300]}")
        try:
            return resp.json()
        except ValueError as exc:
            raise StoreError(f"{method} {path} returned a non-JSON body") from exc

    # -- lifecycle ----------------------------------------------------------

    def ensure_index(self) -> None:
        """Create index, alias, pipeline and snapshot repo if missing.

        Every step is GET-then-PUT so a warm cluster costs four cheap reads.
        Called on startup and before every job — deleting the index by hand is
        a recoverable event, not an outage (OPENSEARCH-SPEC).
        """
        if self._request("HEAD", f"/{self._index}").status_code == 404:
            body = dict(self._template)
            self._json("PUT", f"/{self._index}", body)
            log.info(json.dumps({"event": "index_created", "index": self._index}))

        aliases = self._request("GET", f"/{self._index}/_alias/{ALIAS}")
        if aliases.status_code == 404:
            self._json(
                "POST",
                "/_aliases",
                {"actions": [{"add": {"index": self._index, "alias": ALIAS}}]},
            )
            log.info(json.dumps({"event": "alias_created", "alias": ALIAS}))

        if self._request("GET", f"/_search/pipeline/{PIPELINE}").status_code == 404:
            self._json("PUT", f"/_search/pipeline/{PIPELINE}", self._pipeline)
            log.info(json.dumps({"event": "pipeline_created", "pipeline": PIPELINE}))

        if self._request("GET", f"/_snapshot/{SNAPSHOT_REPO}").status_code == 404:
            try:
                self._json(
                    "PUT",
                    f"/_snapshot/{SNAPSHOT_REPO}",
                    {"type": "fs", "settings": {"location": SNAPSHOT_PATH}},
                )
                log.info(json.dumps({"event": "snapshot_repo_created", "repo": SNAPSHOT_REPO}))
            except StoreError as exc:
                # A missing path.repo is a misconfiguration worth surfacing, but
                # it must not stop indexing — snapshots only protect agent-* data.
                log.warning(json.dumps({"event": "snapshot_repo_failed", "error": str(exc)[:200]}))

    def assert_embed_model(self) -> None:
        """Refuse to write into an index built by a different embedder."""
        body = {
            "size": 0,
            "aggs": {"models": {"terms": {"field": "embed_model", "size": 10}}},
        }
        try:
            result = self._json("POST", f"/{self._index}/_search", body)
        except StoreError:
            return  # empty or missing index — nothing to conflict with
        buckets = result.get("aggregations", {}).get("models", {}).get("buckets", [])
        existing = {b["key"] for b in buckets}
        if existing and self._embed_model not in existing:
            raise EmbedModelMismatch(
                f"index {self._index!r} holds vectors from {sorted(existing)}, "
                f"embedder is {self._embed_model!r} — rebuild with FRESH=1 rather than mixing"
            )

    # -- writes -------------------------------------------------------------

    def bulk_upsert(self, docs: list[tuple[str, dict]]) -> int:
        """docs = [(id, source_doc)]. Returns the number indexed."""
        if not docs:
            return 0
        lines: list[str] = []
        for doc_id, body in docs:
            lines.append(json.dumps({"index": {"_index": self._index, "_id": doc_id}}))
            lines.append(json.dumps(body))
        payload = "\n".join(lines) + "\n"

        try:
            resp = self._client.post(
                f"{self._url}/_bulk",
                content=payload,
                headers={"Content-Type": "application/x-ndjson"},
                timeout=max(self._timeout, 120.0),
            )
        except httpx.HTTPError as exc:
            raise StoreError(f"opensearch unreachable: {type(exc).__name__}") from exc
        if resp.status_code >= 400:
            raise StoreError(f"_bulk -> {resp.status_code}: {resp.text[:300]}")

        result = resp.json()
        if result.get("errors"):
            failed = [
                item["index"].get("error")
                for item in result.get("items", [])
                if item.get("index", {}).get("error")
            ]
            raise StoreError(f"_bulk had {len(failed)} failures, first: {str(failed[0])[:200]}")
        return len(docs)

    def stale_delete(self, source: str, seen_paths: list[str]) -> int:
        """Drop docs of `source` whose path was not seen this run.

        Scoped to the alias by name — this can never reach an agent-* index.
        """
        must_not = [{"terms": {"path": seen_paths}}] if seen_paths else []
        body = {"query": {"bool": {"filter": [{"term": {"source": source}}], "must_not": must_not}}}
        result = self._json("POST", f"/{ALIAS}/_delete_by_query", body, refresh="true")
        return int(result.get("deleted", 0))

    def forget(self, source: str) -> int:
        body = {"query": {"term": {"source": source}}}
        result = self._json("POST", f"/{ALIAS}/_delete_by_query", body, refresh="true")
        return int(result.get("deleted", 0))

    def existing_hashes(self, source: str) -> dict[str, str]:
        """{doc_id: content_hash} for one source — drives the skip-by-hash rule."""
        out: dict[str, str] = {}
        body = {
            "size": 1000,
            "query": {"term": {"source": source}},
            "_source": ["content_hash", "embed_model"],
        }
        try:
            result = self._json(
                "POST", f"/{ALIAS}/_search", body, scroll="2m"
            )
        except StoreError:
            return out
        scroll_id = result.get("_scroll_id")
        while True:
            hits = result.get("hits", {}).get("hits", [])
            if not hits:
                break
            for hit in hits:
                src = hit.get("_source", {})
                if src.get("embed_model") == self._embed_model:
                    out[hit["_id"]] = src.get("content_hash", "")
            if not scroll_id:
                break
            try:
                result = self._json(
                    "POST", "/_search/scroll", {"scroll": "2m", "scroll_id": scroll_id}
                )
            except StoreError:
                break
        if scroll_id:
            try:
                self._request("DELETE", "/_search/scroll", {"scroll_id": [scroll_id]})
            except StoreError:
                pass
        return out

    def refresh(self) -> None:
        try:
            self._request("POST", f"/{ALIAS}/_refresh")
        except StoreError:
            pass

    # -- reads --------------------------------------------------------------

    def search(self, body: dict, use_pipeline: bool) -> list[dict]:
        params = {"search_pipeline": PIPELINE} if use_pipeline else {}
        result = self._json("POST", f"/{ALIAS}/_search", body, **params)
        hits = []
        for raw in result.get("hits", {}).get("hits", []):
            hit = dict(raw.get("_source", {}))
            hit["id"] = raw.get("_id")
            hit["score"] = raw.get("_score")
            hits.append(hit)
        return hits

    def get_chunk(self, doc_id: str) -> dict | None:
        resp = self._request("GET", f"/{ALIAS}/_doc/{doc_id}")
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise StoreError(f"GET _doc -> {resp.status_code}: {resp.text[:200]}")
        raw = resp.json()
        doc = dict(raw.get("_source", {}))
        doc.pop("embedding", None)
        doc["id"] = raw.get("_id")
        return doc

    def neighbours(self, source: str, path: str, lo: int, hi: int) -> list[dict]:
        """Adjacent chunks of one file — `knowledge_get(context=N)`."""
        body = {
            "size": (hi - lo) + 1,
            "query": {
                "bool": {
                    "filter": [
                        {"term": {"source": source}},
                        {"term": {"path": path}},
                        {"range": {"chunk": {"gte": lo, "lte": hi}}},
                    ]
                }
            },
            "sort": [{"chunk": "asc"}],
            "_source": {"excludes": ["embedding"]},
        }
        result = self._json("POST", f"/{ALIAS}/_search", body)
        out = []
        for raw in result.get("hits", {}).get("hits", []):
            doc = dict(raw.get("_source", {}))
            doc["id"] = raw.get("_id")
            out.append(doc)
        return out

    def counts(self) -> dict:
        """Per-source/kind doc counts for /status."""
        body = {
            "size": 0,
            "aggs": {
                "sources": {"terms": {"field": "source", "size": 50}},
                "kinds": {"terms": {"field": "kind", "size": 20}},
                "models": {"terms": {"field": "embed_model", "size": 10}},
            },
        }
        result = self._json("POST", f"/{ALIAS}/_search", body)
        aggs = result.get("aggregations", {})
        return {
            "total": result.get("hits", {}).get("total", {}).get("value", 0),
            "by_source": {b["key"]: b["doc_count"] for b in aggs.get("sources", {}).get("buckets", [])},
            "by_kind": {b["key"]: b["doc_count"] for b in aggs.get("kinds", {}).get("buckets", [])},
            "embed_models": [b["key"] for b in aggs.get("models", {}).get("buckets", [])],
        }

    def indices(self) -> list[dict]:
        """Every index, so agent-* data is visible in `make knowledge-status`.

        Hides dot-indices and the query-insights plugin's daily `top_queries-*`
        rollups — neither is anyone's data, and they would bury agent-* in noise.
        """
        result = self._request("GET", "/_cat/indices", format="json")
        if result.status_code >= 400:
            raise StoreError(f"_cat/indices -> {result.status_code}")
        return [
            {"index": row.get("index"), "docs": row.get("docs.count"), "size": row.get("store.size")}
            for row in result.json()
            if not row.get("index", "").startswith((".", "top_queries-"))
        ]

    # -- health and snapshots ----------------------------------------------

    def health(self) -> dict:
        """Never raises — /healthz reports, it does not fail."""
        try:
            cluster = self._json("GET", "/_cluster/health")
        except StoreError as exc:
            return {"reachable": False, "error": str(exc)[:200]}
        out = {
            "reachable": True,
            "status": cluster.get("status"),
            "index": self._request("HEAD", f"/{self._index}").status_code != 404,
            "pipeline": self._request("GET", f"/_search/pipeline/{PIPELINE}").status_code != 404,
            "snapshot_repo": self._request("GET", f"/_snapshot/{SNAPSHOT_REPO}").status_code != 404,
        }
        return out

    def snapshot(self, name: str | None = None) -> dict:
        name = name or datetime.now(timezone.utc).strftime("%Y-%m-%dt%H-%M-%Sz")
        result = self._json(
            "PUT",
            f"/_snapshot/{SNAPSHOT_REPO}/{name}",
            {"indices": "*", "include_global_state": False},
            wait_for_completion="true",
        )
        snap = result.get("snapshot", {})
        return {
            "snapshot": snap.get("snapshot", name),
            "state": snap.get("state"),
            "indices": snap.get("indices", []),
        }

    def snapshots(self) -> list[dict]:
        try:
            result = self._json("GET", f"/_snapshot/{SNAPSHOT_REPO}/_all")
        except StoreError:
            return []
        return [
            {"snapshot": s.get("snapshot"), "state": s.get("state"), "time": s.get("end_time")}
            for s in result.get("snapshots", [])
        ]

    def restore(self, name: str, indices: str = "*") -> dict:
        return self._json(
            "POST",
            f"/_snapshot/{SNAPSHOT_REPO}/{name}/_restore",
            {"indices": indices, "include_global_state": False},
            wait_for_completion="true",
        )
