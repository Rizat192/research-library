"""Self-contained tests for the read-only local dashboard (delete dashboard/ to remove)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

DASH_DIR = Path(__file__).resolve().parent
if str(DASH_DIR) not in sys.path:
    sys.path.insert(0, str(DASH_DIR))

import app  # noqa: E402


def test_static_and_font_assets_exist():
    assert (DASH_DIR / "index.html").is_file()
    assert (DASH_DIR / "style.css").is_file()
    assert (DASH_DIR / "app.js").is_file()
    assert (DASH_DIR / "fonts" / "Geist-Variable.woff2").stat().st_size > 10_000
    assert (DASH_DIR / "fonts" / "GeistMono-Variable.woff2").stat().st_size > 10_000


def test_frontmatter_handles_lf_and_crlf():
    fm, body = app.frontmatter("---\nid: test\n---\nHello")
    assert fm == "id: test"
    assert body == "Hello"

    fm2, body2 = app.frontmatter("---\r\nid: win\r\n---\r\nWorld\r\n")
    assert fm2 == "id: win"
    assert body2 == "World\n"

    fm3, body3 = app.frontmatter("Plain body")
    assert fm3 == ""
    assert body3 == "Plain body"


def test_safe_pid_and_child_reject_traversal():
    assert app._safe_pid("2612.14240") == "2612.14240"
    assert app._safe_pid("d2l-linear-regression") == "d2l-linear-regression"
    for bad in ("", "../secret", "a/b", "a\\b", "foo..bar", "x\x00y"):
        with pytest.raises(ValueError):
            app._safe_pid(bad)

    with pytest.raises(ValueError):
        app._safe_child(DASH_DIR / "fonts", "..", "app.py")


@pytest.mark.library
def test_papers_payload_shape_and_audit_cache():
    ps = app.papers()
    assert len(ps) > 0
    required = {
        "id", "title", "published", "added", "venue", "url",
        "source_type", "source", "card", "tokens", "tags",
        "refs", "sections", "figures", "defects",
    }
    assert required.issubset(ps[0].keys())
    assert any(p["added"] for p in ps)
    assert any(p["source_type"] for p in ps)

    # Second call hits mtime-based audit cache and returns identical data
    ps2 = app.papers()
    assert len(ps2) == len(ps)
    assert ps2[0]["defects"] == ps[0]["defects"]


@pytest.mark.library
def test_paper_and_section_read():
    ps = app.papers()
    pid = ps[0]["id"]
    detail = app.paper(pid)
    assert detail["id"] == pid
    assert "gate" in detail and isinstance(detail["gate"]["score"], int)
    if detail["sections"]:
        sec = app.section(pid, detail["sections"][0]["sec_order"])
        assert sec.get("heading")


def test_calls_returns_list():
    cs = app.calls()
    assert isinstance(cs, list)


def test_search_validation():
    assert app.search("", "hybrid", "all", 10) == []
    with pytest.raises(ValueError):
        app.search("test", "invalid_mode", "all", 10)
    with pytest.raises(ValueError):
        app.search("test", "hybrid", "invalid_scope", 10)


@pytest.mark.library
def test_related_and_citation_endpoints():
    ps = app.papers()
    pid = ps[0]["id"]
    rel = app.related(pid, k=4)
    assert rel["id"] == pid
    assert isinstance(rel["related"], list)
    assert isinstance(rel["cites"], list) and isinstance(rel["cited_by"], list)

    for style in ("bibtex", "ieee", "gost"):
        cit = app.citation(pid, style=style)
        assert cit["id"] == pid and cit["style"] == style and len(cit["citation"]) > 20
    with pytest.raises(ValueError):
        app.citation(pid, style="unknown_style")


@pytest.mark.library("bookshelf/Dive-into-Deep-Learning-pytorch.pdf", "papers/d2l-attention.md")
def test_bookshelf_listing_cover_and_item():
    books = app.bookshelf()
    assert len(books) >= 1
    d2l = next((b for b in books if "deep-learning" in b["slug"]), None)
    assert d2l is not None
    assert d2l["title"] == "Dive into Deep Learning"
    assert d2l["year"] == "2026"
    assert d2l["pages"] > 3000
    assert d2l["size_bytes"] > 10_000_000
    assert 0.62 <= d2l["ratio"] <= 0.85
    assert d2l["indexed_chapters"] >= 30
    assert d2l["cover_url"].startswith("/bookshelf-cover/")
    assert d2l["pdf_url"].startswith("/bookshelf/") and "?v=" in d2l["pdf_url"]

    venv_py = app.ROOT / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        assert Path(app._preferred_python()).resolve() == venv_py.resolve()

    # Cover renders Page 1 of the actual PDF as JPEG and caches in RAM
    pdf_path = app._safe_child(app.BOOKSHELF_DIR, d2l["filename"])
    jpeg1, etag1 = app._render_pdf_cover(pdf_path)
    assert jpeg1.startswith(b"\xff\xd8\xff") and len(jpeg1) > 10_000
    jpeg2, etag2 = app._render_pdf_cover(pdf_path)
    assert jpeg1 == jpeg2 and etag1 == etag2

    # Item detail includes sorted indexed chapters
    detail = app.bookshelf_item(d2l["slug"])
    assert detail["slug"] == d2l["slug"]
    assert len(detail["chapters"]) == d2l["indexed_chapters"]
    assert detail["chapters"][0]["id"].startswith("d2l-")

    with pytest.raises(FileNotFoundError):
        app.bookshelf_item("nonexistent-book-slug")


def test_byte_range_parsing_and_bookshelf_path_safety():
    assert app._parse_byte_range("bytes=0-1023", 5000) == (0, 1023)
    assert app._parse_byte_range("bytes=1000-", 5000) == (1000, 4999)
    assert app._parse_byte_range("bytes=-500", 5000) == (4500, 4999)
    assert app._parse_byte_range("bytes=0-99999", 5000) == (0, 4999)
    assert app._parse_byte_range("", 5000) is None
    with pytest.raises(ValueError):
        app._parse_byte_range("bytes=6000-7000", 5000)
    with pytest.raises(ValueError):
        app._parse_byte_range("bytes=500-100", 5000)
    with pytest.raises(ValueError):
        app._safe_child(app.BOOKSHELF_DIR, "..", "cli.py")


@pytest.mark.library("bookshelf/Dive-into-Deep-Learning-pytorch.pdf", "papers/d2l-attention.md")
def test_bookshelf_http_range_streaming_and_etag():
    import http.client
    import threading

    books = app.bookshelf()
    d2l = next(b for b in books if "deep-learning" in b["slug"])

    srv = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)

        # Cover endpoint + ETag 304
        conn.request("GET", d2l["cover_url"])
        r1 = conn.getresponse()
        body1 = r1.read()
        etag = r1.getheader("ETag")
        assert r1.status == 200
        assert r1.getheader("Content-Type") == "image/jpeg"
        assert body1.startswith(b"\xff\xd8\xff") and etag

        conn.request("GET", d2l["cover_url"], headers={"If-None-Match": etag})
        r2 = conn.getresponse()
        r2.read()
        assert r2.status == 304

        # PDF Range streaming (206 Partial Content)
        conn.request("GET", d2l["pdf_url"], headers={"Range": "bytes=0-1023"})
        r3 = conn.getresponse()
        chunk = r3.read()
        assert r3.status == 206
        assert r3.getheader("Content-Type") == "application/pdf"
        assert r3.getheader("Accept-Ranges") == "bytes"
        assert r3.getheader("Content-Range", "").startswith("bytes 0-1023/")
        assert len(chunk) == 1024 and chunk.startswith(b"%PDF-")

        # HEAD request on PDF
        conn.request("HEAD", d2l["pdf_url"])
        r4 = conn.getresponse()
        assert r4.status == 200 and r4.getheader("Accept-Ranges") == "bytes"
        assert r4.getheader("ETag")
        assert r4.read() == b""

        # Path traversal blocked
        conn.request("GET", "/bookshelf/..%2Fcli.py")
        r5 = conn.getresponse()
        r5.read()
        assert r5.status in (400, 404)

        # Vendored offline KaTeX endpoints + traversal protection
        conn.request("GET", "/vendor/katex/katex.min.js")
        rk1 = conn.getresponse()
        assert rk1.status == 200 and "javascript" in (rk1.getheader("Content-Type") or "")
        assert len(rk1.read()) > 100_000

        conn.request("GET", "/vendor/katex/katex.min.css")
        rk2 = conn.getresponse()
        assert rk2.status == 200 and "text/css" in (rk2.getheader("Content-Type") or "")
        assert len(rk2.read()) > 10_000

        conn.request("GET", "/vendor/katex/..%2F..%2Fapp.py")
        rk3 = conn.getresponse()
        rk3.read()
        assert rk3.status in (400, 404)

        # Read-only library graph API
        conn.request("GET", "/api/library-graph")
        rg = conn.getresponse()
        assert rg.status == 200
        import json as _json
        gdata = _json.loads(rg.read().decode("utf-8"))
        assert gdata["stats"]["papers"] >= 100
        assert gdata["stats"]["books"] >= 2
        assert len(gdata["nodes"]) == gdata["stats"]["papers"] + gdata["stats"]["books"]
        assert len(gdata["top_tags"]) >= 1
        assert any(e["kind"] == "cite" for e in gdata["edges"])
        assert any(e["kind"] == "semantic" for e in gdata["edges"])
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.library("bookshelf/Dive-into-Deep-Learning-pytorch.pdf", "papers/d2l-attention.md", "bookshelf/scikit-learn-1.10.0-user-guide.pdf")
def test_bookshelf_toc_monotonic_page_matching():
    detail = app.bookshelf_item("dive-into-deep-learning-pytorch")
    assert isinstance(detail.get("pdf_toc"), list) and len(detail["pdf_toc"]) > 10
    by_id = {c["id"]: c for c in detail["chapters"]}
    assert by_id["d2l-attention"]["pdf_page"] == 782
    assert by_id["d2l-mdl-linear-algebra"]["pdf_page"] == 1954
    pages = [c["pdf_page"] for c in detail["chapters"] if c["pdf_page"] is not None]
    assert len(pages) >= 25
    assert pages == sorted(pages)

    # Also verify Scikit-Learn 1.10 User Guide book & all 15 matched chapter pages
    sk_detail = app.bookshelf_item("scikit-learn-1-10-0-user-guide")
    assert sk_detail["title"] == "Scikit-Learn 1.10 User Guide"
    assert sk_detail["year"] == "2026"
    assert sk_detail["pages"] >= 400
    assert sk_detail["indexed_chapters"] == 15
    assert len(sk_detail["chapters"]) == 15
    sk_pages = [c["pdf_page"] for c in sk_detail["chapters"]]
    assert all(isinstance(p, int) and p >= 2 for p in sk_pages)
    assert sk_pages == sorted(sk_pages)


@pytest.mark.library
def test_citations_batch_graph_and_cross_tier():
    ps = app.papers()
    ids = ",".join(p["id"] for p in ps[:3])
    for style in ("bibtex", "ieee", "gost"):
        res = app.citations_batch(ids, style=style)
        assert res["count"] == 3 and res["style"] == style and len(res["citation"]) > 40
    with pytest.raises(ValueError):
        app.citations_batch(ids, style="unknown")
    with pytest.raises(ValueError):
        app.citations_batch("../bad", style="bibtex")
    with pytest.raises(ValueError):
        app.citations_batch("", style="bibtex")

    g = app.citations_graph()
    assert isinstance(g.get("nodes"), list) and isinstance(g.get("edges"), list)
    if g["edges"]:
        assert {"source", "target", "method"}.issubset(g["edges"][0].keys())
        assert {"id", "title", "in_degree", "out_degree"}.issubset(g["nodes"][0].keys())

    ct = app.cross_tier_report()
    assert isinstance(ct, list)


def test_dashboard_ui_is_english_only():
    import re

    cyr = re.compile(r"[\u0400-\u04FF]")
    for fname in ("index.html", "style.css", "app.js"):
        text = (DASH_DIR / fname).read_text(encoding="utf-8")
        assert not cyr.search(text), f"Unexpected Cyrillic character in {fname}"



