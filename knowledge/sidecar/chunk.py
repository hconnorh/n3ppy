"""Discovery and chunking — what gets indexed, and how it is cut up.

Two chunkers, because code and prose fail differently. Code is cut on *line*
windows so every hit carries jump-to-able line numbers; prose is cut on
*character* windows split at headings/paragraphs first, so a chunk is a
coherent statement rather than a ragged slice. Both overlap, so a match that
straddles a boundary is still found.

The path allowlist here is the sidecar's main safety property: `resolve_root`
is the only way a caller turns a request into a filesystem path, and it
refuses anything that resolves outside INDEX_ROOTS — symlinks included, since
it compares fully-resolved paths.

Chunk ids are deterministic (`sha1(source|path|chunk)`), so re-indexing is an
upsert and never a duplicate. `content_hash` is what lets an unchanged chunk
skip the embedding call entirely.
"""

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

import pathspec

# Extension → (kind, lang). Anything not listed is skipped: an allowlist, not
# a denylist, so a stray .bin or .pyc can never reach the indexer.
_CODE_EXTS = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".jsx": "javascript",
    ".go": "go", ".rs": "rust", ".rb": "ruby", ".java": "java", ".kt": "kotlin",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".hpp": "cpp",
    ".cs": "csharp", ".php": "php", ".swift": "swift", ".scala": "scala",
    ".sh": "shell", ".bash": "shell", ".zsh": "shell", ".fish": "shell",
    ".sql": "sql", ".css": "css", ".scss": "css", ".html": "html", ".vue": "vue",
    ".lua": "lua", ".pl": "perl", ".r": "r", ".dockerfile": "dockerfile",
}

_DOC_EXTS = {
    ".md": "markdown", ".markdown": "markdown", ".txt": "text", ".rst": "rst",
    ".toml": "toml", ".yml": "yaml", ".yaml": "yaml", ".json": "json",
    ".ini": "ini", ".cfg": "ini", ".env": "text",
}

# Extensionless files worth reading — build/ops entrypoints carry real signal.
_NAMED_FILES = {
    "Makefile": ("code", "make"), "makefile": ("code", "make"),
    "Dockerfile": ("code", "dockerfile"), "Containerfile": ("code", "dockerfile"),
    "Justfile": ("code", "make"), "Rakefile": ("code", "ruby"),
    "README": ("doc", "text"), "LICENSE": ("doc", "text"), "CHANGELOG": ("doc", "text"),
}

# Directories never worth indexing: vendored code, build output, VCS internals.
# Matched on the directory *name* at any depth, so pruning happens during the
# walk rather than per-file.
_SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "dist", "build", "target",
    ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache",
    ".next", ".nuxt", ".cache", "vendor", "site-packages", ".terraform",
    ".gradle", ".idea", ".vscode", "coverage", ".DS_Store",
}

# Generated files: huge, no signal, and they churn constantly.
_SKIP_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock",
    "Cargo.lock", "Gemfile.lock", "composer.lock", "go.sum", ".DS_Store",
}


class PathOutsideRootError(ValueError):
    """A requested path resolves outside every configured index root."""


@dataclass
class Chunk:
    """One indexable unit. Mirrors the index mapping (OPENSEARCH-SPEC)."""

    source: str
    kind: str
    path: str
    text: str
    chunk: int
    lang: str | None = None
    repo: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    page: int | None = None
    mtime: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def id(self) -> str:
        """Deterministic across runs: re-indexing upserts, never duplicates."""
        return hashlib.sha1(
            f"{self.source}|{self.path}|{self.chunk}".encode()
        ).hexdigest()

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()

    def to_doc(self, embed_model: str, indexed_at: str) -> dict:
        """The OpenSearch document, minus the embedding (added by the caller)."""
        doc = {
            "source": self.source,
            "kind": self.kind,
            "path": self.path,
            "text": self.text,
            "chunk": self.chunk,
            "content_hash": self.content_hash,
            "embed_model": embed_model,
            "indexed_at": indexed_at,
        }
        for key in ("lang", "repo", "line_start", "line_end", "page", "mtime"):
            value = getattr(self, key)
            if value is not None:
                doc[key] = value
        return doc


def classify(path: Path) -> tuple[str, str] | None:
    """(kind, lang) for an indexable file, or None to skip it."""
    if path.name in _SKIP_FILES:
        return None
    if path.name in _NAMED_FILES:
        return _NAMED_FILES[path.name]
    suffix = path.suffix.lower()
    if suffix in _CODE_EXTS:
        return "code", _CODE_EXTS[suffix]
    if suffix in _DOC_EXTS:
        return "doc", _DOC_EXTS[suffix]
    if suffix == ".pdf":
        return "pdf", "pdf"
    return None


