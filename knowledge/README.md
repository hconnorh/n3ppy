# Knowledge tier — OpenSearch + Ollama

Hybrid (BM25 + vector) search over the agent's workspace, plus a general-purpose
OpenSearch cluster the agent drives itself. Design: [wikis/OPENSEARCH-SPEC.md](../wikis/OPENSEARCH-SPEC.md).
Deploy steps: [docs/SETUP.md](../docs/SETUP.md) §9.

```
n3ppy (gateway) ──MCP──▶ knowledge:8080/mcp   knowledge_search / _get / _index / _status / _forget
       │                      │
       │                      ├── embed ──▶ ollama:11434      (nomic-embed-text, 768-d)
       │                      └── index ──▶ opensearch:9200   n3ppy-knowledge-v1 (alias n3ppy-knowledge)
       │
       └──curl──▶ opensearch:9200  full CRUD, agent-owned agent-* indices
                  ollama:11434     embeddings for those indices
```

Everything is on the compose network. The three published ports are **loopback
only** (`18792` sidecar, `18793` OpenSearch, `18794` Ollama) and exist for
on-server `curl` checks — nothing here faces the tailnet.

## Layout

```
knowledge/
├── opensearch/
│   ├── index-template.json   # mappings + settings (knn, code analyser)
│   └── search-pipeline.json  # n3ppy-hybrid: min_max normalise, weighted mean
└── sidecar/
    ├── main.py       # FastAPI REST + the MCP app mounted at /mcp
    ├── mcp_tools.py  # the five tools + the agent-facing instructions
    ├── service.py    # one implementation behind both surfaces; job queue
    ├── indexer.py    # discover → chunk → embed → upsert → stale-delete
    ├── chunk.py      # path allowlist, discovery, code/doc/pdf chunkers
    ├── embed.py      # Ollama client: batching, L2 norm, dimension guard
    ├── store.py      # OpenSearch REST: ensure_index, bulk, hybrid query
    └── test_*.py     # unit (mocked) + test_golden.py (live-only)
```

## Bring-up

```bash
make build && make up          # first run pulls ~4GB of images + the model
make wait                      # gates on opensearch, ollama, knowledge
make knowledge-config          # register the MCP server, point memory search at ollama
make verify-knowledge          # health, embed smoke, search round-trip, golden set
make test-knowledge            # unit tests in a throwaway container
```

`.env.knowledge` (from `.env.knowledge.example`) is optional — chunking and
search tunables only, with defaults applied when absent.

## Operations

| Command | What |
| --- | --- |
| `make knowledge-status` | counts per source/kind, recent jobs, every index (incl. `agent-*`), snapshots |
| `make knowledge-reindex [SOURCE=repos/x]` | index a path; unchanged chunks are skipped |
| `make knowledge-reindex FRESH=1` | rebuild from scratch — the **only** correct way to change embedding model |
| `make knowledge-snapshot` | snapshot all indices (weekly, next to `make prune`) |
| `make knowledge-restore SNAP=<name> [INDICES=agent-*]` | restore from a snapshot (prompts first) |
| `make models-pull` | re-pull the embedding model |

`/healthz` reports each subsystem separately: OpenSearch reachability + whether
the index, pipeline and snapshot repo exist; Ollama reachability + whether the
model is pulled; the embed model stamp; and whether each index root is readable.
It returns 503 when a backend is down — that is a **report**, not a reason to
restart the container, which is why the Docker healthcheck probes `/livez`.

## Two categories of data — keep them apart

| | Curated index | Agent-owned |
| --- | --- | --- |
| Indices | `n3ppy-knowledge*` | `agent-*` |
| Written by | the sidecar only | the agent, over plain REST |
| If lost | reindex from source — costs time, loses nothing | **gone**, unless snapshotted |
| Backed up | no (derived) | `make knowledge-snapshot` |

The sidecar **stale-deletes** anything in `n3ppy-knowledge*` it did not index,
so agent data written there silently disappears on the next run. That is the
single most important convention in this directory.

## The agent's direct-REST cheat sheet

No tool needed — `curl` from the agent's own shell. There is no `jq` in the
gateway image; use `python3`.

