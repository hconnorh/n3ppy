"""Unit tests for the search shim — the fallback trigger conditions, the cost
guardrails, and the mocked-Perplexity fallback path."""

import json

import httpx
import pytest

from main import (
    Config,
    DailyCounter,
    SearchShim,
    cache_key,
    empty_payload,
    evaluate_searxng,
    map_perplexity,
)

QUERY = "openclaw agent"


def searxng_body(n_results, unresponsive=0, **extra):
    body = empty_payload(QUERY)
    body["results"] = [
        {
            "url": f"https://example.com/{i}",
            "title": f"result {i}",
            "content": f"snippet {i}",
            "engine": "google",
            "score": 1.0 - i * 0.1,
            "publishedDate": None,
        }
        for i in range(n_results)
    ]
    body["unresponsive_engines"] = [["engine", "timeout"]] * unresponsive
    body.update(extra)
    return body


PERPLEXITY_BODY = {
    "results": [
        {
            "title": "Perplexity result",
            "url": "https://example.org/a",
            "snippet": "a snippet",
            "date": "2026-08-01",
        },
        {"title": "Second", "url": "https://example.org/b", "snippet": "b"},
    ]
}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_shim(
    tmp_path,
    searxng_handler,
    perplexity_handler=None,
    clock=None,
    **cfg_overrides,
):
    cfg_overrides.setdefault("perplexity_min_interval", 0)
    cfg = Config(state_dir=str(tmp_path), **cfg_overrides)
    searxng = httpx.Client(
        transport=httpx.MockTransport(searxng_handler), base_url="http://searxng:8080"
    )
    perplexity = httpx.Client(
        transport=httpx.MockTransport(
            perplexity_handler or (lambda req: httpx.Response(200, json=PERPLEXITY_BODY))
        ),
        base_url="https://api.perplexity.ai",
    )
    return SearchShim(cfg, searxng, perplexity, clock=clock or FakeClock())


def searxng_ok(request):
    return httpx.Response(200, json=searxng_body(5))


def searxng_down(request):
    raise httpx.ConnectError("connection refused")


# ---------------------------------------------------------------------------
# Fallback trigger matrix (evaluate_searxng)
# ---------------------------------------------------------------------------

CFG = Config()


@pytest.mark.parametrize(
    "status,body,query,healthy,reason",
    [
        (200, searxng_body(5), QUERY, True, "ok"),
        (0, None, QUERY, False, "transport_failure"),
        (500, None, QUERY, False, "http_500"),
        (502, {"results": []}, QUERY, False, "http_502"),
        (403, None, QUERY, False, "http_403"),  # json format disabled
        (429, None, QUERY, False, "http_429"),  # rate limited
        (200, None, QUERY, False, "malformed_body"),  # non-JSON body
        (200, "not a dict", QUERY, False, "malformed_body"),
        (200, {"answers": []}, QUERY, False, "missing_results"),
        (200, {"results": "nope"}, QUERY, False, "missing_results"),
        (200, searxng_body(0), QUERY, False, "empty_results"),
        (200, searxng_body(0), "ab", True, "ok"),  # trivial query, empty is fine
        (200, searxng_body(1), QUERY, False, "degraded_results"),
        (200, searxng_body(2), QUERY, False, "degraded_results"),
        (200, searxng_body(3), QUERY, True, "ok"),
        (200, searxng_body(5, unresponsive=4), QUERY, False, "mass_engine_failure"),
        (200, searxng_body(5, unresponsive=3), QUERY, True, "ok"),
    ],
)
def test_trigger_matrix(status, body, query, healthy, reason):
    got_healthy, got_reason = evaluate_searxng(status, body, query, CFG)
    assert (got_healthy, got_reason) == (healthy, reason)


def test_no_number_of_results_dependency():
    # Current SearXNG has no `number_of_results` key; health must come from
    # counting the array, and a legacy key must not confuse the evaluation.
    body = searxng_body(5, number_of_results=0)
    assert evaluate_searxng(200, body, QUERY, CFG) == (True, "ok")


