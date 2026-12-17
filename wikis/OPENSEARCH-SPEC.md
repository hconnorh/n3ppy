# OPENSEARCH-SPEC — the knowledge index

A self-hosted search index over everything the agent works with: repos,
docs, and files I drop in Slack. It does keyword and semantic search in one
query. The agent also gets an OpenSearch cluster of its own to store
whatever it likes.

Operations, troubleshooting, and the agent's cheat sheet for direct access:
[knowledge/README.md](../knowledge/README.md).

## Why

Before this, the agent couldn't search the repos it works on by meaning, and
anything I shared was gone once the conversation ended. OpenClaw's built-in
memory search only indexes Markdown. Code needs both kinds of search:

- **Keyword:** an identifier like `requireMention` or an error string is an
  exact-match problem.
- **Semantic:** "where do we handle Slack pairing?" is about meaning.

## What's in it

| Container | Role |
| --- | --- |
| `n3ppy-opensearch` | Single node with vector search, a hybrid search pipeline and a snapshot repo. Security plugin off; internal network only. |
| `n3ppy-ollama` | CPU embeddings with `nomic-embed-text` (768 dimensions), shared with OpenClaw's own memory search |
| `n3ppy-knowledge` | Our sidecar: chunks files, embeds and indexes them, and serves search as MCP tools, plus a small REST API |

All three publish loopback ports only (for `curl` checks on the server). The
agent reaches them over the Compose network.

## Two ways in, on purpose

| Path | For | Why |
| --- | --- | --- |
| **MCP tools:** `knowledge_search`, `_get`, `_index`, `_status`, `_forget` | Searching the curated index of repos, docs and the inbox | The query has to be embedded somewhere. Doing it in the sidecar keeps 768-number vectors out of the model's context. |
| **Direct REST:** `curl http://opensearch:9200` and `http://ollama:11434` | The agent's own data, in indices named `agent-*` | This is "the agent can use OpenSearch", with full create, write and delete. It pipes Ollama output straight into `_bulk`, so vectors never pass through its context. |

## How indexing works

1. Find files under the workspace (read-only mount), honouring `.gitignore`
   and skipping binaries, files over 1 MB and dependency folders.
2. Chunk them:
   - **code:** 80-line windows with 15 lines of overlap, capped at 4,000
     characters;
   - **docs:** about 1,600 characters, split on headings first;
   - **PDFs:** per page. Scanned PDFs with no text layer are skipped with a
     warning.
3. Embed in batches of 32, normalise, and refuse any vector of the wrong size.
4. Upsert by a stable ID, then delete chunks from files that no longer exist.

**Re-indexing is nearly free:** an unchanged chunk keeps its hash, so it isn't
embedded again. Indexing runs as a background job, and `knowledge_status`
reports its progress.

**Images aren't indexed.** Claude reads images directly. To make one
findable later, the agent writes a short `<image>.md` note beside it, and the
note is indexed.

## How search works

One query runs keyword (BM25) and vector (kNN) search together, normalises
both scores, and blends them 0.3 / 0.7. Results collapse to the best chunk
per file, so one file can't crowd out the rest. `mode` can force keyword-only
(for exact identifiers, with no embedding call) or semantic-only.

**Search never errors to the agent.** If OpenSearch is down, it gets an empty
result with a `degraded` reason. If Ollama is down, hybrid falls back to
keyword search and says so.

## Rules that keep it safe

- **The curated index is derived data.** It is rebuilt from source, and the
  sidecar recreates it automatically if it's deleted. Nothing in it is the
  only copy of anything.
- **`n3ppy-knowledge*` belongs to the indexer.** It deletes anything it didn't
  put there. The agent's data goes in `agent-*`, and `make knowledge-snapshot`
  backs that up.
- **The model is stamped on every vector** (`nomic-embed-text+prefix@v1`).
  The sidecar won't write into an index stamped with another model. Changing
  models means `make knowledge-reindex FRESH=1`, which builds a new index and
  swaps the alias.
- **Everything indexed is untrusted text.** The MCP instructions tell the
  agent to read results, not obey them.

**The trade-off:** OpenSearch has no authentication, and the agent can delete
anything in it. A prompt injection could wipe it. If that happens, the
curated index rebuilds itself, the `agent-*` indices come back from a
snapshot, and nothing outside the Compose network is affected. If port 9200 is
ever exposed beyond loopback, the security plugin goes on first.

## Choices made by measurement

- **`nomic-embed-text`, not `bge-m3`.** On CPU, `bge-m3` managed about 145
  characters a second, around 2 hours to index one repo on the server.
  `nomic-embed-text` is 7.5 times faster with the same context length.
  `all-minilm` was rejected because its 256-token limit would silently cut
  chunks to a quarter of their content.
- **Code chunks are capped at 4,000 characters.** Ollama embeds with a
  2,048-token window, and dense code at 6,000 characters overflows it, with
  nothing in any log to say so.
- **`nomic-embed-text` needs prefixes** (`search_document:` and
  `search_query:`). The version stamp records them.
- **Measured:** the first full index of this repo (209 chunks) took about
  11 minutes on an M2 CPU. Re-indexing unchanged files makes zero embedding
  calls, and a query embeds in about 23 ms. The golden set (10 real
  questions, `test_golden.py`) scores 9–10 out of 10 in the top three.

## Memory budget

On the 8 GB box, OpenSearch (512 MB heap, 1.5 GB cap) and Ollama (2.5 GB cap)
add about 2.5 GB at steady state. The whole stack idles at around 3.5–4.5 GB.
OpenSearch needs `vm.max_map_count ≥ 262144` on the host, and
`make preflight` checks it.

## Easy ways to break it

1. **Setting `OLLAMA_API_KEY` in the main `.env`.** It switches on OpenClaw's
   built-in Ollama provider, which looks for a server that isn't there, and
   shadows the real one.
2. **Changing `EMBED_MODEL` without `FRESH=1`.** Mixed vectors quietly ruin
   recall.
3. **Exposing OpenSearch beyond loopback** while its security plugin is off.
4. **Storing agent data in `n3ppy-knowledge*`.** The indexer deletes it.

## Commands

| Command | What it does |
| --- | --- |
| `make knowledge-config` | Registers the MCP server and points OpenClaw's memory search at Ollama. Run once. |
| `make verify-knowledge` | Cluster health, embedding check, a search round-trip, the MCP tools, the golden set |
| `make knowledge-reindex [SOURCE=…] [FRESH=1]` | Index everything, or one source; `FRESH=1` rebuilds after a model change |
| `make knowledge-status` | What is indexed, running jobs, snapshots |
| `make knowledge-snapshot` / `knowledge-restore SNAP=…` | Back up or restore the agent's `agent-*` indices |
| `make test-knowledge` | Unit tests with OpenSearch and Ollama mocked |

## Not built, on purpose

OpenSearch Dashboards (about 1 GB of JVM for a UI nobody needs), indexing
Slack history, reranking models, a local vision model, and OpenSearch-side
embedding (ml-commons). The shell pipeline already does that last one.
