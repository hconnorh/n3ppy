"""n3ppy knowledge sidecar — REST API over KnowledgeService.

Transport only: the service owns the job queue, the store owns the index.
The MCP surface mounts into this same app (see mcp_tools.py) so there is one
port, one healthcheck and one container.
"""

import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import config
from chunk import PathOutsideRootError
from embed import OllamaEmbedder
from mcp_tools import build_mcp, mcp_app
from service import JobStore, KnowledgeService
from store import Store, StoreError

logging.basicConfig(
    level=getattr(logging, config.log_level(), logging.INFO),
    format="%(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("knowledge")

embedder = OllamaEmbedder(
    config.ollama_url(), config.embed_model(), batch_size=config.embed_batch()
)
store = Store(
    config.opensearch_url(),
    config.index_template(),
    config.pipeline_body(),
    embedder.model_version,
    index_name=config.index_name(),
)
service = KnowledgeService(
    store, embedder, config, JobStore(Path(config.state_dir()) / "jobs.jsonl")
)

mcp_server = build_mcp(service)
# Must be built before the lifespan runs: session_manager is created lazily by
# streamable_http_app() and raises if accessed first.
mcp_asgi = mcp_app(mcp_server)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Best-effort at boot: OpenSearch may still be starting, and every job
    # calls ensure_index() again anyway (self-heal, OPENSEARCH-SPEC).
    try:
        store.ensure_index()
    except StoreError as exc:
        log.warning('{"event":"ensure_index_deferred","error":"%s"}', str(exc)[:200])
    async with mcp_server.session_manager.run():
        yield


app = FastAPI(
    title="n3ppy-knowledge",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


class SearchRequest(BaseModel):
    query: str
    k: int = 10
    mode: str = "hybrid"
    kind: str | None = None
    source: str | None = None
    path_prefix: str | None = None


class IndexRequest(BaseModel):
    path: str
    source: str | None = None


class SnapshotRequest(BaseModel):
    name: str | None = Field(default=None)


@app.get("/livez")
def livez() -> dict:
    """Is this process answering? Deliberately touches nothing downstream —
    the container must not flap when OpenSearch or Ollama is down. That state
    is what /healthz reports."""
    return {"status": "ok"}


@app.get("/healthz")
def healthz() -> JSONResponse:
    body = service.healthz()
    return JSONResponse(status_code=200 if body["status"] == "ok" else 503, content=body)


@app.post("/search")
def search(req: SearchRequest) -> dict:
    try:
        return service.search(
            req.query, k=req.k, mode=req.mode, kind=req.kind,
            source=req.source, path_prefix=req.path_prefix,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/index")
def index(req: IndexRequest) -> dict:
    try:
        return service.enqueue(req.path, req.source)
    except PathOutsideRootError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/jobs/{job_id}")
def job(job_id: str) -> dict:
    found = service.job(job_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"no such job: {job_id}")
    return found


@app.get("/chunks/{doc_id}")
def chunk(doc_id: str, context: int = 1) -> dict:
    found = service.get_chunk(doc_id, context)
    if found is None:
        raise HTTPException(status_code=404, detail=f"no such chunk: {doc_id}")
    return found


@app.get("/status")
def status() -> dict:
    return service.status()


@app.delete("/sources/{name}")
def forget(name: str) -> dict:
    try:
        return {"source": name, "deleted": service.forget(name)}
    except StoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/snapshot")
def snapshot(req: SnapshotRequest) -> dict:
    try:
        return service.snapshot(req.name)
    except StoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


# Streamable HTTP MCP transport. The app serves /mcp itself and is mounted at
# the root LAST, so every REST route above matches first and only unmatched
# paths fall through to it. Mounting it at "/mcp" instead would turn a POST to
# the exact "/mcp" into a 307 redirect, which MCP clients do not follow.
app.mount("/", mcp_asgi)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("BIND_HOST", "0.0.0.0"),  # container-internal only
        port=int(os.environ.get("PORT", 8080)),
        log_config=None,
    )