# ---------------------------------------------------------------------------
# Primary path
# ---------------------------------------------------------------------------


def test_healthy_passthrough_untouched(tmp_path):
    # Unknown top-level keys must survive — pass through, don't reconstruct.
    body = searxng_body(4, some_future_key={"x": 1})
    shim = make_shim(tmp_path, lambda req: httpx.Response(200, json=body))
    payload, provider = shim.search({"q": QUERY, "format": "json"})
    assert provider == "searxng"
    assert payload == body
    assert payload["some_future_key"] == {"x": 1}


def test_forwards_params_and_forces_json(tmp_path):
    seen = {}

    def handler(request):
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=searxng_body(5))

    shim = make_shim(tmp_path, handler)
    shim.search({"q": QUERY, "language": "en", "time_range": "day", "custom_param": "x"})
    assert seen["q"] == QUERY
    assert seen["format"] == "json"
    assert seen["language"] == "en"
    assert seen["time_range"] == "day"
    assert seen["custom_param"] == "x"  # unknown params forwarded untouched


# ---------------------------------------------------------------------------
# Failover — dormant (no key)
# ---------------------------------------------------------------------------


def test_searxng_down_dormant_returns_empty_payload(tmp_path, caplog):
    shim = make_shim(tmp_path, searxng_down)
    payload, provider = shim.search({"q": QUERY})
    assert provider == "searxng"
    assert payload == empty_payload(QUERY)
    assert "fallback_skipped: no_api_key" in caplog.text


def test_degraded_dormant_serves_degraded_response(tmp_path):
    body = searxng_body(1)
    shim = make_shim(tmp_path, lambda req: httpx.Response(200, json=body))
    payload, provider = shim.search({"q": QUERY})
    assert provider == "searxng"
    assert payload == body  # better one junk result than none


def test_search_never_raises(tmp_path):
    def exploding(request):
        raise RuntimeError("boom")

    shim = make_shim(tmp_path, exploding)
    payload, provider = shim.search({"q": QUERY})
    assert payload["results"] == []
    assert provider == "searxng"


# ---------------------------------------------------------------------------
# Failover — armed (mocked Perplexity)
# ---------------------------------------------------------------------------


def test_searxng_down_armed_falls_back(tmp_path):
    shim = make_shim(tmp_path, searxng_down, perplexity_api_key="pplx-test")
    payload, provider = shim.search({"q": QUERY})
    assert provider == "perplexity"
    r = payload["results"][0]
    assert r["title"] == "Perplexity result"
    assert r["url"] == "https://example.org/a"
    assert r["content"] == "a snippet"
    assert r["engine"] == "perplexity"
    assert r["publishedDate"] == "2026-08-01"
    assert payload["results"][0]["score"] > payload["results"][1]["score"]
    for key in ("answers", "corrections", "infoboxes", "suggestions", "unresponsive_engines"):
        assert payload[key] == []


def test_degraded_results_trigger_fallback(tmp_path):
    # Acceptance #9: mock SearXNG returning 1 result causes fallback.
    shim = make_shim(
        tmp_path,
        lambda req: httpx.Response(200, json=searxng_body(1)),
        perplexity_api_key="pplx-test",
    )
    _, provider = shim.search({"q": QUERY})
    assert provider == "perplexity"


def test_mass_engine_failure_triggers_fallback(tmp_path):
    shim = make_shim(
        tmp_path,
        lambda req: httpx.Response(200, json=searxng_body(5, unresponsive=4)),
        perplexity_api_key="pplx-test",
    )
    _, provider = shim.search({"q": QUERY})
    assert provider == "perplexity"


