"""Golden set — the retrieval quality gate.

Live-only: needs a populated index, so it self-skips without KNOWLEDGE_URL and
is not part of `make test-knowledge`. `make verify-knowledge` runs it.

PREREQUISITE: every query below is about THIS repo's own content (Makefile,
wikis/SEARCH-SPEC.md, health/app.py, ...), so it needs n3ppy's own source
indexed as `source: "repo:n3ppy"` before it can pass. That is not automatic —
on a fresh install nothing has been indexed yet. Seed it once:
    mkdir -p sandbox/workspace/repos/n3ppy
    git archive --format=tar HEAD | tar -x -C sandbox/workspace/repos/n3ppy
    curl -XPOST 127.0.0.1:18792/index -d '{"path":"repos/n3ppy","source":"repo:n3ppy"}'
The `require_a_populated_index` fixture
below catches an empty index and fails with this exact instruction rather than
reporting a false 0% recall score.

This is the only thing standing between "the weights are tuned" and "the
weights are guessed" (a lesson from an earlier project: build the golden set first).
When it fails on a POPULATED index, tune HYBRID_WEIGHTS / chunking against it
— do NOT lower the threshold to make it pass, or the gate stops meaning
anything.

Queries are phrased the way the operator would actually ask, and the expectations
are files they would accept as correct answers. Each case passes if ANY expected
path appears in the top 3 collapsed hits.
"""

import os

import httpx
import pytest

KNOWLEDGE_URL = os.environ.get("KNOWLEDGE_URL")
TOP_N = 3
THRESHOLD = 0.8  # 8/10

pytestmark = pytest.mark.skipif(
    not KNOWLEDGE_URL, reason="live-only: set KNOWLEDGE_URL (make verify-knowledge)"
)

# (query, mode, [any of these paths in the top 3])
GOLDEN = [
    (
        "where is the web search provider pinned",
        "hybrid",
        ["Makefile", "wikis/SEARCH-SPEC.md", "search/README.md"],
    ),
    (
        "how does the health sidecar authenticate requests",
        "hybrid",
        ["health/app.py", "health/test_app.py"],
    ),
    (
        "why is the perplexity key kept out of the main env file",
        "hybrid",
        ["wikis/SEARCH-SPEC.md", "search/README.md", ".env.search.example"],
    ),
    (
        "requireMention",
        "keyword",
        ["Makefile", "docs/SETUP.md"],
    ),
    (
        "what stops the agent from reaching the docker socket",
        "hybrid",
        ["wikis/SPEC.md", "README.md", "docker-compose.yml"],
    ),
    (
        "how do I roll back a broken upgrade",
        "hybrid",
        ["README.md", "docs/SETUP.md", "deploy/reborn.sh", "docker-compose.yml"],
    ),
    (
        "what happens when searxng returns too few results",
        "hybrid",
        ["search/shim/main.py", "wikis/SEARCH-SPEC.md", "search/README.md"],
    ),
    (
        "vm.max_map_count",
        "keyword",
        ["Makefile", "docs/SETUP.md", "wikis/OPENSEARCH-SPEC.md"],
    ),
    (
        "which container runs as root and why is that accepted",
        "hybrid",
        ["wikis/OPENSEARCH-SPEC.md", "docker-compose.yml"],
    ),
    (
        "how are agent commits attributed to my github account",
        "hybrid",
        ["Makefile", ".env.example", "deploy/repos-sync.sh"],
    ),
]


def _corpus_size() -> int:
    resp = httpx.get(f"{KNOWLEDGE_URL}/status", timeout=60)
    resp.raise_for_status()
    return int(resp.json().get("total") or 0)


@pytest.fixture(scope="module", autouse=True)
def require_a_populated_index():
    """Refuse to score retrieval against an empty index.

    Without this the suite reports "0/10 — tune HYBRID_WEIGHTS", which is the
    wrong diagnosis and sends you to edit weights that are fine. An empty
    index means nothing has been indexed yet, or the index was just rebuilt
    (FRESH=1 / a manual DELETE) and not refilled.
    """
    total = _corpus_size()
    if total == 0:
        pytest.fail(
            "the index is EMPTY (0 documents) — this is not a retrieval problem.\n"
            "        Index something first, then re-run:\n"
            "          curl -XPOST 127.0.0.1:18792/index -H 'Content-Type: application/json' \\\n"
            "            -d '{\"path\":\"repos/n3ppy\",\"source\":\"repo:n3ppy\"}'\n"
            "        Watch it with: make knowledge-status  (~11 min for this repo on CPU)",
            pytrace=False,
        )


def _search(query: str, mode: str) -> list[str]:
    resp = httpx.post(
        f"{KNOWLEDGE_URL}/search",
        json={"query": query, "k": 10, "mode": mode},
        timeout=120,
    )
    resp.raise_for_status()
    body = resp.json()
    assert not body.get("degraded"), f"backend degraded: {body.get('degraded')}"
    # This file quotes every golden query verbatim, so when the fixture is the
    # n3ppy repo itself it matches its own questions and crowds out the real
    # answers. Excluding it keeps the gate measuring retrieval, not self-echo.
    return [h["path"] for h in body["hits"] if not h["path"].endswith("test_golden.py")]


def test_recall_at_3_meets_the_threshold():
    """The gate. Deliberately ONE test over all queries, not one test each.

    An individual miss is tuning input, not a build failure — retrieval is
    statistical, and a per-query hard assertion would turn one hard question
    into a red build while 9/10 working goes unremarked. The aggregate is what
    means something. Every query's result is printed either way, so a
    regression still names itself.
    """
    hits = 0
    misses = []
    for query, mode, expected in GOLDEN:
        top = _search(query, mode)[:TOP_N]
        ok = any(any(e in p for e in expected) for p in top)
        hits += ok
        print(f"  {'ok  ' if ok else 'MISS'} {query[:52]:52s} -> {[p.rsplit('/', 1)[-1] for p in top]}")
        if not ok:
            misses.append((query, expected, top))

    score = hits / len(GOLDEN)
    print(f"\ngolden recall@{TOP_N}: {hits}/{len(GOLDEN)} = {score:.0%} "
          f"(threshold {THRESHOLD:.0%}, corpus {_corpus_size()} docs)")
    assert score >= THRESHOLD, (
        f"recall@{TOP_N} {score:.0%} < {THRESHOLD:.0%} over {_corpus_size()} indexed docs — "
        f"tune HYBRID_WEIGHTS or chunking, do not lower the threshold. Misses: {misses}"
    )
