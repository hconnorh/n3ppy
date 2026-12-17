"""Ollama embeddings — the one place a vector is produced.

Three things matter here:

  * **Dimension assert.** A silent model swap (a different tag, an Ollama
    fallback) would write the wrong-width vectors into the index and corrupt
    recall in a way nothing surfaces. Fail loudly instead.
  * **Client-side L2 normalisation.** Unit vectors mean cosine == dot, and it
    stops the index depending on whether the serving layer normalised.
  * **Asymmetric prefixes.** nomic-embed-text is trained with task prefixes:
    corpus chunks are `search_document: …`, queries are `search_query: …`.
    Embedding both sides identically measurably degrades retrieval, so the
    two sides are *deliberately* different calls — `embed_documents` and
    `embed_query`. Models without prefixes (bge-m3) get empty ones and the
    two paths collapse back to being identical.

Either way the two sides must share one model *and* one prefix convention.
Changing either is a version-stamp bump and a re-index (OPENSEARCH-SPEC).

Why nomic-embed-text and not bge-m3 (the spec's original pick): measured on
the real corpus, bge-m3 on CPU runs at ~145 chars/s — ~39 min to index this
repo, and ~2h on the server's 4 vCPU. nomic is 7.5x faster at 768-d with the same
8192-token context. An earlier project can afford bge-m3 because its Ollama has a Metal
GPU; neither this container nor the server has one.
"""

import math

import httpx

EXPECTED_DIM = 768  # nomic-embed-text; the index mapping is built for exactly this

# Task prefixes per model family. Only asymmetric models need them.
_PREFIXES = {
    "nomic-embed-text": ("search_document: ", "search_query: "),
}


def prefixes_for(model: str) -> tuple[str, str]:
    """(document_prefix, query_prefix) — empty strings for symmetric models."""
    return _PREFIXES.get(model.split(":")[0], ("", ""))


class EmbedError(Exception):
    """Embedding failed in a way the caller must not paper over."""


def l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0:
        raise EmbedError("zero vector from embedding model")
    return [x / norm for x in vec]


class OllamaEmbedder:
    def __init__(
        self,
        ollama_url: str,
        model: str = "nomic-embed-text",
        batch_size: int = 32,
        timeout_s: float = 600.0,
        client: httpx.Client | None = None,
    ):
        self._url = ollama_url.rstrip("/")
        self._model = model
        self._batch_size = max(1, batch_size)
        # Generous on purpose: CPU inference is slow and the first call also
        # cold-loads the model. A timeout here fails a whole indexing batch.
        self._timeout = timeout_s
        self._client = client
        self._doc_prefix, self._query_prefix = prefixes_for(model)
        # The stamp covers the prefix convention too: same model with different
        # prefixes is a different embedding space.
        suffix = "@v1" if not self._doc_prefix else "+prefix@v1"
        self.model_version = f"{model.replace(':', '-')}{suffix}"

    def _post(self, texts: list[str]) -> list[list[float]]:
        payload = {"model": self._model, "input": texts}
        try:
            if self._client is not None:
                resp = self._client.post(
                    f"{self._url}/api/embed", json=payload, timeout=self._timeout
                )
            else:
                resp = httpx.post(
                    f"{self._url}/api/embed", json=payload, timeout=self._timeout
                )
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPError as exc:
            raise EmbedError(f"ollama unreachable or failed: {type(exc).__name__}") from exc
        except ValueError as exc:
            raise EmbedError("ollama returned a non-JSON body") from exc

        embeddings = body.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(texts):
            got = len(embeddings) if isinstance(embeddings, list) else type(embeddings).__name__
            raise EmbedError(f"expected {len(texts)} embeddings, got {got}")

        for vec in embeddings:
            if not isinstance(vec, list) or len(vec) != EXPECTED_DIM:
                size = len(vec) if isinstance(vec, list) else type(vec).__name__
                raise EmbedError(
                    f"expected {EXPECTED_DIM}-d vectors from {self._model!r}, got {size} — wrong model?"
                )
        return embeddings

    def _embed(self, texts: list[str], prefix: str) -> list[list[float]]:
        if not texts:
            return []
        out: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = [prefix + t for t in texts[start : start + self._batch_size]]
            out.extend(l2_normalize(vec) for vec in self._post(batch))
        return out

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Corpus side — index time."""
        return self._embed(texts, self._doc_prefix)

    def embed_query(self, text: str) -> list[float]:
        """Query side — search time. Different prefix, same model."""
        return self._embed([text], self._query_prefix)[0]

    def available(self) -> tuple[bool, str]:
        """(reachable, detail) — for /healthz. Never raises."""
        try:
            client = self._client or httpx
            resp = client.get(f"{self._url}/api/tags", timeout=5.0)
            resp.raise_for_status()
            models = [m.get("model", "") for m in resp.json().get("models", [])]
        except (httpx.HTTPError, ValueError) as exc:
            return False, type(exc).__name__
        # Ollama reports "bge-m3:latest" for a bare "bge-m3" pull.
        wanted = self._model.split(":")[0]
        if any(m.split(":")[0] == wanted for m in models):
            return True, self._model
        return False, f"model {self._model!r} not pulled (have: {', '.join(models) or 'none'})"
