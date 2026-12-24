"""Local dashboard for the research library.

Run:  python dashboard/app.py   then open http://127.0.0.1:8765
Reads index/research.db, papers/, cards/, refs/, figures/, logs/ and calls the library's own search.
Only the Documents page (docs_api.py) writes: uploads and corrections. Nothing in the system imports this folder: delete it to remove the dashboard.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from collections import OrderedDict
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "evals") not in sys.path:
    sys.path.insert(0, str(ROOT / "evals"))

HERE = Path(__file__).resolve().parent
DB_PATH = ROOT / "index" / "research.db"
BOOKSHELF_DIR = ROOT / "bookshelf"
PORT = 8765
RESTART_EXIT_CODE = 75
COVER_CACHE_MAX = 64
PDF_CHUNK_SIZE = 256 * 1024

_store = None  # loads embedding model lazily on first search
_store_sig: tuple[int, int] | None = None
_store_lock = threading.Lock()

_audit_cache: dict[str, tuple[tuple[int, int, int, int], dict]] = {}
_audit_lock = threading.Lock()

_graph_cache: tuple[tuple[int, int], dict] | None = None
_graph_lock = threading.Lock()

_pdf_meta_cache: dict[str, tuple[tuple[int, int], dict]] = {}
_pdf_cover_cache: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
_bookshelf_lock = threading.Lock()

_restart_lock = threading.Lock()
_restarting = False

_STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8", "no-store"),
    "/index.html": ("index.html", "text/html; charset=utf-8", "no-store"),
    "/style.css": ("style.css", "text/css; charset=utf-8", "no-store"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8", "no-store"),
    "/documents": ("documents.html", "text/html; charset=utf-8", "no-store"),
    "/documents.js": ("documents.js", "text/javascript; charset=utf-8", "no-store"),
}


def db() -> sqlite3.Connection:
    if not DB_PATH.exists():  # new library: create the empty database
        from research_kb.store import ResearchStore

        ResearchStore()
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _file_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _db_sig() -> tuple[int, int]:
    db_m, _ = _file_sig(DB_PATH)
    wal_m, _ = _file_sig(Path(f"{DB_PATH}-wal"))
    return (db_m, wal_m)


def _safe_pid(pid: str) -> str:
    pid = (pid or "").strip()
    if not pid or "/" in pid or "\\" in pid or ".." in pid or "\x00" in pid:
        raise ValueError(f"Invalid paper id: {pid!r}")
    return pid


def _safe_child(base: Path, *parts: str) -> Path:
    base_res = base.resolve()
    target = base_res.joinpath(*parts).resolve()
    if not target.is_relative_to(base_res):
        raise ValueError("Path escapes allowed directory")
    return target


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def frontmatter(text: str) -> tuple[str, str]:
    norm = text.replace("\r\n", "\n")
    if norm.startswith("---\n") and (end := norm.find("\n---\n", 4)) != -1:
        return norm[4:end], norm[end + 5 :]
    return "", norm


def audit(pid: str) -> dict:
    pid = _safe_pid(pid)
    md_path = _safe_child(ROOT / "papers", f"{pid}.md")
    ref_path = _safe_child(ROOT / "refs", f"{pid}.json")
    sig = (*_file_sig(md_path), *_file_sig(ref_path))

    with _audit_lock:
        cached = _audit_cache.get(pid)
        if cached and cached[0] == sig:
            return cached[1]

    from extraction_audit import audit_paper  # read-only detectors of the audit script

    ref_raw = read(ref_path)
    count = json.loads(ref_raw).get("count", 0) if ref_raw else 0
    result = audit_paper(pid, read(md_path), count)

    with _audit_lock:
        _audit_cache[pid] = (sig, result)
    return result


def papers() -> list[dict]:
    with closing(db()) as c:
        rows = c.execute(
            """select p.paper_id, p.title, p.published, p.indexed_at, p.venue, p.url, p.source_type, p.extraction_method,
                      p.card_quality, p.est_tokens, p.tags_json, p.ref_count, count(s.section_id) n
               from papers p left join sections s on s.paper_id = p.paper_id
               group by p.paper_id order by p.published desc"""
        ).fetchall()
    figs_root = ROOT / "figures"
    out = []
    for r in rows:
        pid = r["paper_id"]
        fig_dir = figs_root / pid
        fig_count = sum(1 for p in fig_dir.iterdir() if p.suffix == ".png") if fig_dir.is_dir() else 0
        out.append(
            {
                "id": pid,
                "title": r["title"] or "",
                "published": (r["published"] or "")[:10],
                "added": r["indexed_at"] or "",
                "venue": r["venue"] or "",
                "url": r["url"] or "",
                "source_type": r["source_type"] or "",
                "source": r["extraction_method"] or "",
                "card": r["card_quality"] or "",
                "tokens": r["est_tokens"] or 0,
                "tags": json.loads(r["tags_json"] or "[]"),
                "refs": r["ref_count"] or 0,
                "sections": r["n"] or 0,
                "figures": fig_count,
                "defects": audit(pid),
            }
        )
    return out


def paper(pid: str) -> dict:
    from research_kb.cleaner import score_cleaned_markdown

    pid = _safe_pid(pid)
    meta, body = frontmatter(read(_safe_child(ROOT / "papers", f"{pid}.md")))
    _, card = frontmatter(read(_safe_child(ROOT / "cards", f"{pid}.md")))
    with closing(db()) as c:
        secs = [
            dict(r)
            for r in c.execute(
                "select sec_order, heading, level, is_appendix, est_tokens from sections where paper_id=? order by sec_order",
                (pid,),
            )
        ]
        notes = [r[0] for r in c.execute("select note_text from notes where paper_id=? order by note_id desc", (pid,))]
    figs = json.loads(read(_safe_child(ROOT / "figures", pid, "index.json")) or "[]")
    refs = json.loads(read(_safe_child(ROOT / "refs", f"{pid}.json")) or "{}").get("references", [])
    gate = score_cleaned_markdown(re.sub(r"^> \*\[image:.*$", "", body, flags=re.M), [], expect_references=False)
    return {
        "id": pid,
        "meta": meta,
        "card": card,
        "sections": secs,
        "figures": figs,
        "refs": refs,
        "notes": notes,
        "gate": {"score": gate[0], "issues": gate[1]},
        "defects": audit(pid),
    }


def section(pid: str, order: int) -> dict:
    pid = _safe_pid(pid)
    with closing(db()) as c:
        r = c.execute(
            "select heading, content from sections where paper_id=? and sec_order=?",
            (pid, order),
        ).fetchone()
    return dict(r) if r else {}


def _get_store():
    global _store, _store_sig
    sig = _db_sig()
    if _store is None or _store_sig != sig:
        from research_kb.store import ResearchStore

        _store = ResearchStore()
        _store_sig = sig
    return _store


def search(q: str, mode: str, scope: str, k: int) -> list[dict]:
    q = (q or "").strip()
    if not q:
        return []
    if mode not in ("hybrid", "bm25", "semantic"):
        raise ValueError(f"Unsupported mode: {mode}")
    if scope not in ("all", "cards", "sections"):
        raise ValueError(f"Unsupported scope: {scope}")
    k = max(1, min(100, k))

    with _store_lock:
        hits = _get_store().search(q, mode=mode, scope=scope, top_k=k)
    return [
        {
            "id": h.paper_id,
            "title": h.title,
            "score": round(h.score, 4),
            "section": h.section_heading,
            "snippet": h.snippet,
            "match": h.match_type,
        }
        for h in hits
    ]


def related(pid: str, k: int = 8) -> dict:
    """Return semantic neighbors plus internal library citation links (strictly read-only)."""
    pid = _safe_pid(pid)
    k = max(1, min(20, k))
    with _store_lock:
        neighbors = _get_store().find_related_papers(pid, top_k=k)
    cites: list[dict] = []
    cited_by: list[dict] = []
    with closing(db()) as c:
        try:
            cites = [
                dict(r)
                for r in c.execute(
                    """select c.cited_paper_id as paper_id, p.title, p.published, p.venue, c.match_method
                       from citations c join papers p on p.paper_id = c.cited_paper_id
                       where c.citing_paper_id = ? order by p.published desc""",
                    (pid,),
                ).fetchall()
            ]
            cited_by = [
                dict(r)
                for r in c.execute(
                    """select c.citing_paper_id as paper_id, p.title, p.published, p.venue, c.match_method
                       from citations c join papers p on p.paper_id = c.citing_paper_id
                       where c.cited_paper_id = ? order by p.published desc""",
                    (pid,),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            pass
    return {"id": pid, "related": neighbors, "cites": cites, "cited_by": cited_by}


def citation(pid: str, style: str = "bibtex") -> dict:
    """Format a verified BibTeX/IEEE/GOST citation strictly from read-only SQLite metadata."""
    from research_kb.citations import format_citations

    pid = _safe_pid(pid)
    with closing(db()) as c:
        r = c.execute(
            """select paper_id, title, authors_json, published, venue, url, source_type,
                      extraction_method, tags_json, arxiv_categories_json
               from papers where paper_id = ?""",
            (pid,),
        ).fetchone()
    if r is None:
        raise FileNotFoundError(f"Paper not found: {pid}")
    return {"id": pid, "style": style, "citation": format_citations([dict(r)], style=style)}


def retrieval_eval(name: str) -> dict:
    import yaml

    path = _safe_child(ROOT / "evals", Path(name).name)
    if not path.is_file():
        raise FileNotFoundError(f"Eval set not found: {path.name}")
    queries = yaml.load(read(path), Loader=yaml.BaseLoader) or []
    out = {}
    total = len(queries)
    for mode in ("hybrid", "bm25", "semantic"):
        r1 = r5 = 0.0
        misses = []
        for item in queries:
            rel = set(item["relevant"])
            got = [h["id"] for h in search(item["q"], mode, "all", 10)]
            r1 += bool(rel & set(got[:1]))
            r5 += (len(rel & set(got[:5])) / len(rel)) if rel else 0.0
            if not rel <= set(got[:5]):
                misses.append({"q": item["q"], "want": sorted(rel), "got": got[:3]})
        out[mode] = {
            "n": total,
            "r1": round(r1 / total, 2) if total else 0.0,
            "r5": round(r5 / total, 2) if total else 0.0,
            "misses": misses,
        }
    return out


def calls() -> list[dict]:
    """Last 3000 MCP tool calls from the server's log, newest first."""
    log = ROOT / "logs" / "mcp_calls.jsonl"
    if not log.exists():
        return []
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-3000:]
    out = []
    for ln in reversed(lines):
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


