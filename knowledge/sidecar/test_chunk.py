"""Chunker and discovery tests — no network, no services."""

import pytest

from chunk import (
    Chunk,
    PathOutsideRootError,
    chunk_code,
    chunk_doc,
    classify,
    discover,
    resolve_root,
)


# --- path allowlist (the sidecar's main safety property) --------------------


def test_resolve_root_accepts_path_inside_root(tmp_path):
    (tmp_path / "repos").mkdir()
    (tmp_path / "repos" / "f.py").write_text("x = 1\n")
    assert resolve_root("repos/f.py", [str(tmp_path)]) == (tmp_path / "repos" / "f.py").resolve()


def test_resolve_root_rejects_parent_traversal(tmp_path):
    (tmp_path / "inside").mkdir()
    with pytest.raises(PathOutsideRootError):
        resolve_root("../etc/passwd", [str(tmp_path / "inside")])


def test_resolve_root_rejects_absolute_path_outside(tmp_path):
    with pytest.raises(PathOutsideRootError):
        resolve_root("/etc/passwd", [str(tmp_path)])


def test_resolve_root_rejects_symlink_escaping_root(tmp_path):
    """Resolved-path comparison, so a symlink out of the tree is not followed."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope\n")
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(outside)
    with pytest.raises(PathOutsideRootError):
        resolve_root("link/secret.txt", [str(root)])


def test_resolve_root_rejects_missing_path(tmp_path):
    with pytest.raises(PathOutsideRootError):
        resolve_root("nope/missing.py", [str(tmp_path)])


# --- classification ---------------------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("main.py", ("code", "python")),
        ("Makefile", ("code", "make")),
        ("Dockerfile", ("code", "dockerfile")),
        ("README.md", ("doc", "markdown")),
        ("settings.yml", ("doc", "yaml")),
        ("invoice.pdf", ("pdf", "pdf")),
        ("photo.png", None),
        ("blob.bin", None),
        ("package-lock.json", None),
        ("uv.lock", None),
    ],
)
def test_classify(tmp_path, name, expected):
    assert classify(tmp_path / name) == expected


# --- discovery --------------------------------------------------------------


def test_discover_honours_gitignore(tmp_path):
    (tmp_path / ".gitignore").write_text("ignored.py\nsecrets/\n")
    (tmp_path / "kept.py").write_text("a = 1\n")
    (tmp_path / "ignored.py").write_text("b = 2\n")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "key.py").write_text("c = 3\n")

    names = {p.name for p, _, _ in discover(tmp_path, tmp_path)}
    assert names == {"kept.py"}


def test_discover_skips_vendored_dirs_and_binaries(tmp_path):
    (tmp_path / "app.py").write_text("a = 1\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.js").write_text("x\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config.py").write_text("y\n")
    # .py extension but NUL bytes — the binary sniff must catch it
    (tmp_path / "fake.py").write_bytes(b"\x00\x01\x02binary")

    names = {p.name for p, _, _ in discover(tmp_path, tmp_path)}
    assert names == {"app.py"}


def test_discover_skips_oversized_files(tmp_path):
    (tmp_path / "small.py").write_text("a = 1\n")
    (tmp_path / "huge.py").write_text("x = 1\n" * 50_000)
    names = {p.name for p, _, _ in discover(tmp_path, tmp_path, max_file_bytes=1000)}
    assert names == {"small.py"}


def test_discover_accepts_a_single_file(tmp_path):
    target = tmp_path / "one.py"
    target.write_text("a = 1\n")
    assert [p.name for p, _, _ in discover(target, tmp_path)] == ["one.py"]


# --- code chunking ----------------------------------------------------------


def test_chunk_code_windows_and_overlap():
    text = "\n".join(f"line{i}" for i in range(1, 201))
    chunks = chunk_code(text, window_lines=80, overlap_lines=15)

    assert len(chunks) == 3
    assert [(s, e) for _, s, e in chunks] == [(1, 80), (66, 145), (131, 200)]
    # Overlap is real: the second window starts with the first's tail.
    assert "line66" in chunks[0][0] and chunks[1][0].startswith("line66")


def test_chunk_code_short_file_is_one_chunk():
    chunks = chunk_code("a\nb\nc\n", window_lines=80, overlap_lines=15)
    assert len(chunks) == 1
    assert chunks[0][1:] == (1, 3)


def test_chunk_code_caps_pathological_lines():
    """The cap keeps a chunk inside the embedder's 2048-token slot; exceeding
    it truncates silently at the model, which nothing would surface."""
    chunks = chunk_code("x" * 50_000)
    assert len(chunks) == 1 and len(chunks[0][0]) == 4000


def test_chunk_code_ignores_whitespace_only_windows():
    assert chunk_code("\n\n\n\n") == []


def test_chunk_code_rejects_overlap_at_or_above_window():
    with pytest.raises(ValueError):
        chunk_code("a\nb\n", window_lines=10, overlap_lines=10)


# --- doc chunking -----------------------------------------------------------


def test_chunk_doc_splits_on_headings():
    text = "# One\n\n" + ("alpha " * 200) + "\n\n# Two\n\n" + ("beta " * 200)
    chunks = chunk_doc(text, chunk_chars=800, overlap_chars=160)

    assert len(chunks) >= 2
    assert any(c.startswith("# One") for c in chunks)
    assert any("# Two" in c for c in chunks)


def test_chunk_doc_short_text_is_one_chunk():
    assert chunk_doc("Just a sentence.") == ["Just a sentence."]


def test_chunk_doc_hard_splits_an_oversized_block():
    chunks = chunk_doc("z" * 5000, chunk_chars=1600, overlap_chars=320)
    assert len(chunks) > 1
    assert all(len(c) <= 1600 for c in chunks)


def test_chunk_doc_empty_input():
    assert chunk_doc("   \n\n  ") == []


# --- ids and hashes ---------------------------------------------------------


def test_chunk_id_is_stable_across_runs():
    a = Chunk(source="repo:n3ppy", kind="code", path="a.py", text="x", chunk=0)
    b = Chunk(source="repo:n3ppy", kind="code", path="a.py", text="DIFFERENT", chunk=0)
    # Identity is location, not content — that is what makes re-index an upsert.
    assert a.id == b.id


def test_chunk_id_varies_with_location():
    base = dict(source="s", kind="code", text="x")
    ids = {
        Chunk(**base, path="a.py", chunk=0).id,
        Chunk(**base, path="a.py", chunk=1).id,
        Chunk(**base, path="b.py", chunk=0).id,
    }
    assert len(ids) == 3


def test_content_hash_tracks_text():
    a = Chunk(source="s", kind="code", path="a.py", text="one", chunk=0)
    b = Chunk(source="s", kind="code", path="a.py", text="two", chunk=0)
    assert a.content_hash != b.content_hash
    assert a.content_hash == Chunk(source="s", kind="code", path="a.py", text="one", chunk=0).content_hash


def test_to_doc_omits_unset_optionals_and_stamps_model():
    doc = Chunk(
        source="repo:n3ppy", kind="code", path="a.py", text="x", chunk=0,
        lang="python", line_start=1, line_end=80,
    ).to_doc("bge-m3@v1", "2026-08-25T00:00:00Z")

    assert doc["embed_model"] == "bge-m3@v1"
    assert doc["line_start"] == 1
    assert "page" not in doc and "repo" not in doc
