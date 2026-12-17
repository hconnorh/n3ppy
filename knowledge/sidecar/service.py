"""The service layer: one implementation, two surfaces.

REST handlers and MCP tools both call these functions, so the two can never
drift in behaviour (an earlier project's SearchService pattern). Nothing here knows about
HTTP status codes or MCP content blocks — the surfaces translate.

The read path never raises for an infrastructure failure. A search that cannot
reach OpenSearch returns `{"hits": [], "degraded": "..."}` because a malformed
tool result is worse for an agent than an empty one (OPENSEARCH-SPEC). Programmer
errors (a bad `mode`, a path outside the roots) DO raise — those are the
caller's bug and silence would hide them.
"""

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import chunk as chunking
import indexer
from embed import EmbedError
from store import EmbedModelMismatch, StoreError, build_query, collapse_per_path

log = logging.getLogger("knowledge.service")

SNIPPET_CHARS = 400


def _log(event: str, **fields) -> None:
    """Structured line. Never a raw query — hash it, like the search shim."""
    payload = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "event": event}
    payload.update(fields)
    log.info(json.dumps(payload, default=str))


class JobStore:
    """In-memory job table with a JSONL journal.

    The journal exists so a restart mid-index does not leave a job looking
    like it is still running forever — anything unfinished is replayed as
    `interrupted`, which is honest and actionable.
    """

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            for line in self._path.read_text().splitlines():
                if not line.strip():
                    continue
                job = json.loads(line)
                self._jobs[job["id"]] = job
        except (OSError, ValueError) as exc:
            _log("job_journal_unreadable", error=type(exc).__name__)
            return
        for job in self._jobs.values():
            if job.get("state") in ("queued", "running"):
                job["state"] = "interrupted"
                job["error"] = "sidecar restarted while this job was in flight"

    def _persist(self, job: dict) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a") as handle:
                handle.write(json.dumps(job, default=str) + "\n")
        except OSError as exc:
            _log("job_journal_write_failed", error=type(exc).__name__)

    def create(self, path: str, source: str) -> dict:
        job = {
            "id": uuid.uuid4().hex[:12],
            "path": path,
            "source": source,
            "state": "queued",
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        with self._lock:
            self._jobs[job["id"]] = job
        self._persist(job)
        return dict(job)

    def update(self, job_id: str, **fields) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.update(fields)
            snapshot = dict(job)
        if fields.get("state") in ("done", "failed"):
            self._persist(snapshot)

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def recent(self, limit: int = 20) -> list[dict]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.get("created_at", ""), reverse=True)
            return [dict(j) for j in jobs[:limit]]