def resolve_root(rel_path: str, roots: list[str]) -> Path:
    """Turn a caller-supplied relative path into an absolute one under a root.

    The whole path allowlist lives here. Fully resolves both sides before
    comparing, so `../`, absolute paths, and symlinks pointing out of the tree
    are all rejected rather than followed.
    """
    candidates = [Path(r).resolve() for r in roots]
    raw = Path(rel_path)
    tried = []
    for root in candidates:
        target = (root / raw).resolve() if not raw.is_absolute() else raw.resolve()
        tried.append(target)
        if target == root or root in target.parents:
            if target.exists():
                return target
    raise PathOutsideRootError(
        f"{rel_path!r} resolves outside the index roots ({', '.join(map(str, candidates))})"
    )


def _load_gitignore(root: Path) -> pathspec.PathSpec | None:
    """Honour a repo's own .gitignore — no `git` binary in this image."""
    gitignore = root / ".gitignore"
    if not gitignore.is_file():
        return None
    try:
        lines = gitignore.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    return pathspec.PathSpec.from_lines("gitwildmatch", lines)


def _looks_binary(path: Path) -> bool:
    """A NUL byte in the first 8KB is the classic, cheap binary test."""
    try:
        with open(path, "rb") as handle:
            return b"\x00" in handle.read(8192)
    except OSError:
        return True


def discover(
    target: Path, root: Path, max_file_bytes: int = 1_000_000
) -> list[tuple[Path, str, str]]:
    """Walk `target`, returning (path, kind, lang) for every indexable file.

    `root` anchors both the .gitignore lookup and the relative paths stored on
    documents, so indexing `repos/n3ppy` and indexing `repos` produce the same
    `path` values for the same files.
    """
    spec = _load_gitignore(root)
    found: list[tuple[Path, str, str]] = []

    if target.is_file():
        candidates = [target]
    else:
        candidates = []
        for dirpath, dirnames, filenames in os.walk(target):
            # Prune in place so os.walk never descends into skipped trees.
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for name in sorted(filenames):
                candidates.append(Path(dirpath) / name)

    for path in candidates:
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        classified = classify(path)
        if classified is None:
            continue
        if spec is not None:
            try:
                if spec.match_file(str(path.relative_to(root))):
                    continue
            except ValueError:
                pass
        try:
            if path.stat().st_size > max_file_bytes:
                continue
        except OSError:
            continue
        if classified[0] != "pdf" and _looks_binary(path):
            continue
        found.append((path, classified[0], classified[1]))

    return sorted(found, key=lambda item: str(item[0]))


def chunk_code(
    text: str, window_lines: int = 80, overlap_lines: int = 15, max_chars: int = 4000
) -> list[tuple[str, int, int]]:
    """Sliding line windows → [(text, line_start, line_end)], 1-indexed.

    The char cap does double duty: it catches minified files that slipped the
    binary test, and it keeps every chunk inside the embedder's 2048-token
    slot. Exceeding that would truncate silently at the model, losing the tail
    of a chunk with nothing in any log to say so.
    """
    lines = text.splitlines()
    if not lines:
        return []
    if overlap_lines >= window_lines:
        raise ValueError("overlap_lines must be smaller than window_lines")

    step = window_lines - overlap_lines
    out: list[tuple[str, int, int]] = []
    start = 0
    while start < len(lines):
        window = lines[start : start + window_lines]
        body = "\n".join(window)[:max_chars]
        if body.strip():
            out.append((body, start + 1, min(start + len(window), len(lines))))
        if start + window_lines >= len(lines):
            break
        start += step
    return out


def _split_blocks(text: str) -> list[str]:
    """Split on Markdown headings first, then blank lines.

    Heading-first keeps a section's title attached to its body, which is most
    of what makes a prose chunk retrievable on its own.
    """
    blocks: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if line.startswith("#") and current:
            blocks.append("\n".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append("\n".join(current))

    out: list[str] = []
    for block in blocks:
        if len(block) <= 1:
            continue
        out.extend(part for part in block.split("\n\n") if part.strip())
    return out


def chunk_doc(
    text: str, chunk_chars: int = 1600, overlap_chars: int = 320
) -> list[str]:
    """Character windows that prefer to break at block boundaries.

    Blocks are packed until the budget is hit; a single oversized block is
    hard-split with overlap so nothing is dropped.
    """
    if not text.strip():
        return []
    if overlap_chars >= chunk_chars:
        raise ValueError("overlap_chars must be smaller than chunk_chars")

    blocks = _split_blocks(text) or [text]
    out: list[str] = []
    buffer = ""

    for block in blocks:
        if len(block) > chunk_chars:
            if buffer.strip():
                out.append(buffer.strip())
                buffer = ""
            step = chunk_chars - overlap_chars
            for start in range(0, len(block), step):
                piece = block[start : start + chunk_chars]
                if piece.strip():
                    out.append(piece.strip())
                if start + chunk_chars >= len(block):
                    break
            continue

        candidate = f"{buffer}\n\n{block}" if buffer else block
        if len(candidate) > chunk_chars:
            if buffer.strip():
                out.append(buffer.strip())
            # Carry the tail of the emitted chunk so context survives the seam.
            tail = buffer[-overlap_chars:] if buffer else ""
            buffer = f"{tail}\n\n{block}".strip() if tail else block
        else:
            buffer = candidate

    if buffer.strip():
        out.append(buffer.strip())
    return out
