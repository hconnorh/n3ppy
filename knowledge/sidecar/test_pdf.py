"""PDF indexing tests.

Fixtures are generated rather than committed: a hand-built PDF is a few
hundred bytes of well-understood syntax, whereas a binary fixture in git is
opaque and unreviewable. Two cases matter — a PDF with a real text layer, and
a "scanned" one without, which must be skipped loudly rather than indexed as
empty documents.
"""

from pathlib import Path

import pytest

from indexer import build_chunks, extract_pdf_pages


def _pdf(pages: list[str]) -> bytes:
    """A minimal multi-page PDF. Pages with text get a content stream; a page
    with `None` gets none, which is what a scanned page looks like to pypdf."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font_id = None
    page_ids: list[int] = []
    content_ids: list[int | None] = []

    for text in pages:
        if text is None:
            content_ids.append(None)
            continue
        stream = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode()
        content_ids.append(add(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)))

    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pages_id = len(objects) + len(pages) + 1

    for content_id in content_ids:
        contents = b"/Contents %d 0 R " % content_id if content_id else b""
        page_ids.append(
            add(
                b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 300 300] %s"
                b"/Resources << /Font << /F1 %d 0 R >> >> >>"
                % (pages_id, contents, font_id)
            )
        )

    kids = b" ".join(b"%d 0 R" % pid for pid in page_ids)
    add(b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(page_ids)))
    catalog_id = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"

    xref_at = len(out)
    out += b"xref\n0 %d\n" % (len(objects) + 1)
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        catalog_id,
        xref_at,
    )
    return bytes(out)


@pytest.fixture
def text_pdf(tmp_path) -> Path:
    path = tmp_path / "invoice.pdf"
    path.write_bytes(_pdf(["HETZNER INVOICE PAGE ONE", "TOTAL DUE 9 EUR PAGE TWO"]))
    return path


@pytest.fixture
def scanned_pdf(tmp_path) -> Path:
    """Pages with no content stream — what a scan looks like without OCR."""
    path = tmp_path / "scanned.pdf"
    path.write_bytes(_pdf([None, None]))
    return path


def test_extract_returns_one_entry_per_page_with_text(text_pdf):
    pages = extract_pdf_pages(text_pdf)

    assert [number for number, _ in pages] == [1, 2]
    assert "PAGE ONE" in pages[0][1]
    assert "PAGE TWO" in pages[1][1]


def test_scanned_pdf_yields_nothing(scanned_pdf):
    assert extract_pdf_pages(scanned_pdf) == []


def test_unreadable_file_is_reported_not_raised(tmp_path):
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4\nthis is not a pdf")
    assert extract_pdf_pages(broken) == []


def _chunk_args():
    return dict(
        max_file_bytes=1_000_000, code_window=80, code_overlap=15,
        code_max_chars=4000, doc_chars=1600, doc_overlap=320,
    )


def test_pdf_chunks_carry_kind_and_page(tmp_path, text_pdf):
    chunks, seen = build_chunks(tmp_path, tmp_path, "inbox", **_chunk_args())

    assert seen == ["invoice.pdf"]
    assert {c.kind for c in chunks} == {"pdf"}
    assert sorted({c.page for c in chunks}) == [1, 2]
    # chunk indices are contiguous across pages, so ids stay unique
    assert [c.chunk for c in chunks] == list(range(len(chunks)))


def test_pdf_chunk_ids_are_stable(tmp_path, text_pdf):
    first, _ = build_chunks(tmp_path, tmp_path, "inbox", **_chunk_args())
    second, _ = build_chunks(tmp_path, tmp_path, "inbox", **_chunk_args())

    assert [c.id for c in first] == [c.id for c in second]


def test_scanned_pdf_is_skipped_entirely(tmp_path, scanned_pdf, caplog):
    chunks, seen = build_chunks(tmp_path, tmp_path, "inbox", **_chunk_args())

    assert chunks == [] and seen == []
    assert "pdf_skipped" in caplog.text
