# Web search — SearXNG primary, Perplexity failover (dormant)

Self-hosted web search for the n3ppy agent. $0/month in the default
configuration.

OpenClaw's web search tool accepts exactly **one** provider — there is no
fallback key and no failover between providers. So the failover lives behind
the endpoint instead: OpenClaw's `searxng` provider points at a small **shim**
(`search-shim`), which proxies to the real SearXNG and, when SearXNG is down
*or silently degraded*, translates the query to Perplexity's Search API and
maps the response back into SearXNG's JSON shape. OpenClaw never knows.

```
n3ppy (OpenClaw gateway)
     │  tools.web.search.provider = "searxng"
     │  baseUrl = http://search-shim:8080
     ▼
┌─────────────────┐   primary    ┌──────────────┐
│  search-shim    │─────────────▶│   SearXNG    │──▶ Google / Bing / DDG / Brave / …
│  :8080          │              └──────────────┘
│  (127.0.0.1:    │   fallback   ┌──────────────────────────┐
│   18791 on host)│─ ─ ─ ─ ─ ─ ─▶│ api.perplexity.ai/search │  (dormant: no key = disabled)
└─────────────────┘              └──────────────────────────┘
```

**Today's state:** the Perplexity path is fully implemented and unit-tested
against a mock, but dormant — no account, no key, no billing. Arming it later
is one env var (§ "Enabling Perplexity later").

## Layout

```
search/
├── searxng/
│   ├── settings.yml      # json format enabled (without it: 403), engines, no limiter
│   └── limiter.toml      # relaxed botdetection, only relevant if limiter re-enabled
└── shim/
    ├── main.py           # the whole shim: failover triggers + cost guardrails
    ├── test_shim.py      # unit tests incl. mocked Perplexity (make test-search)
    ├── requirements.txt
    └── Dockerfile
```

Both services are part of the main `docker-compose.yml`. SearXNG publishes
**no host port** (shim-only access over the compose network); the shim
publishes `127.0.0.1:18791` for on-server curl checks only.

## Bring-up

```bash
# .env needs SEARXNG_SECRET (openssl rand -hex 32) — preflight enforces it
make build && make up            # or: docker compose up -d searxng search-shim
make search-config               # one-time: pins OpenClaw to searxng via the shim
make verify-search               # healthz, live search + provider header, 403 check
make test-search                 # shim unit tests in a throwaway container
```

`.env.search` (from `.env.search.example`) is optional — without it the shim
runs on defaults with the fallback dormant.

### The two easiest ways to break this later

1. **Pointing OpenClaw at SearXNG directly.** It works — and silently disables
   all failover. The `baseUrl` must stay `http://search-shim:8080`.
2. **Putting `PERPLEXITY_API_KEY` in the main `.env`.** The n3ppy container
   consumes the whole `.env` via `env_file`, and any API-keyed provider
   outranks SearXNG in OpenClaw's auto-detection — the key would hijack search
   and bypass the shim (and its spend caps) entirely. The key belongs in
   `.env.search`, which only the shim reads. (`make search-config` also pins
   `provider` explicitly as a second line of defence.)

## How failover decides (shim)

The shim falls through to Perplexity when SearXNG is unreachable, returns
5xx/403/429, returns a malformed body, or — the cases that actually hurt an
autonomous agent — is *silently degraded*: zero results for a non-trivial
query, fewer than `MIN_RESULTS` (3) results, or `UNRESPONSIVE_THRESHOLD` (4)+
upstream engines down. Engine redundancy inside SearXNG (Google, Bing, DDG,
Brave, Startpage, Mojeek, Wikipedia) is the first line of failover; Perplexity
is the second.

With the fallback dormant, a degraded SearXNG response is served as-is and a
hard failure becomes a valid empty `results: []` payload — the shim never
returns a 5xx to the agent, and every skip logs `fallback_skipped: no_api_key`:

```bash
docker logs n3ppy-search-shim | grep fallback_skipped
```

## Cost guardrails (active even while dormant)

| Guardrail | Default | Notes |
|---|---|---|
| Daily request cap | 100/day | persisted in the `search-shim-state` volume — a restart can't reset it; on breach: ERROR log, degraded response served |
| Min interval | 2s | protection against tight agent retry loops |
| Response cache | 15 min TTL | both providers — a repeated query never bills twice |

Every fallback logs one structured line: query *hash* (never the raw query),
trigger reason, latency, running daily count.

## Enabling Perplexity later

1. Get an API key, put it in `.env.search`: `PERPLEXITY_API_KEY=pplx-...`
2. `docker compose up -d search-shim` (recreates with the new env)
3. Verify: `curl -s http://127.0.0.1:18791/healthz` → `"perplexity": "enabled"`

No OpenClaw config change, no gateway restart. **Cost at defaults:** the
Search API bills a flat $5/1,000 requests; the 100/day cap makes the worst
case ≈ **$15/month** — and it only bills at all while SearXNG is unhealthy.
Tune with `PERPLEXITY_DAILY_REQUEST_CAP`.

To test the armed path without spending money, point `PERPLEXITY_API_BASE` in
`.env.search` at a local mock returning `{"results": [{"title", "url",
"snippet", "date"}]}` and set a dummy key.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `verify-search` shows 403 on the direct check | `formats:` in `settings.yml` lost its `json` entry — it looks like auth, it isn't |
| `healthz` says `searxng: down` | `docker logs n3ppy-searxng`; the agent still gets well-formed (empty) responses meanwhile |
| Search works but no fallback on outage | OpenClaw pointed at SearXNG directly, or key in the wrong env file — see "easiest ways to break this" |
| Junk/few results, no outage | check `unresponsive_engines` in a direct query — engines being captcha'd; the degraded-results trigger covers this once Perplexity is armed |
