"""n3ppy search-shim.

Speaks the SearXNG HTTP API to OpenClaw's `searxng` provider while hiding a
provider failover behind the endpoint: SearXNG is the primary, Perplexity's
Search API is the (dormant-by-default) fallback. OpenClaw is configured with
exactly one provider and never learns any of this is happening.

Failover triggers (wikis/SEARCH-SPEC.md): transport failure, HTTP 5xx/403/429, malformed
body, empty results on a non-trivial query, degraded results (< MIN_RESULTS),
or mass engine failure (>= UNRESPONSIVE_THRESHOLD unresponsive engines).

The fallback is gated on PERPLEXITY_API_KEY being set. Cost guardrails —
daily request cap persisted to disk, minimum interval, shared response cache —
are active even while the key is absent.

The request path never returns a 5xx: any failure degrades to a well-formed
empty SearXNG payload, because a malformed response is worse for the agent
than an empty one.
"""

import hashlib
import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlparse

import httpx

# Top-level keys a SearXNG payload carries today. Used only to *build* empty
# and mapped payloads — real SearXNG responses are passed through untouched so
# the shim tolerates upstream adding or removing keys.
def empty_payload(query: str) -> dict:
    return {
        "query": query,
        "results": [],
        "answers": [],
        "corrections": [],
        "infoboxes": [],
        "suggestions": [],
        "unresponsive_engines": [],
    }


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class Config:
    def __init__(self, **overrides):
        self.searxng_upstream = "http://searxng:8080"
        self.searxng_timeout = 8.0
        self.min_results = 3
        self.unresponsive_threshold = 4
        self.cache_ttl_minutes = 15.0
        self.perplexity_api_key = ""
        self.perplexity_api_base = "https://api.perplexity.ai"
        self.perplexity_timeout = 10.0
        self.perplexity_daily_cap = 100
        self.perplexity_min_interval = 2.0
        self.state_dir = "/data"
        self.port = 8080
        self.log_level = "info"
        for key, value in overrides.items():
            if not hasattr(self, key):
                raise TypeError(f"unknown config key: {key}")
            setattr(self, key, value)

    @classmethod
    def from_env(cls) -> "Config":
        env = os.environ.get
        return cls(
            searxng_upstream=env("SEARXNG_UPSTREAM", "http://searxng:8080"),
            searxng_timeout=float(env("SEARXNG_TIMEOUT_SECONDS", "8")),
            min_results=int(env("MIN_RESULTS", "3")),
            unresponsive_threshold=int(env("UNRESPONSIVE_THRESHOLD", "4")),
            cache_ttl_minutes=float(env("CACHE_TTL_MINUTES", "15")),
            perplexity_api_key=env("PERPLEXITY_API_KEY", ""),
            perplexity_api_base=env("PERPLEXITY_API_BASE", "https://api.perplexity.ai"),
            perplexity_timeout=float(env("PERPLEXITY_TIMEOUT_SECONDS", "10")),
            perplexity_daily_cap=int(env("PERPLEXITY_DAILY_REQUEST_CAP", "100")),
            perplexity_min_interval=float(env("PERPLEXITY_MIN_INTERVAL_SECONDS", "2")),
            state_dir=env("SHIM_STATE_DIR", "/data"),
            port=int(env("SHIM_PORT", "8080")),
            log_level=env("LOG_LEVEL", "info"),
        )


# ---------------------------------------------------------------------------
# Structured logging — JSON lines to stdout, never a secret, never a raw query
# ---------------------------------------------------------------------------

logger = logging.getLogger("search-shim")


def log_json(level: int, event: str, **fields) -> None:
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "event": event,
    }
    entry.update(fields)
    logger.log(level, json.dumps(entry, default=str))


