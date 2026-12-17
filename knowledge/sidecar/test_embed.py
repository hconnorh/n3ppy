"""Embedder tests — httpx transport mocked, no live Ollama."""

import json
import math

import httpx
import pytest

from embed import EXPECTED_DIM, EmbedError, OllamaEmbedder, l2_normalize, prefixes_for


def _vec(seed: float = 1.0, dim: int = EXPECTED_DIM) -> list[float]:
    return [seed + i * 0.001 for i in range(dim)]


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _embedder(handler, **kwargs) -> OllamaEmbedder:
    return OllamaEmbedder("http://ollama:11434", client=_client(handler), **kwargs)


# --- happy path -------------------------------------------------------------


def test_embed_returns_unit_vectors():
    def handler(request):
        count = len(json.loads(request.read())["input"])
        return httpx.Response(200, json={"embeddings": [_vec()] * count})

    vectors = _embedder(handler).embed_documents(["a", "b"])

    assert len(vectors) == 2
    for vec in vectors:
        assert math.isclose(math.sqrt(sum(x * x for x in vec)), 1.0, rel_tol=1e-6)


def test_embed_batches_at_the_configured_size():
    calls = []

    def handler(request):
        payload = json.loads(request.read())
        calls.append(len(payload["input"]))
        return httpx.Response(200, json={"embeddings": [_vec()] * len(payload["input"])})

    _embedder(handler, batch_size=32).embed_documents([f"t{i}" for i in range(70)])

    assert calls == [32, 32, 6]


def test_empty_input_makes_no_http_call():
    def handler(request):  # pragma: no cover - must never run
        raise AssertionError("embed([]) must not reach the network")

    assert _embedder(handler).embed_documents([]) == []


def test_model_version_stamp_records_the_prefix_convention():
    # Same model with and without prefixes is a different embedding space, so
    # the stamp has to distinguish them (OPENSEARCH-SPEC).
    assert OllamaEmbedder("http://x", model="bge-m3").model_version == "bge-m3@v1"
    assert (
        OllamaEmbedder("http://x", model="nomic-embed-text").model_version
        == "nomic-embed-text+prefix@v1"
    )


def test_prefixes_only_for_asymmetric_models():
    assert prefixes_for("nomic-embed-text") == ("search_document: ", "search_query: ")
    assert prefixes_for("nomic-embed-text:latest") == ("search_document: ", "search_query: ")
    assert prefixes_for("bge-m3") == ("", "")


def test_document_and_query_prefixes_are_applied():
    seen = []

    def handler(request):
        payload = json.loads(request.read())
        seen.extend(payload["input"])
        return httpx.Response(200, json={"embeddings": [_vec()] * len(payload["input"])})

    e = OllamaEmbedder("http://ollama:11434", model="nomic-embed-text", client=_client(handler))
    e.embed_documents(["a chunk"])
    e.embed_query("a question")

    assert seen == ["search_document: a chunk", "search_query: a question"]


def test_symmetric_model_sends_text_unchanged():
    seen = []

    def handler(request):
        payload = json.loads(request.read())
        seen.extend(payload["input"])
        return httpx.Response(200, json={"embeddings": [_vec()] * len(payload["input"])})

    e = OllamaEmbedder("http://ollama:11434", model="bge-m3", client=_client(handler))
    e.embed_documents(["a chunk"])
    e.embed_query("a question")

    assert seen == ["a chunk", "a question"]


# --- the guards that matter -------------------------------------------------


def test_wrong_dimension_raises_and_names_the_cause():
    def handler(request):
        return httpx.Response(200, json={"embeddings": [_vec(dim=1024)]})

    with pytest.raises(EmbedError, match="wrong model"):
        _embedder(handler).embed_documents(["a"])


def test_count_mismatch_raises():
    def handler(request):
        return httpx.Response(200, json={"embeddings": [_vec()]})

    with pytest.raises(EmbedError, match="expected 2 embeddings"):
        _embedder(handler).embed_documents(["a", "b"])


def test_zero_vector_raises():
    with pytest.raises(EmbedError, match="zero vector"):
        l2_normalize([0.0] * 4)


def test_transport_failure_raises_embed_error():
    def handler(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(EmbedError, match="unreachable"):
        _embedder(handler).embed_documents(["a"])


def test_http_500_raises_embed_error():
    def handler(request):
        return httpx.Response(500, text="boom")

    with pytest.raises(EmbedError):
        _embedder(handler).embed_documents(["a"])


def test_non_json_body_raises_embed_error():
    def handler(request):
        return httpx.Response(200, text="not json")

    with pytest.raises(EmbedError):
        _embedder(handler).embed_documents(["a"])


def test_missing_embeddings_key_raises():
    def handler(request):
        return httpx.Response(200, json={"error": "model not found"})

    with pytest.raises(EmbedError):
        _embedder(handler).embed_documents(["a"])


# --- availability probe (used by /healthz, must never raise) ----------------


def test_available_true_when_model_present():
    """Ollama reports "nomic-embed-text:latest" for a bare pull — match on the
    name, not the tag, or a healthy stack reads as unhealthy."""

    def handler(request):
        return httpx.Response(200, json={"models": [{"model": "nomic-embed-text:latest"}]})

    ok, detail = _embedder(handler).available()
    assert ok and detail == "nomic-embed-text"


def test_available_false_when_model_absent():
    def handler(request):
        return httpx.Response(200, json={"models": [{"model": "llama3:8b"}]})

    ok, detail = _embedder(handler).available()
    assert not ok and "not pulled" in detail


def test_available_false_when_unreachable_without_raising():
    def handler(request):
        raise httpx.ConnectError("refused")

    ok, detail = _embedder(handler).available()
    assert not ok and detail == "ConnectError"