class KnowledgeService:
    def __init__(self, store, embedder, cfg, job_store: JobStore):
        self._store = store
        self._embedder = embedder
        self._cfg = cfg
        self._jobs = job_store
        self._queue: list[str] = []
        self._queue_lock = threading.Lock()
        self._worker: threading.Thread | None = None

    # -- search -------------------------------------------------------------

    def search(
        self,
        query: str,
        k: int = 10,
        mode: str = "hybrid",
        kind: str | None = None,
        source: str | None = None,
        path_prefix: str | None = None,
    ) -> dict:
        k = max(1, min(k, 50))
        if mode not in ("hybrid", "keyword", "semantic"):
            raise ValueError(f"mode must be hybrid|keyword|semantic, got {mode!r}")

        degraded: str | None = None
        vector = None

        if mode in ("hybrid", "semantic"):
            try:
                vector = self._embedder.embed_query(query)
            except EmbedError as exc:
                # Keyword-only still answers most questions; failing the call
                # would answer none of them.
                _log("embed_failed_falling_back", mode=mode, error=str(exc)[:200])
                degraded = "ollama_unreachable"
                mode = "keyword"
                vector = None

        body = build_query(query, vector, k, mode=mode, kind=kind, source=source, path_prefix=path_prefix)

        try:
            raw = self._store.search(body, use_pipeline=(mode == "hybrid"))
        except StoreError as exc:
            _log("search_failed", error=str(exc)[:200])
            return {"hits": [], "mode": mode, "degraded": degraded or "opensearch_unreachable"}

        hits = collapse_per_path(raw)
        for hit in hits:
            text = hit.pop("text", "") or ""
            hit["snippet"] = text[:SNIPPET_CHARS] + ("…" if len(text) > SNIPPET_CHARS else "")
        out = {"hits": hits, "mode": mode}
        if degraded:
            out["degraded"] = degraded
        return out

    def get_chunk(self, doc_id: str, context: int = 1) -> dict | None:
        try:
            doc = self._store.get_chunk(doc_id)
        except StoreError as exc:
            _log("get_failed", error=str(exc)[:200])
            return None
        if doc is None:
            return None
        if context <= 0:
            return doc
        centre = doc.get("chunk", 0)
        try:
            around = self._store.neighbours(
                doc["source"], doc["path"], max(0, centre - context), centre + context
            )
        except StoreError:
            around = []
        doc["context"] = around
        return doc

    # -- indexing -----------------------------------------------------------

    def enqueue(self, rel_path: str, source: str | None = None) -> dict:
        """Validate, then queue. Raises PathOutsideRootError for a bad path."""
        roots = self._cfg.index_roots()
        target = chunking.resolve_root(rel_path, roots)
        root = self._root_for(target, roots)
        resolved_source = source or self._default_source(target, root)

        job = self._jobs.create(rel_path, resolved_source)
        with self._queue_lock:
            self._queue.append(job["id"])
            self._ensure_worker()
        _log("job_queued", job=job["id"], source=resolved_source, path=rel_path)
        return job

    @staticmethod
    def _root_for(target: Path, roots: list[str]) -> Path:
        for raw in roots:
            root = Path(raw).resolve()
            if target == root or root in target.parents:
                return root
        raise chunking.PathOutsideRootError(f"{target} is outside the index roots")

    @staticmethod
    def _default_source(target: Path, root: Path) -> str:
        """`repos/n3ppy` → `repo:n3ppy`; anything else → its top-level dir."""
        rel = target.relative_to(root)
        parts = rel.parts
        if not parts:
            return "workspace"
        if parts[0] == "repos" and len(parts) >= 2:
            return f"repo:{parts[1]}"
        return parts[0]

    def _ensure_worker(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._drain, daemon=True, name="indexer")
            self._worker.start()

    def _drain(self) -> None:
        while True:
            with self._queue_lock:
                if not self._queue:
                    return
                job_id = self._queue.pop(0)
            self._run(job_id)

    def _run(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        self._jobs.update(job_id, state="running")
        roots = self._cfg.index_roots()
        try:
            target = chunking.resolve_root(job["path"], roots)
            root = self._root_for(target, roots)
            repo = job["source"].split("repo:", 1)[1] if job["source"].startswith("repo:") else None

            def progress(**counts):
                self._jobs.update(job_id, progress=counts)

            counts = indexer.run_job(
                target=target, root=root, source=job["source"],
                store=self._store, embedder=self._embedder, cfg=self._cfg,
                repo=repo, progress=progress,
            )
            self._jobs.update(job_id, state="done", counts=counts)
            _log("job_done", job=job_id, source=job["source"], **counts)
        except (EmbedError, StoreError, EmbedModelMismatch, OSError, ValueError) as exc:
            self._jobs.update(job_id, state="failed", error=f"{type(exc).__name__}: {exc}"[:400])
            _log("job_failed", job=job_id, error=f"{type(exc).__name__}: {exc}"[:300])

    def job(self, job_id: str) -> dict | None:
        return self._jobs.get(job_id)

    def forget(self, source: str) -> int:
        deleted = self._store.forget(source)
        _log("forget", source=source, deleted=deleted)
        return deleted

    # -- status / health ----------------------------------------------------

    def status(self) -> dict:
        out: dict = {
            "embed_model": self._embedder.model_version,
            "jobs": self._jobs.recent(),
            "roots": self._cfg.index_roots(),
        }
        try:
            out.update(self._store.counts())
        except StoreError as exc:
            out["degraded"] = f"counts unavailable: {str(exc)[:150]}"
        try:
            out["indices"] = self._store.indices()
        except StoreError:
            out["indices"] = []
        out["snapshots"] = self._store.snapshots()[-5:]
        return out

    def healthz(self) -> dict:
        opensearch = self._store.health()
        reachable, detail = self._embedder.available()
        roots_ok = {r: Path(r).is_dir() for r in self._cfg.index_roots()}
        healthy = opensearch.get("reachable") and opensearch.get("index") and reachable
        return {
            "status": "ok" if healthy else "degraded",
            "opensearch": opensearch,
            "ollama": {"reachable": reachable, "detail": detail},
            "embed_model": self._embedder.model_version,
            "roots": roots_ok,
        }

    def snapshot(self, name: str | None = None) -> dict:
        result = self._store.snapshot(name)
        _log("snapshot_taken", **result)
        return result