def query_hash(query: str) -> str:
    return hashlib.sha256(query.encode("utf-8", "replace")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Health evaluation of a SearXNG response (wikis/SEARCH-SPEC.md)
# ---------------------------------------------------------------------------


def evaluate_searxng(status_code: int, body, query: str, cfg: Config):
    """Classify a SearXNG response. Returns (healthy, reason).

    body is the parsed JSON (any type) or None for transport failure /
    undecodable body. There is no `number_of_results` key in current SearXNG —
    the results array is counted directly.
    """
    if status_code == 0:
        return False, "transport_failure"
    if status_code >= 500 or status_code in (403, 429):
        return False, f"http_{status_code}"
    if not isinstance(body, dict):
        return False, "malformed_body"
    results = body.get("results")
    if not isinstance(results, list):
        return False, "missing_results"
    if len(body.get("unresponsive_engines") or []) >= cfg.unresponsive_threshold:
        return False, "mass_engine_failure"
    if len(results) == 0:
        # Trivial queries (< 3 chars) legitimately return nothing.
        if len(query.strip()) >= 3:
            return False, "empty_results"
        return True, "ok"
    if len(results) < cfg.min_results:
        return False, "degraded_results"
    return True, "ok"


# ---------------------------------------------------------------------------
# Perplexity → SearXNG response mapping (wikis/SEARCH-SPEC.md)
# ---------------------------------------------------------------------------


def map_perplexity(query: str, data: dict) -> dict:
    payload = empty_payload(query)
    for i, item in enumerate(data.get("results") or []):
        payload["results"].append(
            {
                "url": item.get("url", ""),
                "title": item.get("title", ""),
                "content": item.get("snippet", ""),
                "engine": "perplexity",
                "score": round(max(1.0 - i * 0.05, 0.05), 4),
                "publishedDate": item.get("date"),
            }
        )
    return payload


# ---------------------------------------------------------------------------
# Guardrail state
# ---------------------------------------------------------------------------


class DailyCounter:
    """Per-day fallback counter, persisted so a restart cannot reset it."""

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self.day = self._today()
        self.count = 0
        try:
            with open(self.path) as f:
                saved = json.load(f)
            if saved.get("day") == self.day:
                self.count = int(saved.get("count", 0))
        except (OSError, ValueError):
            pass

    @staticmethod
    def _today() -> str:
        return date.today().isoformat()

    def _roll(self) -> None:
        today = self._today()
        if today != self.day:
            self.day, self.count = today, 0

    def value(self) -> int:
        with self.lock:
            self._roll()
            return self.count

    def try_increment(self, cap: int) -> bool:
        with self.lock:
            self._roll()
            if self.count >= cap:
                return False
            self.count += 1
            self._persist()
            return True

    def _persist(self) -> None:
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({"day": self.day, "count": self.count}, f)
            os.replace(tmp, self.path)
        except OSError as exc:
            log_json(logging.WARNING, "counter_persist_failed", error=type(exc).__name__)


class TTLCache:
    def __init__(self, ttl_seconds: float, clock=time.monotonic):
        self.ttl = ttl_seconds
        self.clock = clock
        self.lock = threading.Lock()
        self.entries: dict[str, tuple[float, object]] = {}

    def get(self, key: str):
        with self.lock:
            entry = self.entries.get(key)
            if entry is None:
                return None
            expires, value = entry
            if self.clock() >= expires:
                del self.entries[key]
                return None
            return value

    def set(self, key: str, value) -> None:
        with self.lock:
            now = self.clock()
            # Opportunistic sweep so an agent generating unique queries can't
            # grow the cache without bound.
            if len(self.entries) > 2048:
                self.entries = {k: v for k, v in self.entries.items() if v[0] > now}
            self.entries[key] = (now + self.ttl, value)


def cache_key(params: dict) -> str:
    query = " ".join(params.get("q", "").lower().split())
    rest = sorted(
        (k, v)
        for k, v in params.items()
        if k not in ("q", "format") and v not in ("", None)
    )
    return json.dumps([query, rest])


# ---------------------------------------------------------------------------
# The shim
# ---------------------------------------------------------------------------


class SearchShim:
    def __init__(
        self,
        cfg: Config,
        searxng_client: httpx.Client | None = None,
        perplexity_client: httpx.Client | None = None,
        counter: DailyCounter | None = None,
        clock=time.monotonic,
    ):
        self.cfg = cfg
        self.clock = clock
        self.searxng = searxng_client or httpx.Client(
            base_url=cfg.searxng_upstream, timeout=cfg.searxng_timeout
        )
        self.perplexity = perplexity_client or httpx.Client(
            base_url=cfg.perplexity_api_base, timeout=cfg.perplexity_timeout
        )
        self.cache = TTLCache(cfg.cache_ttl_minutes * 60, clock=clock)
        counter_path = os.path.join(cfg.state_dir, "perplexity_daily.json")
        self.counter = counter or DailyCounter(counter_path)
        self._fallback_lock = threading.Lock()
        self._last_fallback = float("-inf")

    # -- public entry points ------------------------------------------------

    def search(self, params: dict) -> tuple[dict, str]:
        """Handle one /search request. Returns (payload, provider).

        provider is "searxng" or "perplexity" — the X-Search-Provider value.
        Never raises.
        """
        try:
            return self._search(params)
        except Exception as exc:  # never crash the request path
            log_json(
                logging.ERROR,
                "unhandled_exception",
                error=type(exc).__name__,
                detail=str(exc)[:200],
            )
            return empty_payload(params.get("q", "")), "searxng"

    def healthz(self) -> dict:
        try:
            resp = self.searxng.get("/healthz", timeout=3)
            searxng_state = "ok" if resp.status_code == 200 else "down"
        except httpx.HTTPError:
            searxng_state = "down"
        return {
            "searxng": searxng_state,
            "perplexity": "enabled" if self.cfg.perplexity_api_key else "dormant",
            "fallbacks_24h": self.counter.value(),
        }

    def close(self) -> None:
        self.searxng.close()
        self.perplexity.close()

    # -- internals ------------------------------------------------------------

    def _search(self, params: dict) -> tuple[dict, str]:
        query = params.get("q", "")
        key = cache_key(params)
        cached = self.cache.get(key)
        if cached is not None:
            return cached

        status, body = self._query_searxng(params)
        healthy, reason = evaluate_searxng(status, body, query, self.cfg)
        if healthy:
            result = (body, "searxng")
            self.cache.set(key, result)
            return result

        log_json(
            logging.WARNING,
            "searxng_unhealthy",
            reason=reason,
            status=status,
            query_hash=query_hash(query),
        )

        fallback = self._try_fallback(query, reason)
        if fallback is not None:
            result = (fallback, "perplexity")
            self.cache.set(key, result)
            return result

        # Serve the degraded SearXNG response if it is at least well-formed;
        # otherwise a valid empty payload. Not cached, so recovery is immediate.
        if isinstance(body, dict) and isinstance(body.get("results"), list):
            return body, "searxng"
        return empty_payload(query), "searxng"

    def _query_searxng(self, params: dict):
        """Returns (status_code, parsed_body). status 0 = transport failure."""
        forward = {k: v for k, v in params.items()}
        forward["format"] = "json"
        try:
            resp = self.searxng.get("/search", params=forward)
        except httpx.HTTPError as exc:
            log_json(
                logging.WARNING, "searxng_transport_error", error=type(exc).__name__
            )
            return 0, None
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, None

    def _try_fallback(self, query: str, trigger_reason: str):
        """Returns a mapped SearXNG-shaped payload, or None if the fallback is
        dormant, capped, rate-limited, or itself failed."""
        cfg = self.cfg
        if not cfg.perplexity_api_key:
            log_json(
                logging.WARNING,
                "fallback_skipped: no_api_key",
                trigger=trigger_reason,
                query_hash=query_hash(query),
            )
            return None

        with self._fallback_lock:
            now = self.clock()
            if now - self._last_fallback < cfg.perplexity_min_interval:
                log_json(
                    logging.WARNING,
                    "fallback_skipped: min_interval",
                    trigger=trigger_reason,
                    query_hash=query_hash(query),
                )
                return None
            if not self.counter.try_increment(cfg.perplexity_daily_cap):
                log_json(
                    logging.ERROR,
                    "fallback_skipped: daily_cap_reached",
                    cap=cfg.perplexity_daily_cap,
                    trigger=trigger_reason,
                    query_hash=query_hash(query),
                )
                return None
            self._last_fallback = now

        started = time.monotonic()
        try:
            resp = self.perplexity.post(
                "/search",
                json={
                    "query": query,
                    "max_results": 10,
                    # Flat $5/1k requests regardless of context size — "low"
                    # is for latency/payload, not cost. Spend is controlled by
                    # the daily cap.
                    "search_context_size": "low",
                },
                headers={"Authorization": f"Bearer {cfg.perplexity_api_key}"},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            log_json(
                logging.ERROR,
                "fallback_failed",
                error=type(exc).__name__,
                trigger=trigger_reason,
                query_hash=query_hash(query),
            )
            return None

        payload = map_perplexity(query, data)
        log_json(
            logging.INFO,
            "fallback_used",
            trigger=trigger_reason,
            query_hash=query_hash(query),
            latency_ms=round((time.monotonic() - started) * 1000, 1),
            results=len(payload["results"]),
            daily_count=self.counter.value(),
        )
        return payload


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------


class ShimHandler(BaseHTTPRequestHandler):
    shim: SearchShim = None  # injected at startup
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/healthz":
                self._send_json(200, self.shim.healthz())
            elif parsed.path == "/search":
                params = dict(parse_qsl(parsed.query, keep_blank_values=True))
                payload, provider = self.shim.search(params)
                self._send_json(200, payload, provider=provider)
            else:
                self._send_json(404, {"error": "not found"})
        except Exception as exc:  # belt and braces: never a 5xx
            log_json(
                logging.ERROR, "handler_exception", error=type(exc).__name__
            )
            try:
                self._send_json(200, empty_payload(""), provider="searxng")
            except OSError:
                pass  # client went away

    def _send_json(self, status: int, payload: dict, provider: str | None = None):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if provider:
            self.send_header("X-Search-Provider", provider)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 — stdlib signature
        pass  # default access log is unstructured noise; log_json covers it


def main() -> None:
    cfg = Config.from_env()
    logging.basicConfig(
        stream=sys.stdout,
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(message)s",
    )
    os.makedirs(cfg.state_dir, exist_ok=True)
    shim = SearchShim(cfg)
    ShimHandler.shim = shim
    server = ThreadingHTTPServer(("0.0.0.0", cfg.port), ShimHandler)

    def shutdown(signum, frame):
        log_json(logging.INFO, "shutdown", signal=signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    log_json(
        logging.INFO,
        "startup",
        port=cfg.port,
        searxng_upstream=cfg.searxng_upstream,
        perplexity="enabled" if cfg.perplexity_api_key else "dormant",
        daily_cap=cfg.perplexity_daily_cap,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
        shim.close()


if __name__ == "__main__":
    main()
