# SEARCH-SPEC — web search

Free, self-hosted web search for the agent, with a paid fallback that is built
and tested but stays off until you add a key. It costs nothing as shipped.

Operations and troubleshooting: [search/README.md](../search/README.md).

## The problem

OpenClaw's web search takes exactly **one** provider. It has no list and no
failover. Worse, when it auto-detects a provider, any API-keyed one beats
SearXNG, so a stray key in the gateway's environment silently takes over
search.

## The design: failover behind the endpoint

OpenClaw is pinned to its `searxng` provider, but pointed at a small
**shim**, not at SearXNG itself. `make search-config` sets this up, including
installing OpenClaw's SearXNG plugin, which isn't bundled in the image. The shim calls SearXNG,
and if SearXNG fails or returns too little, it asks Perplexity's Search API
and translates the answer into SearXNG's format. OpenClaw never knows.

```
OpenClaw ──▶ search-shim ──▶ SearXNG ──▶ Google, Bing, DuckDuckGo, Brave, …
                 │
                 └─ fallback ─▶ Perplexity Search API   (off without a key)
```

SearXNG has no host port, so only the shim can reach it. The shim publishes
`127.0.0.1:18791` for checks on the server; the agent reaches it over the
Compose network.

## When the shim falls back

Several engines inside SearXNG are the first line of defence. Perplexity is
the second, used when:

- SearXNG can't be reached (refused, DNS, or the 8 s timeout);
- it returns a 5xx, 403 or 429, or a body that isn't valid results;
- it returns no results for a real query, or fewer than 3. This is the
  failure that actually hurts an agent, because it looks like success;
- 4 or more of its engines report as unresponsive.

The shim **never returns a 5xx** to the agent. Without a key, a degraded answer
is passed through as-is, and a hard failure becomes an empty result list. A
`X-Search-Provider` header says who answered.

## Cost guardrails (on even while the fallback is off)

- At most **100 Perplexity calls a day**, counted in a volume so a restart
  can't reset it.
- At least **2 s between fallback calls**, so an agent retry loop can't burn
  through the cap.
- A **15-minute shared cache**, so a repeated query is never paid for twice.
- Logs hold a hash of the query, never the query itself or any secret.

At $5 per 1,000 requests, the worst case is about $15 a month, and only while
SearXNG is broken.

## The one rule that matters

**The Perplexity key goes in `.env.search`, never in the main `.env`.** The
gateway reads the whole main `.env`, and a Perplexity key there would win
auto-detection and bypass the shim and its spend caps. `.env.search` is read
by the shim alone.

To turn the fallback on: put `PERPLEXITY_API_KEY` in `.env.search`, run
`docker compose up -d search-shim`, and check that `/healthz` reports
`"perplexity": "enabled"`. Nothing in OpenClaw changes.

## Two easy ways to break it

1. Pointing OpenClaw at SearXNG directly. Search still works, but failover is
   silently gone. The base URL must stay `http://search-shim:8080`.
2. Putting the Perplexity key in the main `.env` (see above).

## Commands

| Command | What it does |
| --- | --- |
| `make search-config` | Pins OpenClaw to the shim. Run once. |
| `make verify-search` | Shim health, a live search with its provider header, and the SearXNG JSON check |
| `make test-search` | 43 unit tests: every fallback trigger, the guardrails, a mocked Perplexity |