def test_perplexity_request_shape_and_auth(tmp_path):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        seen["path"] = request.url.path
        return httpx.Response(200, json=PERPLEXITY_BODY)

    shim = make_shim(tmp_path, searxng_down, handler, perplexity_api_key="pplx-test")
    shim.search({"q": QUERY})
    assert seen["path"] == "/search"
    assert seen["auth"] == "Bearer pplx-test"
    assert seen["body"] == {
        "query": QUERY,
        "max_results": 10,
        "search_context_size": "low",
    }


def test_perplexity_failure_returns_valid_empty_payload(tmp_path):
    # Acceptance #12: kill the mock mid-request — no error propagates.
    def dying(request):
        raise httpx.ReadTimeout("mock died")

    shim = make_shim(tmp_path, searxng_down, dying, perplexity_api_key="pplx-test")
    payload, provider = shim.search({"q": QUERY})
    assert provider == "searxng"
    assert payload == empty_payload(QUERY)


# ---------------------------------------------------------------------------
# Cost guardrails
# ---------------------------------------------------------------------------


def test_daily_cap_enforced(tmp_path, caplog):
    # Acceptance #10: with cap 2, the third distinct query skips the fallback
    # and logs at ERROR.
    calls = []

    def counting(request):
        calls.append(1)
        return httpx.Response(200, json=PERPLEXITY_BODY)

    shim = make_shim(
        tmp_path,
        searxng_down,
        counting,
        perplexity_api_key="pplx-test",
        perplexity_daily_cap=2,
    )
    assert shim.search({"q": "query one"})[1] == "perplexity"
    assert shim.search({"q": "query two"})[1] == "perplexity"
    payload, provider = shim.search({"q": "query three"})
    assert provider == "searxng"
    assert payload == empty_payload("query three")
    assert len(calls) == 2
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert any("daily_cap_reached" in r.getMessage() for r in errors)


def test_daily_cap_survives_restart(tmp_path):
    shim = make_shim(
        tmp_path, searxng_down, perplexity_api_key="pplx-test", perplexity_daily_cap=2
    )
    shim.search({"q": "query one"})
    shim.search({"q": "query two"})
    # New shim instance, same state dir — simulates a container restart.
    shim2 = make_shim(
        tmp_path, searxng_down, perplexity_api_key="pplx-test", perplexity_daily_cap=2
    )
    assert shim2.counter.value() == 2
    _, provider = shim2.search({"q": "query three"})
    assert provider == "searxng"


def test_min_interval_blocks_tight_loop(tmp_path):
    clock = FakeClock()
    calls = []

    def counting(request):
        calls.append(1)
        return httpx.Response(200, json=PERPLEXITY_BODY)

    shim = make_shim(
        tmp_path,
        searxng_down,
        counting,
        clock=clock,
        perplexity_api_key="pplx-test",
        perplexity_min_interval=2,
    )
    assert shim.search({"q": "query one"})[1] == "perplexity"
    clock.advance(0.5)
    assert shim.search({"q": "query two"})[1] == "searxng"  # blocked
    clock.advance(2.5)
    assert shim.search({"q": "query three"})[1] == "perplexity"
    assert len(calls) == 2


def test_interval_skip_does_not_consume_cap(tmp_path):
    clock = FakeClock()
    shim = make_shim(
        tmp_path,
        searxng_down,
        clock=clock,
        perplexity_api_key="pplx-test",
        perplexity_min_interval=2,
        perplexity_daily_cap=100,
    )
    shim.search({"q": "query one"})
    clock.advance(0.5)
    shim.search({"q": "query two"})  # interval-blocked
    assert shim.counter.value() == 1


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def test_cache_single_upstream_call(tmp_path):
    # Acceptance #11: the same query twice within TTL → one upstream call.
    calls = []

    def counting(request):
        calls.append(1)
        return httpx.Response(200, json=searxng_body(5))

    shim = make_shim(tmp_path, counting)
    first = shim.search({"q": QUERY})
    second = shim.search({"q": QUERY})
    assert first == second
    assert len(calls) == 1