```bash
# Create an index. replicas: 0 — single node, or health sits yellow forever.
curl -s -XPUT http://opensearch:9200/agent-notes -H 'Content-Type: application/json' -d '{
  "settings": {"index": {"number_of_replicas": 0}},
  "mappings": {"properties": {
    "text": {"type": "text"},
    "created": {"type": "date"},
    "embedding": {"type": "knn_vector", "dimension": 768, "space_type": "cosinesimil",
                  "method": {"name": "hnsw", "engine": "lucene"}}}}}'

# Write a document WITH an embedding, without the vector ever entering context:
# nomic-embed-text is asymmetric — corpus text gets "search_document: ".
python3 - <<'PY'
import json, urllib.request
def post(url, body):
    req = urllib.request.Request(url, json.dumps(body).encode(),
                                 {'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(req))

text = "decided to pin opensearch to 3.8.0"
vec = post('http://ollama:11434/api/embed',
           {'model': 'nomic-embed-text', 'input': ['search_document: ' + text]})['embeddings'][0]
print(post('http://opensearch:9200/agent-notes/_doc?refresh=true',
           {'text': text, 'created': '2026-08-25', 'embedding': vec}))
PY

# Query it — queries get "search_query: " instead.
python3 - <<'PY'
import json, urllib.request
def post(url, body):
    req = urllib.request.Request(url, json.dumps(body).encode(),
                                 {'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(req))

vec = post('http://ollama:11434/api/embed',
           {'model': 'nomic-embed-text', 'input': ['search_query: which version did we pin']})['embeddings'][0]
res = post('http://opensearch:9200/agent-notes/_search',
           {'size': 3, '_source': {'excludes': ['embedding']},
            'query': {'knn': {'embedding': {'vector': vec, 'k': 10}}}})
print([h['_source']['text'] for h in res['hits']['hits']])
PY

# Aggregate, no vectors involved
curl -s -XPOST http://opensearch:9200/agent-notes/_search -H 'Content-Type: application/json' \
  -d '{"size":0,"aggs":{"per_day":{"date_histogram":{"field":"created","calendar_interval":"day"}}}}'
```

The `n3ppy-hybrid` pipeline is reusable on your own indices: add
`?search_pipeline=n3ppy-hybrid` to a search whose query is a `hybrid` clause
with a BM25 and a kNN sub-query.

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `make wait` times out on `n3ppy-opensearch` | `vm.max_map_count` below 262144 — `make preflight` now fails on this. See docs/SETUP.md §5 |
| cluster status yellow, never green | an index was created with replicas > 0 on this single node — set `number_of_replicas: 0` |
| snapshot repo missing in `/healthz` | the snapshots volume is root-owned; `opensearch-init` chowns it — check it exited 0 |
| indexing job `failed` with `EmbedModelMismatch` | the index was built by a different embedder. `make knowledge-reindex FRESH=1`, never an in-place swap |
| search returns `degraded: opensearch_unreachable` | OpenSearch is down; the agent still gets a well-formed empty result. `docker logs n3ppy-opensearch` |
| search returns `degraded: ollama_unreachable` | Ollama is down; search silently fell back to keyword-only, which still answers most questions |
| `memory_search` reports *unavailable* | Ollama unreachable — an explicitly configured provider fails closed by design rather than quietly dropping to keyword-only. If `memory status --deep` says `ECONNREFUSED 127.0.0.1:11434`, the endpoint override is missing: `memorySearch.remote.baseUrl` must be set as well as the provider's own `baseUrl` (`make knowledge-config` sets both) |
| indexing is slow | expected on CPU. See "Indexing throughput" below |
| an image is not searchable | images are not indexed by design (no VLM — Claude reads them natively). The agent writes a sibling `<image>.md` note; that gets indexed |
| agent data vanished | it was written into `n3ppy-knowledge*` and stale-deleted. Use `agent-*` |

## Indexing throughput — set expectations

Embedding runs on CPU, and it is the slow part of the whole system. Measured on
an M2 (8 threads, no GPU passthrough in Docker), indexing this repo — 209
chunks, ~340 k characters:

| Model | Dim | Full index | Query embed |
| --- | --- | --- | --- |
| `nomic-embed-text` (current) | 768 | ~20–30 min | ~23 ms |
| `bge-m3` (rejected) | 1024 | ~39 min+ | ~90 ms |

**Search is unaffected** — a query is one short string, tens of milliseconds.
Only bulk indexing is slow, it runs in the background, and re-indexing an
unchanged tree makes zero embedding calls (skip-by-hash). Index a repo once and
forget about it.

`bge-m3` was the spec's original choice and was rejected on measurement:
An earlier project can afford it only because its Ollama has a Metal GPU. Neither this
container nor the server has one.
