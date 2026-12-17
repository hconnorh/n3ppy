"""Configuration — the only place environment variables are named.

Every accessor reads os.environ at call time, so tests can monkeypatch without
caring about import order (an earlier project's config convention). Defaults match
.env.knowledge.example; the file itself is optional.
"""

import json
import os
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def defs_dir() -> Path:
    """Where index-template.json / search-pipeline.json live.

    Two layouts have to work: the repo (`knowledge/opensearch/`, a *sibling*
    of `knowledge/sidecar/`) and the image (copied to `./opensearch/` next to
    the code). DEFS_DIR overrides both.
    """
    override = os.environ.get("DEFS_DIR")
    if override:
        return Path(override)
    for candidate in (_HERE / "opensearch", _HERE.parent / "opensearch"):
        if (candidate / "index-template.json").is_file():
            return candidate
    raise FileNotFoundError(
        f"index-template.json not found under {_HERE}/opensearch or {_HERE.parent}/opensearch "
        "— set DEFS_DIR"
    )


def opensearch_url() -> str:
    return os.environ.get("OPENSEARCH_URL", "http://opensearch:9200")


def ollama_url() -> str:
    return os.environ.get("OLLAMA_URL", "http://ollama:11434")


def embed_model() -> str:
    return os.environ.get("EMBED_MODEL", "nomic-embed-text")


def index_name() -> str:
    """The physical index behind the alias. FRESH=1 rebuilds bump this."""
    return os.environ.get("INDEX_NAME", "n3ppy-knowledge-v1")


def index_roots() -> list[str]:
    """Colon-separated allowlist. Nothing outside these is ever readable."""
    raw = os.environ.get("INDEX_ROOTS", "/workspace")
    return [r for r in raw.split(":") if r]


def state_dir() -> str:
    return os.environ.get("STATE_DIR", "/data")


def code_window_lines() -> int:
    return int(os.environ.get("CODE_WINDOW_LINES", 80))


def code_overlap_lines() -> int:
    return int(os.environ.get("CODE_OVERLAP_LINES", 15))


def code_max_chars() -> int:
    """Hard char cap on a code chunk, sized against the embedder's context.

    Ollama serves embeddings with a 2048-token slot. Dense code tokenizes at
    roughly 2.5 chars/token, so 4000 chars ~ 1600 tokens leaves real headroom;
    the previous 6000 sat at ~2400 tokens for punctuation-heavy files and would
    have been TRUNCATED SILENTLY — the tail of a chunk simply not embedded,
    with nothing in any log to say so.
    """
    return int(os.environ.get("CODE_MAX_CHARS", 4000))


def doc_chunk_chars() -> int:
    return int(os.environ.get("DOC_CHUNK_CHARS", 1600))


def doc_overlap_chars() -> int:
    return int(os.environ.get("DOC_OVERLAP_CHARS", 320))


def max_file_bytes() -> int:
    return int(os.environ.get("MAX_FILE_BYTES", 1_000_000))


def embed_batch() -> int:
    return int(os.environ.get("EMBED_BATCH", 32))


def hybrid_weights() -> list[float]:
    """[bm25, knn] — tuned against the golden set, not guessed."""
    raw = os.environ.get("HYBRID_WEIGHTS", "0.3,0.7")
    parts = [float(p) for p in raw.split(",") if p.strip()]
    if len(parts) != 2:
        raise ValueError(f"HYBRID_WEIGHTS must be two comma-separated numbers, got {raw!r}")
    return parts


def log_level() -> str:
    return os.environ.get("LOG_LEVEL", "info").upper()


def index_template() -> dict:
    return json.loads((defs_dir() / "index-template.json").read_text())


def pipeline_body() -> dict:
    """The pipeline definition with the configured weights spliced in."""
    body = json.loads((defs_dir() / "search-pipeline.json").read_text())
    weights = hybrid_weights()
    for processor in body.get("phase_results_processors", []):
        norm = processor.get("normalization-processor", {})
        combination = norm.get("combination", {})
        if "parameters" in combination:
            combination["parameters"]["weights"] = weights
    return body
