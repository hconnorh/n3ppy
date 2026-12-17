"""The indexing job: discover → chunk → embed → upsert → stale-delete.

Sequential by design. Ollama serialises inference, so a second worker would
queue behind the first and buy nothing but a harder failure story.

The skip-by-hash rule is what makes re-indexing cheap: a chunk whose id,
content_hash and embed_model all match what is already indexed never reaches
the embedder. Re-running an unchanged tree costs one scroll per source and
zero inference.

Failure policy: if embedding fails partway, the job fails and the stale delete
is **skipped**. A half-written run must not look like "these files vanished".
"""

import logging
from datetime import datetime, timezone
from pathlib import Path

import chunk as chunking
from embed import EmbedError

log = logging.getLogger("knowledge.indexer")


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        log.warning(f'{{"event":"read_failed","path":"{path}","error":"{type(exc).__name__}"}}')
        return None


def build_chunks(
    target: Path,
    root: Path,
    source: str,
    *,
    max_file_bytes: int,
    code_window: int,
    code_overlap: int,
    code_max_chars: int,
    doc_chars: int,
    doc_overlap: int,
    repo: str | None = None,
) -> tuple[list[chunking.Chunk], list[str]]:
    """Returns (chunks, seen_paths). seen_paths drives the stale delete."""
    chunks: list[chunking.Chunk] = []
    seen: list[str] = []

    for path, kind, lang in chunking.discover(target, root, max_file_bytes):
        rel = str(path.relative_to(root))
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(
                timespec="seconds"
            ).replace("+00:00", "Z")
        except OSError:
            mtime = None

        pieces: list[chunking.Chunk] = []

        if kind == "pdf":
            pages = extract_pdf_pages(path)
            if not pages:
                log.warning(
                    f'{{"event":"pdf_skipped","path":"{rel}",'
                    f'"reason":"no extractable text layer (scanned?)"}}'
                )
                continue
            index = 0
            for page_no, page_text in pages:
                for body in chunking.chunk_doc(page_text, doc_chars, doc_overlap):
                    pieces.append(
                        chunking.Chunk(
                            source=source, kind="pdf", path=rel, text=body, chunk=index,
                            lang=lang, repo=repo, page=page_no, mtime=mtime,
                        )
                    )
                    index += 1
        else:
            text = _read_text(path)
            if text is None or not text.strip():
                continue
            if kind == "code":
                for index, (body, start, end) in enumerate(
                    chunking.chunk_code(text, code_window, code_overlap, code_max_chars)
                ):
                    pieces.append(
                        chunking.Chunk(
                            source=source, kind=kind, path=rel, text=body, chunk=index,
                            lang=lang, repo=repo, line_start=start, line_end=end, mtime=mtime,
                        )
                    )
            else:
                for index, body in enumerate(chunking.chunk_doc(text, doc_chars, doc_overlap)):
                    pieces.append(
                        chunking.Chunk(
                            source=source, kind=kind, path=rel, text=body, chunk=index,
                            lang=lang, repo=repo, mtime=mtime,
                        )
                    )

        if pieces:
            chunks.extend(pieces)
            seen.append(rel)

    return chunks, seen


def extract_pdf_pages(path: Path) -> list[tuple[int, str]]:
    """[(page_number, text)] for pages that actually carry text.

    A scanned PDF has pages but no text layer; the caller treats an empty
    result as "skip this file with a WARN" rather than indexing empty docs.
    """
    try:
        from pypdf import PdfReader
    except ImportError:  # pragma: no cover - dependency is pinned
        log.warning('{"event":"pypdf_missing"}')
        return []
    try:
        reader = PdfReader(str(path))
        pages = []
        for number, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                pages.append((number, text))
        return pages
    except Exception as exc:  # pypdf raises a wide range on malformed files
        log.warning(f'{{"event":"pdf_unreadable","path":"{path}","error":"{type(exc).__name__}"}}')
        return []


def run_job(
    *,
    target: Path,
    root: Path,
    source: str,
    store,
    embedder,
    cfg,
    repo: str | None = None,
    progress=None,
) -> dict:
    """Index one target. Returns counts; raises on a failure worth failing on."""
    store.ensure_index()
    store.assert_embed_model()

    chunks, seen = build_chunks(
        target, root, source,
        max_file_bytes=cfg.max_file_bytes(),
        code_window=cfg.code_window_lines(),
        code_overlap=cfg.code_overlap_lines(),
        code_max_chars=cfg.code_max_chars(),
        doc_chars=cfg.doc_chunk_chars(),
        doc_overlap=cfg.doc_overlap_chars(),
        repo=repo,
    )

    known = store.existing_hashes(source)
    fresh: list[chunking.Chunk] = []
    skipped = 0
    for item in chunks:
        if known.get(item.id) == item.content_hash:
            skipped += 1
        else:
            fresh.append(item)

    if progress:
        progress(total=len(chunks), skipped=skipped, embedded=0)

    indexed = 0
    batch_size = cfg.embed_batch()
    stamp = embedder.model_version
    now = _utcnow()

    for start in range(0, len(fresh), batch_size):
        batch = fresh[start : start + batch_size]
        try:
            vectors = embedder.embed_documents([c.text for c in batch])
        except EmbedError as exc:
            # Fail the job WITHOUT the stale delete: a partial run must never
            # be mistaken for "those files are gone".
            raise EmbedError(f"embedding failed after {indexed} chunks: {exc}") from exc

        docs = []
        for item, vector in zip(batch, vectors):
            body = item.to_doc(stamp, now)
            body["embedding"] = vector
            docs.append((item.id, body))
        indexed += store.bulk_upsert(docs)
        if progress:
            progress(total=len(chunks), skipped=skipped, embedded=indexed)

    deleted = store.stale_delete(source, seen)
    store.refresh()

    return {
        "files": len(seen),
        "chunks": len(chunks),
        "embedded": indexed,
        "skipped": skipped,
        "deleted": deleted,
    }


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