def test_cache_applies_to_fallback_responses(tmp_path):
    calls = []

    def counting(request):
        calls.append(1)
        return httpx.Response(200, json=PERPLEXITY_BODY)

    shim = make_shim(tmp_path, searxng_down, counting, perplexity_api_key="pplx-test")
    shim.search({"q": QUERY})
    _, provider = shim.search({"q": QUERY})
    assert provider == "perplexity"
    assert len(calls) == 1  # a repeated query must not bill twice


def test_cache_normalizes_query(tmp_path):
    calls = []

    def counting(request):
        calls.append(1)
        return httpx.Response(200, json=searxng_body(5))

    shim = make_shim(tmp_path, counting)
    shim.search({"q": "OpenClaw   Agent"})
    shim.search({"q": "openclaw agent"})
    assert len(calls) == 1


def test_cache_expires(tmp_path):
    clock = FakeClock()
    calls = []

    def counting(request):
        calls.append(1)
        return httpx.Response(200, json=searxng_body(5))

    shim = make_shim(tmp_path, counting, clock=clock, cache_ttl_minutes=15)
    shim.search({"q": QUERY})
    clock.advance(16 * 60)
    shim.search({"q": QUERY})
    assert len(calls) == 2


def test_failure_payloads_not_cached(tmp_path):
    # A degraded/empty response must not mask recovery for a whole TTL.
    responses = [
        lambda: httpx.Response(200, json=searxng_body(0)),
        lambda: httpx.Response(200, json=searxng_body(5)),
    ]

    def handler(request):
        return responses.pop(0)()

    shim = make_shim(tmp_path, handler)
    first, _ = shim.search({"q": QUERY})
    assert first["results"] == []
    second, _ = shim.search({"q": QUERY})
    assert len(second["results"]) == 5


def test_cache_distinguishes_pages():
    assert cache_key({"q": QUERY, "pageno": "1"}) != cache_key({"q": QUERY, "pageno": "2"})
    assert cache_key({"q": QUERY, "format": "json"}) == cache_key({"q": QUERY})


# ---------------------------------------------------------------------------
# Mapping + healthz + counter details
# ---------------------------------------------------------------------------


def test_map_perplexity_handles_sparse_results():
    payload = map_perplexity(QUERY, {"results": [{}]})
    r = payload["results"][0]
    assert r == {
        "url": "",
        "title": "",
        "content": "",
        "engine": "perplexity",
        "score": 1.0,
        "publishedDate": None,
    }
    assert map_perplexity(QUERY, {})["results"] == []


def test_map_perplexity_score_floor():
    data = {"results": [{"title": f"r{i}"} for i in range(30)]}
    scores = [r["score"] for r in map_perplexity(QUERY, data)["results"]]
    assert all(s >= 0.05 for s in scores)
    assert scores == sorted(scores, reverse=True)


def test_healthz_states(tmp_path):
    shim = make_shim(tmp_path, searxng_ok)
    assert shim.healthz() == {"searxng": "ok", "perplexity": "dormant", "fallbacks_24h": 0}
    shim_armed = make_shim(tmp_path, searxng_down, perplexity_api_key="pplx-test")
    health = shim_armed.healthz()
    assert health["searxng"] == "down"
    assert health["perplexity"] == "enabled"


def test_counter_rolls_over_at_midnight(tmp_path, monkeypatch):
    counter = DailyCounter(str(tmp_path / "c.json"))
    counter.try_increment(10)
    assert counter.value() == 1
    monkeypatch.setattr(DailyCounter, "_today", staticmethod(lambda: "2099-01-01"))
    assert counter.value() == 0
    assert counter.try_increment(10)
    assert counter.value() == 1


def test_no_raw_query_or_secret_in_logs(tmp_path, caplog):
    secret = "pplx-supersecret"
    shim = make_shim(tmp_path, searxng_down, perplexity_api_key=secret)
    shim.search({"q": "extremely identifiable raw query"})
    assert secret not in caplog.text
    assert "extremely identifiable raw query" not in caplog.text