_JUNK_PDF_TITLES = {"untitled", "document", "microsoft word", "slide 1", "presentation"}


def _book_slug_base(stem: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (stem or "").lower()).strip("-")
    return slug or "book"


def _pretty_book_title(stem: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[-_]+", " ", stem or "")).strip() or "Untitled Book"


def _norm_tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _clean_pdf_title(raw_title: str, stem: str) -> str:
    t = re.sub(r"\s+", " ", (raw_title or "")).strip()
    low = t.lower()
    if not t or low in _JUNK_PDF_TITLES or low.endswith((".pdf", ".tex", ".dvi", ".docx")):
        return _pretty_book_title(stem)
    return t


def _extract_pdf_year(meta: dict, stem: str) -> str:
    """Extract a 4-digit publication/creation year from PDF metadata or filename stem."""
    for key in ("creationDate", "modDate"):
        val = str(meta.get(key) or "")
        m = re.search(r"(?:19|20)\d{2}", val)
        if m:
            return m.group(0)
    m = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", stem or "")
    return m.group(1) if m else ""


def _read_pdf_info(path: Path) -> dict:
    """Read PDF metadata and cover aspect ratio (strictly read-only, mtime-cached in RAM)."""
    sig = _file_sig(path)
    key = path.name
    with _bookshelf_lock:
        cached = _pdf_meta_cache.get(key)
        if cached and cached[0] == sig:
            return cached[1]

    info = {
        "title": _pretty_book_title(path.stem),
        "author": "",
        "year": _extract_pdf_year({}, path.stem),
        "pages": 0,
        "ratio": 0.72,
        "toc": [],
    }
    try:
        import pymupdf

        with pymupdf.open(str(path)) as doc:
            meta = doc.metadata or {}
            pages = len(doc)
            ratio = 0.72
            if pages > 0:
                rect = doc[0].rect
                if rect.width > 0 and rect.height > 0:
                    ratio = round(max(0.62, min(0.85, rect.width / rect.height)), 4)
            toc_entries: list[dict] = []
            try:
                raw_toc = doc.get_toc() or []
                lvl1 = [(str(t).strip(), int(pg)) for lvl, t, pg in raw_toc if lvl == 1 and str(t).strip() and int(pg) >= 1]
                chosen = lvl1 if len(lvl1) >= 3 else [
                    (str(t).strip(), int(pg)) for lvl, t, pg in raw_toc if lvl <= 2 and str(t).strip() and int(pg) >= 1
                ]
                seen_toc: set[tuple[str, int]] = set()
                for t, pg in chosen:
                    k = (t, pg)
                    if k in seen_toc:
                        continue
                    seen_toc.add(k)
                    toc_entries.append({"title": t, "page": pg})
                    if len(toc_entries) >= 400:
                        break
            except Exception:
                toc_entries = []
            info = {
                "title": _clean_pdf_title(meta.get("title", ""), path.stem),
                "author": re.sub(r"\s+", " ", (meta.get("author") or "")).strip(),
                "year": _extract_pdf_year(meta, path.stem),
                "pages": pages,
                "ratio": ratio,
                "toc": toc_entries,
            }
    except Exception:
        pass

    with _bookshelf_lock:
        _pdf_meta_cache[key] = (sig, info)
    return info


def _render_pdf_cover(path: Path) -> tuple[bytes, str]:
    """Render Page 1 of a bookshelf PDF as a crisp JPEG in memory (strictly read-only)."""
    sig = _file_sig(path)
    etag = f'"{sig[0]:x}-{sig[1]:x}"'
    cache_key = (path.name, sig[0], sig[1])
    with _bookshelf_lock:
        hit = _pdf_cover_cache.get(cache_key)
        if hit is not None:
            _pdf_cover_cache.move_to_end(cache_key)
            return hit, etag

    import pymupdf

    with pymupdf.open(str(path)) as doc:
        if len(doc) == 0:
            raise ValueError("PDF has no pages")
        page = doc[0]
        scale = 460.0 / max(1.0, float(page.rect.width))
        scale = max(0.3, min(3.0, scale))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        data = pix.tobytes("jpeg", jpg_quality=86)

    with _bookshelf_lock:
        _pdf_cover_cache[cache_key] = data
        _pdf_cover_cache.move_to_end(cache_key)
        while len(_pdf_cover_cache) > COVER_CACHE_MAX:
            _pdf_cover_cache.popitem(last=False)
    return data, etag


def _indexed_book_groups() -> list[dict]:
    """Summarize indexed books from SQLite (read-only) for matching against bookshelf PDFs."""
    if not DB_PATH.exists():
        return []
    with closing(db()) as c:
        rows = c.execute(
            """select venue, count(*) as ch_count, coalesce(sum(est_tokens), 0) as tokens,
                      min(paper_id) as first_id, max(substr(published, 1, 4)) as pub_year
               from papers
               where (source_type = 'book' or extraction_method = 'book_markdown')
                 and coalesce(venue, '') != ''
               group by venue"""
        ).fetchall()
    return [
        {
            "venue": r["venue"],
            "tokens_list": _norm_tokens(r["venue"]),
            "chapters": r["ch_count"] or 0,
            "est_tokens": r["tokens"] or 0,
            "first_paper_id": r["first_id"] or "",
            "year": (r["pub_year"] or "").strip(),
        }
        for r in rows
    ]


def _match_indexed_book(title: str, stem: str, groups: list[dict]) -> dict | None:
    title_toks = _norm_tokens(title)
    stem_toks = _norm_tokens(stem)
    hay_set = set(title_toks) | set(stem_toks)
    best = None
    best_len = 0
    for g in groups:
        vtoks = g["tokens_list"]
        if not vtoks:
            continue
        if vtoks == title_toks or vtoks == stem_toks:
            return g
        if len(vtoks) >= 2 and set(vtoks).issubset(hay_set) and len(vtoks) > best_len:
            best = g
            best_len = len(vtoks)
        elif len(title_toks) >= 2 and set(title_toks).issubset(set(vtoks)) and len(title_toks) > best_len:
            best = g
            best_len = len(title_toks)
    return best


def _chapter_sort_key(title: str, paper_id: str) -> tuple[int, int, str]:
    m = re.search(r"Ch\.\s*(\d+):", title or "")
    if m:
        return (1, int(m.group(1)), title.lower())
    low = (title or "").lower()
    for idx, kw in enumerate(("preface", "installation", "notation", "introduction")):
        if kw in low:
            return (0, idx, low)
    return (2, 0, (title or paper_id).lower())


def bookshelf() -> list[dict]:
    """List all PDFs in bookshelf/ with real cover URLs, metadata, and optional indexed chapter links."""
    if not BOOKSHELF_DIR.is_dir():
        return []
    pdfs = sorted(
        (p for p in BOOKSHELF_DIR.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"),
        key=lambda p: p.name.lower(),
    )
    groups = _indexed_book_groups()
    used_slugs: set[str] = set()
    items = []
    for p in pdfs:
        base = _book_slug_base(p.stem)
        slug = base
        n = 2
        while slug in used_slugs:
            slug = f"{base}-{n}"
            n += 1
        used_slugs.add(slug)

        mtime_ns, size_bytes = _file_sig(p)
        info = _read_pdf_info(p)
        matched = _match_indexed_book(info["title"], p.stem, groups)
        encoded_name = quote(p.name)
        mod_iso = datetime.fromtimestamp(mtime_ns / 1e9, tz=timezone.utc).isoformat() if mtime_ns else ""
        items.append(
            {
                "slug": slug,
                "filename": p.name,
                "title": info["title"],
                "author": info["author"],
                "year": (matched["year"] if matched and matched.get("year") else info.get("year", "")),
                "pages": info["pages"],
                "size_bytes": size_bytes,
                "ratio": info["ratio"],
                "modified": mod_iso,
                "mtime_ns": mtime_ns,
                "cover_url": f"/bookshelf-cover/{encoded_name}?v={mtime_ns}",
                "pdf_url": f"/bookshelf/{encoded_name}?v={mtime_ns}",
                "indexed_venue": matched["venue"] if matched else "",
                "indexed_chapters": matched["chapters"] if matched else 0,
                "indexed_tokens": matched["est_tokens"] if matched else 0,
                "first_paper_id": matched["first_paper_id"] if matched else "",
            }
        )
    items.sort(key=lambda x: (-x["mtime_ns"], x["title"].lower(), x["filename"].lower()))
    for it in items:
        it.pop("mtime_ns", None)
    return items


def _match_chapter_to_toc_page(clean_title: str, toc: list[dict], prev_page: int) -> int | None:
    """Match an indexed book chapter title monotonically against PDF TOC entries (avoids duplicate names like Linear Algebra)."""
    if not toc:
        return None
    norm_t = re.sub(r"[^a-z0-9]+", " ", (clean_title or "").lower()).strip()
    if not norm_t:
        return None
    # 1. Exact normalized match at or after prev_page
    for entry in toc:
        nt = re.sub(r"[^a-z0-9]+", " ", entry["title"].lower()).strip()
        if nt == norm_t and entry["page"] >= prev_page:
            return int(entry["page"])
    # 2. Substring match at or after prev_page
    for entry in toc:
        nt = re.sub(r"[^a-z0-9]+", " ", entry["title"].lower()).strip()
        if entry["page"] >= prev_page and len(nt) >= 4 and (norm_t in nt or nt in norm_t):
            return int(entry["page"])
    # 3. Fallback: first exact normalized match anywhere
    for entry in toc:
        nt = re.sub(r"[^a-z0-9]+", " ", entry["title"].lower()).strip()
        if nt == norm_t:
            return int(entry["page"])
    return None


def bookshelf_item(slug: str) -> dict:
    """Return a single bookshelf PDF item plus its sorted indexed chapters (with PDF #page=N) and PDF TOC."""
    slug = (slug or "").strip()
    if not slug:
        raise ValueError("Missing book slug")
    items = bookshelf()
    item = next((x for x in items if x["slug"] == slug), None)
    if item is None:
        raise FileNotFoundError(f"Book not found: {slug}")

    pdf_path = _safe_child(BOOKSHELF_DIR, item["filename"])
    pdf_info = _read_pdf_info(pdf_path)
    toc: list[dict] = list(pdf_info.get("toc") or [])

    chapters: list[dict] = []
    venue = item.get("indexed_venue") or ""
    if venue and DB_PATH.exists():
        with closing(db()) as c:
            rows = c.execute(
                """select p.paper_id, p.title, p.est_tokens, p.ref_count, p.card_quality,
                          count(s.section_id) as sections
                   from papers p left join sections s on s.paper_id = p.paper_id
                   where p.venue = ? and (p.source_type = 'book' or p.extraction_method = 'book_markdown')
                   group by p.paper_id""",
                (venue,),
            ).fetchall()
        raw = [
            {
                "id": r["paper_id"],
                "title": r["title"] or "",
                "tokens": r["est_tokens"] or 0,
                "refs": r["ref_count"] or 0,
                "card": r["card_quality"] or "",
                "sections": r["sections"] or 0,
                "pdf_page": None,
            }
            for r in rows
        ]
        raw.sort(key=lambda ch: _chapter_sort_key(ch["title"], ch["id"]))
        prev_page = 1
        for ch in raw:
            clean_ch = re.sub(r"^" + re.escape(venue) + r"(?:,\s*Ch\.\s*\d+)?:\s*", "", ch["title"], flags=re.I).strip()
            pg = _match_chapter_to_toc_page(clean_ch, toc, prev_page)
            if pg is not None:
                ch["pdf_page"] = pg
                if pg >= prev_page:
                    prev_page = pg
        chapters = raw
    return {**item, "chapters": chapters, "pdf_toc": toc[:120]}


def citations_batch(ids_csv: str, style: str = "bibtex") -> dict:
    """Format verified BibTeX/IEEE/GOST citations for multiple paper IDs (strictly read-only)."""
    from research_kb.citations import format_citations

    raw_ids = [x.strip() for x in (ids_csv or "").split(",") if x.strip()]
    seen: set[str] = set()
    clean_ids: list[str] = []
    for raw in raw_ids:
        pid = _safe_pid(raw)
        if pid not in seen:
            seen.add(pid)
            clean_ids.append(pid)
        if len(clean_ids) >= 500:
            break
    if not clean_ids:
        raise ValueError("No paper IDs provided")
    qmarks = ",".join("?" * len(clean_ids))
    with closing(db()) as c:
        rows = c.execute(
            f"""select paper_id, title, authors_json, published, venue, url, source_type,
                       extraction_method, tags_json, arxiv_categories_json
                from papers where paper_id in ({qmarks})""",
            clean_ids,
        ).fetchall()
    by_id = {r["paper_id"]: dict(r) for r in rows}
    ordered = [by_id[pid] for pid in clean_ids if pid in by_id]
    if not ordered:
        raise FileNotFoundError("No matching papers found")
    return {
        "count": len(ordered),
        "style": style,
        "citation": format_citations(ordered, style=style),
    }


def citations_graph() -> dict:
    """Return internal library citation graph (edges + connected nodes with in/out degrees)."""
    if not DB_PATH.exists():
        return {"edges": [], "nodes": []}
    with closing(db()) as c:
        try:
            edge_rows = c.execute(
                """select citing_paper_id, cited_paper_id, match_method
                   from citations
                   order by cited_paper_id, citing_paper_id"""
            ).fetchall()
        except sqlite3.OperationalError:
            return {"edges": [], "nodes": []}
        if not edge_rows:
            return {"edges": [], "nodes": []}
        in_deg: dict[str, int] = {}
        out_deg: dict[str, int] = {}
        edges: list[dict] = []
        node_ids: set[str] = set()
        for r in edge_rows:
            src, dst = r["citing_paper_id"], r["cited_paper_id"]
            edges.append({"source": src, "target": dst, "method": r["match_method"] or ""})
            out_deg[src] = out_deg.get(src, 0) + 1
            in_deg[dst] = in_deg.get(dst, 0) + 1
            node_ids.add(src)
            node_ids.add(dst)
        qmarks = ",".join("?" * len(node_ids))
        prows = c.execute(
            f"select paper_id, title, published, venue from papers where paper_id in ({qmarks})",
            list(node_ids),
        ).fetchall()
    nodes = [
        {
            "id": r["paper_id"],
            "title": r["title"] or r["paper_id"],
            "published": (r["published"] or "")[:10],
            "venue": r["venue"] or "",
            "in_degree": in_deg.get(r["paper_id"], 0),
            "out_degree": out_deg.get(r["paper_id"], 0),
        }
        for r in prows
    ]
    nodes.sort(key=lambda n: (-n["in_degree"], -n["out_degree"], n["id"]))
    return {"edges": edges, "nodes": nodes}


def library_graph() -> dict:
    """Read-only visual graph of the library: papers + collapsed books, citation + semantic + tag edges."""
    global _graph_cache
    if not DB_PATH.exists():
        return {"nodes": [], "edges": [], "top_tags": [], "stats": {"papers": 0, "books": 0, "edges": 0}}
    sig = _db_sig()
    with _graph_lock:
        if _graph_cache is not None and _graph_cache[0] == sig:
            return _graph_cache[1]

    import numpy as np

    with closing(db()) as c:
        rows = c.execute(
            """select paper_id, title, published, venue, source_type, extraction_method,
                      tags_json, est_tokens, embedding
               from papers
               order by published desc, paper_id"""
        ).fetchall()
        try:
            cite_rows = c.execute("select citing_paper_id, cited_paper_id, match_method from citations").fetchall()
        except sqlite3.OperationalError:
            cite_rows = []

    bs_by_venue: dict[str, str] = {}
    try:
        for b in bookshelf():
            v = b.get("indexed_venue") or ""
            if v:
                bs_by_venue[v] = b["slug"]
    except Exception:
        bs_by_venue = {}

    paper_to_node: dict[str, str] = {}
    tag_global: dict[str, int] = {}
    parsed_rows: list[dict] = []
    for r in rows:
        tags = json.loads(r["tags_json"] or "[]")
        for t in tags:
            tag_global[t] = tag_global.get(t, 0) + 1
        parsed_rows.append({"r": r, "tags": tags})

    nodes: list[dict] = []
    node_vecs: list[np.ndarray | None] = []
    book_buckets: dict[str, dict] = {}
    book_count = 0
    paper_count = 0

    for item in parsed_rows:
        r = item["r"]
        tags: list[str] = item["tags"]
        pid = r["paper_id"]
        is_book = (r["source_type"] == "book") or (r["extraction_method"] == "book_markdown")
        vec = None
        if r["embedding"]:
            arr = np.frombuffer(r["embedding"], dtype=np.float32)
            if arr.size > 0:
                norm = float(np.linalg.norm(arr))
                if norm > 1e-8:
                    vec = arr / norm

        if is_book and (r["venue"] or ""):
            venue = r["venue"]
            b_id = f"book:{re.sub(r'[^a-z0-9]+', '-', venue.lower()).strip('-')}"
            paper_to_node[pid] = b_id
            bucket = book_buckets.get(b_id)
            if bucket is None:
                bucket = {
                    "id": b_id,
                    "title": venue,
                    "year": (r["published"] or "")[:4],
                    "venue": venue,
                    "tags": {},
                    "tokens": 0,
                    "chapters": 0,
                    "vecs": [],
                    "first_pid": pid,
                    "book_slug": bs_by_venue.get(venue, ""),
                }
                book_buckets[b_id] = bucket
            bucket["chapters"] += 1
            bucket["tokens"] += int(r["est_tokens"] or 0)
            yr = (r["published"] or "")[:4]
            if yr and yr > bucket["year"]:
                bucket["year"] = yr
            for t in tags:
                bucket["tags"][t] = bucket["tags"].get(t, 0) + 1
            if vec is not None:
                bucket["vecs"].append(vec)
            continue

        paper_to_node[pid] = pid
        paper_count += 1
        primary_tag = max(tags, key=lambda t: (tag_global.get(t, 0), t)) if tags else (r["source_type"] or "other")
        nodes.append(
            {
                "id": pid,
                "kind": "paper",
                "title": r["title"] or pid,
                "year": (r["published"] or "")[:4],
                "published": (r["published"] or "")[:10],
                "venue": r["venue"] or "",
                "source_type": r["source_type"] or "",
                "tags": tags[:6],
                "primary_tag": primary_tag,
                "tokens": int(r["est_tokens"] or 0),
                "chapters": 0,
                "href": f"#paper/{quote(pid, safe='')}",
            }
        )
        node_vecs.append(vec)

    for b_id, b in sorted(book_buckets.items(), key=lambda kv: kv[1]["title"].lower()):
        book_count += 1
        tags_sorted = [t for t, _ in sorted(b["tags"].items(), key=lambda kv: (-kv[1], kv[0]))]
        primary_tag = tags_sorted[0] if tags_sorted else "book"
        b_vec = None
        if b["vecs"]:
            mean_v = np.mean(np.stack(b["vecs"], axis=0), axis=0)
            norm = float(np.linalg.norm(mean_v))
            if norm > 1e-8:
                b_vec = (mean_v / norm).astype(np.float32)
        href = f"#bookshelf/{quote(b['book_slug'], safe='')}" if b["book_slug"] else f"#paper/{quote(b['first_pid'], safe='')}"
        nodes.append(
            {
                "id": b_id,
                "kind": "book",
                "title": b["title"],
                "year": b["year"],
                "published": b["year"],
                "venue": b["venue"],
                "source_type": "book",
                "tags": tags_sorted[:6],
                "primary_tag": primary_tag,
                "tokens": b["tokens"],
                "chapters": b["chapters"],
                "href": href,
            }
        )
        node_vecs.append(b_vec)

    # Top tag clusters computed over collapsed graph nodes
    node_tag_counts: dict[str, int] = {}
    for n in nodes:
        t = n["primary_tag"]
        node_tag_counts[t] = node_tag_counts.get(t, 0) + 1
    top_tags = [
        {"tag": t, "count": cnt}
        for t, cnt in sorted(node_tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    ]

    edges: list[dict] = []
    # 1. Directed internal citation edges
    seen_cite: set[tuple[str, str]] = set()
    for cr in cite_rows:
        src = paper_to_node.get(cr["citing_paper_id"])
        dst = paper_to_node.get(cr["cited_paper_id"])
        if not src or not dst or src == dst:
            continue
        k = (src, dst)
        if k in seen_cite:
            continue
        seen_cite.add(k)
        edges.append({"source": src, "target": dst, "kind": "cite", "weight": 1.0})

    # 2. Semantic cosine k-NN edges (top-2 neighbors with sim >= 0.62)
    valid_idxs = [i for i, v in enumerate(node_vecs) if v is not None]
    sim_mat = None
    idx_pos = {ni: pos for pos, ni in enumerate(valid_idxs)}
    if len(valid_idxs) >= 2:
        mat = np.stack([node_vecs[i] for i in valid_idxs], axis=0).astype(np.float32)
        sim_mat = mat @ mat.T
        np.fill_diagonal(sim_mat, -1.0)
        seen_sem: set[tuple[str, str]] = set()
        for pos, ni in enumerate(valid_idxs):
            row = sim_mat[pos]
            k_n = min(2, len(valid_idxs) - 1)
            top_pos = np.argpartition(row, -k_n)[-k_n:]
            top_pos = top_pos[np.argsort(-row[top_pos])]
            for p2 in top_pos:
                w = float(row[p2])
                if w < 0.62:
                    continue
                nj = valid_idxs[int(p2)]
                a, b = nodes[ni]["id"], nodes[nj]["id"]
                key = (a, b) if a < b else (b, a)
                if key in seen_sem:
                    continue
                seen_sem.add(key)
                edges.append({"source": key[0], "target": key[1], "kind": "semantic", "weight": round(w, 3)})

    # 3. Lightweight shared primary-tag edges (up to 2 closest same-tag peers per node)
    by_tag: dict[str, list[int]] = {}
    for i, n in enumerate(nodes):
        by_tag.setdefault(n["primary_tag"], []).append(i)
    seen_tag: set[tuple[str, str]] = set()
    for _t, idxs in by_tag.items():
        if len(idxs) < 2:
            continue
        for ni in idxs:
            peers = [nj for nj in idxs if nj != ni]
            if sim_mat is not None and ni in idx_pos:
                pi = idx_pos[ni]
                peers.sort(key=lambda nj: float(sim_mat[pi, idx_pos[nj]]) if nj in idx_pos else -1.0, reverse=True)
            for nj in peers[:2]:
                a, b = nodes[ni]["id"], nodes[nj]["id"]
                key = (a, b) if a < b else (b, a)
                if key in seen_tag:
                    continue
                seen_tag.add(key)
                edges.append({"source": key[0], "target": key[1], "kind": "tag", "weight": 0.5})

    payload = {
        "nodes": nodes,
        "edges": edges,
        "top_tags": top_tags,
        "stats": {
            "papers": paper_count,
            "books": book_count,
            "cite_edges": sum(1 for e in edges if e["kind"] == "cite"),
            "semantic_edges": sum(1 for e in edges if e["kind"] == "semantic"),
            "tag_edges": sum(1 for e in edges if e["kind"] == "tag"),
        },
    }
    with _graph_lock:
        _graph_cache = (sig, payload)
    return payload


def cross_tier_report() -> list[dict]:
    """Read logs/cross_tier_report.json (strictly read-only)."""
    path = ROOT / "logs" / "cross_tier_report.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _parse_byte_range(header: str, total: int) -> tuple[int, int] | None:
    """Parse a single HTTP Range header (e.g. 'bytes=0-1023', 'bytes=500-', 'bytes=-500')."""
    if not header or total <= 0:
        return None
    m = re.match(r"^\s*bytes=(\d*)-(\d*)\s*$", header)
    if not m:
        return None
    s_raw, e_raw = m.group(1), m.group(2)
    if not s_raw and not e_raw:
        return None
    if not s_raw:
        suffix = int(e_raw)
        if suffix <= 0:
            raise ValueError("Invalid range")
        start = max(0, total - suffix)
        end = total - 1
    else:
        start = int(s_raw)
        end = int(e_raw) if e_raw else total - 1
        if start >= total or end < start:
            raise ValueError("Range not satisfiable")
        end = min(end, total - 1)
    return start, end


class Handler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        url = urlparse(self.path)
        try:
            if url.path.startswith("/bookshelf/"):
                rel = unquote(url.path[len("/bookshelf/") :]).lstrip("/")
                f = _safe_child(BOOKSHELF_DIR, rel)
                if f.suffix.lower() == ".pdf" and f.is_file():
                    return self.send_pdf(f, head_only=True)
                return self.send(b"", "text/plain", 404)
            return self.send(b"", "text/plain", 404)
        except ValueError:
            return self.send(b"", "text/plain", 400)

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path in _STATIC_FILES:
                fname, ctype, cache = _STATIC_FILES[url.path]
                fpath = HERE / fname
                if not fpath.is_file():
                    return self.send(b"not found", "text/plain", 404)
                return self.send(fpath.read_bytes(), ctype, 200, cache)

            if url.path == "/api/docs" or url.path.startswith("/api/docs/"):
                import docs_api

                return docs_api.handle(self, url.path, q, search)

            if url.path.startswith("/fonts/"):
                rel = unquote(url.path[len("/fonts/") :]).lstrip("/")
                f = _safe_child(HERE / "fonts", rel)
                if f.suffix == ".woff2" and f.is_file():
                    return self.send(f.read_bytes(), "font/woff2", 200, "public, max-age=31536000, immutable")
                return self.send(b"not found", "text/plain", 404)

            if url.path.startswith("/vendor/katex/"):
                rel = unquote(url.path[len("/vendor/katex/") :]).lstrip("/")
                f = _safe_child(HERE / "vendor" / "katex", rel)
                mime_map = {
                    ".js": "text/javascript; charset=utf-8",
                    ".css": "text/css; charset=utf-8",
                    ".woff2": "font/woff2",
                }
                ctype = mime_map.get(f.suffix.lower())
                if ctype and f.is_file():
                    return self.send(f.read_bytes(), ctype, 200, "public, max-age=31536000, immutable")
                return self.send(b"not found", "text/plain", 404)

            if url.path.startswith("/figures/"):
                rel = unquote(url.path[len("/figures/") :]).lstrip("/")
                f = _safe_child(ROOT / "figures", rel)
                if f.suffix == ".png" and f.is_file():
                    return self.send(f.read_bytes(), "image/png", 200, "public, max-age=3600")
                return self.send(b"not found", "text/plain", 404)

            if url.path.startswith("/bookshelf-cover/"):
                rel = unquote(url.path[len("/bookshelf-cover/") :]).lstrip("/")
                f = _safe_child(BOOKSHELF_DIR, rel)
                if f.suffix.lower() != ".pdf" or not f.is_file():
                    return self.send(b"not found", "text/plain", 404)
                data, etag = _render_pdf_cover(f)
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "public, max-age=3600")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(data)
                return

            if url.path.startswith("/bookshelf/"):
                rel = unquote(url.path[len("/bookshelf/") :]).lstrip("/")
                f = _safe_child(BOOKSHELF_DIR, rel)
                if f.suffix.lower() == ".pdf" and f.is_file():
                    return self.send_pdf(f, head_only=False)
                return self.send(b"not found", "text/plain", 404)

            routes = {
                "/api/papers": lambda: papers(),
                "/api/paper": lambda: paper(q["id"]),
                "/api/section": lambda: section(q["id"], int(q["order"])),
                "/api/search": lambda: search(
                    q.get("q", ""),
                    q.get("mode", "hybrid"),
                    q.get("scope", "all"),
                    int(q.get("k", 10)),
                ),
                "/api/calls": lambda: calls(),
                "/api/eval": lambda: retrieval_eval(q.get("set", "retrieval_queries.yaml")),
                "/api/related": lambda: related(q["id"], int(q.get("k", 8))),
                "/api/citation": lambda: citation(q["id"], q.get("style", "bibtex")),
                "/api/citations": lambda: citations_batch(q.get("ids", ""), q.get("style", "bibtex")),
                "/api/citations-graph": lambda: citations_graph(),
                "/api/library-graph": lambda: library_graph(),
                "/api/cross-tier": lambda: cross_tier_report(),
                "/api/bookshelf": lambda: bookshelf(),
                "/api/bookshelf/item": lambda: bookshelf_item(q["slug"]),
            }
            if url.path not in routes:
                return self.send(b"not found", "text/plain", 404)
            payload = json.dumps(routes[url.path](), ensure_ascii=False).encode("utf-8")
            self.send(payload, "application/json; charset=utf-8")
        except (KeyError, ValueError) as exc:
            self.send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", 400)
        except FileNotFoundError as exc:
            self.send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", 404)
        except Exception as exc:  # show the error in the page instead of a dead request
            self.send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", 500)

    def do_POST(self):
        global _restarting
        url = urlparse(self.path)
        if url.path.startswith("/api/docs/"):
            import docs_api

            return docs_api.handle(self, url.path, {k: v[0] for k, v in parse_qs(url.query).items()}, search)
        if url.path != "/api/restart":
            return self.send(b"not found", "text/plain", 404)
        with _restart_lock:
            if _restarting:
                return self.send(json.dumps({"ok": True}).encode("utf-8"), "application/json; charset=utf-8")
            _restarting = True
        self.send(json.dumps({"ok": True}).encode("utf-8"), "application/json; charset=utf-8")
        srv = self.server

        def _trigger_shutdown():
            time.sleep(0.15)
            srv.shutdown()

        threading.Thread(target=_trigger_shutdown, daemon=True).start()

    def send_pdf(self, path: Path, head_only: bool = False):
        total = path.stat().st_size
        range_hdr = self.headers.get("Range", "")
        start, end = 0, max(0, total - 1)
        code = 200
        if range_hdr:
            try:
                parsed = _parse_byte_range(range_hdr, total)
                if parsed is not None:
                    start, end = parsed
                    code = 206
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

        length = (end - start + 1) if total > 0 else 0
        ascii_name = re.sub(r'["\\]', "_", path.name).encode("ascii", "replace").decode("ascii")
        utf8_name = quote(path.name)
        sig = _file_sig(path)
        etag = f'"{sig[0]:x}-{sig[1]:x}"'
        self.send_response(code)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Disposition", f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}')
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()
        if head_only or length == 0:
            return
        try:
            with path.open("rb") as fp:
                fp.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fp.read(min(PDF_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def send(self, body: bytes, ctype: str, code: int = 200, cache: str = "no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _bind_server(port: int, wait_port: bool) -> ThreadingHTTPServer:
    # On Windows SO_REUSEADDR lets a second copy bind the same port and silently shadow this one; fail instead
    ThreadingHTTPServer.allow_reuse_address = sys.platform != "win32"
    deadline = time.monotonic() + (3.0 if wait_port else 0.0)
    while True:
        try:
            return ThreadingHTTPServer(("127.0.0.1", port), Handler)
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.15)


def _preferred_python() -> str:
    """Return the project .venv Python executable if available, else sys.executable."""
    for rel in ((".venv", "Scripts", "python.exe"), (".venv", "bin", "python")):
        cand = ROOT.joinpath(*rel)
        if cand.is_file():
            return str(cand)
    return sys.executable


def _run_supervisor(port: int, open_browser: bool) -> None:
    base_cmd = [_preferred_python(), str(Path(__file__).resolve()), "--serve", "--port", str(port)]
    first = True
    while True:
        cmd = list(base_cmd) + [a for a in ("--documents", "--idle-exit") if a in sys.argv]
        if not first or not open_browser:
            cmd.append("--no-browser")
        if not first:
            cmd.append("--wait-port")
        try:
            proc = subprocess.run(cmd, cwd=str(ROOT))
        except KeyboardInterrupt:
            sys.exit(0)
        first = False
        if proc.returncode != RESTART_EXIT_CODE:
            sys.exit(proc.returncode)


if __name__ == "__main__":
    venv_dir = ROOT / ".venv"
    preferred = _preferred_python()
    if (
        "--no-reexec" not in sys.argv
        and venv_dir.is_dir()
        and Path(sys.prefix).resolve() != venv_dir.resolve()
        and Path(preferred).is_file()
    ):
        proc = subprocess.run(
            [preferred, str(Path(__file__).resolve()), *sys.argv[1:], "--no-reexec"],
            cwd=str(ROOT),
        )
        sys.exit(proc.returncode)
    port = PORT
    if "--port" in sys.argv:
        idx = sys.argv.index("--port")
        if idx + 1 < len(sys.argv):
            port = int(sys.argv[idx + 1])
    if "--serve" not in sys.argv:
        _run_supervisor(port, open_browser="--no-browser" not in sys.argv)
    wait_port = "--wait-port" in sys.argv
    srv = _bind_server(port, wait_port=wait_port)
    print(f"http://127.0.0.1:{port}  (Ctrl+C to stop)", flush=True)
    if "--no-browser" not in sys.argv:
        webbrowser.open(f"http://127.0.0.1:{port}/{'documents' if '--documents' in sys.argv else ''}")
    import docs_api

    docs_api.start_worker()
    if "--idle-exit" in sys.argv:
        docs_api.stop_when_unused(srv, float(os.environ.get("LIBRARY_IDLE_SECONDS", 3600)))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    if _restarting:
        if "--serve" in sys.argv:
            sys.exit(RESTART_EXIT_CODE)
        cmd = [_preferred_python(), str(Path(__file__).resolve()), "--serve", "--no-browser", "--port", str(port), "--wait-port"]
        kwargs: dict = {
            "cwd": str(ROOT),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        subprocess.Popen(cmd, **kwargs)
