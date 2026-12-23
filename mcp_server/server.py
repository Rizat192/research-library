"""Local Research Knowledge Base MCP Server (stdio) for Claude Code.

Designed for strict progressive disclosure & 10,000-paper scalability:
  1. library_overview / list_papers (paginated) / search_papers (cached 2-stage hybrid BM25 + ONNX)
  2. get_paper_card (~1000 tokens) / get_paper_outline (~300 tokens) / compare_papers
  3. get_paper_section (exact parent section with intact LaTeX math & Markdown tables)
  4. save_paper_note / update_paper_card / ingest_paper (living research graph)
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver import Image

from research_kb.config import TOPICS_DIR, load_topic_definitions
from research_kb.models import estimate_tokens
from research_kb.figures import figure_path, load_figure_index
from research_kb.pipeline import ingest_single, save_note_or_tags, update_enriched_card
from research_kb.store import ResearchStore

SERVER_INSTRUCTIONS = """
You are connected to the user's local Research Knowledge Base (scalable SQLite FTS5 + cached 2-stage ONNX semantic search).
Follow strict progressive disclosure to prevent context bloat:
1. Start with `library_overview()`, `list_papers(tag=..., limit=25, offset=0)`, or `search_papers(query)`.
2. Read `get_paper_card(paper_id)` (~1000 tokens) for shortlisted papers (or `compare_papers([id1, id2, ...])`).
3. For long papers or textbook chapters, call `search_within_paper(paper_id, query)` or `get_paper_outline(paper_id)`, then `get_paper_section(paper_id, section_query, find="phrase; phrase")` for ONLY the passages needed. Everything you read stays in the context and is paid for again on every later step, so use `find` for any section above ~1500 tokens and read a long section in full only when you need all of it.
4. Use `citation_graph(...)` for internal citation links/clusters and `export_citations([id1, ...], style='bibtex')` for verified bibliographies.
5. For deep multi-paper synthesis, whole-library audits, or card enrichment, delegate to the `paper-analyst` subagent (`haiku`) so the main session context stays clean.
6. Never read raw `papers/*.md` directly via file tools—always go through `get_paper_card` and `get_paper_section`.
7. A method from a paper is a candidate, not the answer: its result holds for the paper's data. Study your own data first (bad, duplicated or odd inputs) and fix what you see there; then compare the method with a simple alternative on your data. If it cannot be tested, say so and prefer what your data supports.
""".strip()

mcp = MCPServer(
    name="research-kb",
    instructions=SERVER_INSTRUCTIONS,
    version="2.0.0",
)

_STORE: ResearchStore | None = None

# Call log: one JSON line per tool call (what was asked, what came back, its size), read by the dashboard
CALL_LOG = ROOT / "logs" / "mcp_calls.jsonl"
_LOG_LOCK = threading.Lock()


def _result_tokens(result: Any) -> int:
    images = [r for r in result if isinstance(r, Image)] if isinstance(result, list) else []
    text = json.dumps([r for r in result if not isinstance(r, Image)] if images else result, ensure_ascii=False, default=str)
    # Claude bills an image at about width*height/750 tokens; PNG stores both in its header
    img = sum(int.from_bytes(h[16:20], "big") * int.from_bytes(h[20:24], "big") // 750 for h in (Path(i.path).read_bytes()[:24] for i in images))
    return estimate_tokens(text) + img


def _log_calls(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        start, error, result = time.time(), None, None
        try:
            result = fn(*args, **kwargs)
            return result
        except Exception as e:
            error = repr(e)
            raise
        finally:
            entry = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start)),
                "pid": os.getpid(),  # one server process per Claude Code session
                "cwd": os.getcwd(),
                "tool": fn.__name__,
                "args": {k: v[:200] if isinstance(v, str) else v for k, v in kwargs.items()},
                "tokens": 0 if result is None else _result_tokens(result),
                "ms": round((time.time() - start) * 1000),
            }
            if isinstance(result, dict) and "results" in result:
                entry["found"] = [f"{r['paper_id']} | {r['matched_section']}" for r in result["results"]]
            if isinstance(result, dict) and "verified" in result:
                entry["found"] = [f"verified {result['verified']}/{result['total']}"] + [f"NOT FOUND: {q['quote']}" for q in result["quotes"] if not q["found"]]
            if isinstance(result, dict) and "error" in result:
                error = result["error"]
            if error:
                entry["error"] = error
            with _LOG_LOCK:
                CALL_LOG.parent.mkdir(exist_ok=True)
                with CALL_LOG.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    return wrapper


_register_tool = mcp.tool
mcp.tool = lambda *a, **k: (lambda fn: _register_tool(*a, **k)(_log_calls(fn)))  # every tool below is logged


def _get_store() -> ResearchStore:
    global _STORE
    if _STORE is None:
        _STORE = ResearchStore()
    return _STORE


@mcp.tool()
def library_overview() -> dict[str, Any]:
    """Return compact library stats, curated topic hubs, top tag counts, and extraction summary."""
    store = _get_store()
    stats = store.get_stats()
    topic_defs = load_topic_definitions()
    hubs = []
    for slug, tdef in topic_defs.items():
        hub_file = TOPICS_DIR / f"{slug}.md"
        hubs.append(
            {
                "slug": slug,
                "name": tdef.name,
                "paper_count": stats["tags"].get(slug, 0),
                "hub_file": f"topics/{slug}.md" if hub_file.exists() else None,
            }
        )
    # Cap tag dictionary in overview to top 40 tags so overview stays compact at 5,000+ papers
    top_tags = dict(list(stats["tags"].items())[:40])
    stats_compact = {**stats, "tags": top_tags, "total_unique_tags": len(stats["tags"])}
    return {
        "stats": stats_compact,
        "topic_hubs": hubs,
        "tip": "Use search_papers(query) or list_papers(tag=..., limit=25, offset=0) -> get_paper_card(paper_id) -> get_paper_outline/get_paper_section.",
    }


@mcp.tool()
def list_papers(
    tag: str | None = None,
    venue: str | None = None,
    since: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    """List papers with compact metadata and one-line thesis (paginated via limit/offset).

    A book counts as one entry: its chapters are listed as `paper_id | Ch. N: title`, each readable like a paper."""
    store = _get_store()
    safe_limit = min(max(limit, 1), 100)
    safe_offset = max(offset, 0)
    items: list[dict[str, Any]] = []
    books: dict[str, dict[str, Any]] = {}
    for r in store.list_papers(tag=tag, venue=venue, since=since, limit=1_000_000):
        if r["extraction_method"] == "book_markdown":
            book = books.get(r["venue"])
            if book is None:
                book = books[r["venue"]] = {"book": r["venue"], "published": r["published"], "est_tokens": 0, "chapters": []}
                items.append(book)
            book["est_tokens"] += r["est_tokens"]
            book["chapters"].append(f"{r['paper_id']} | {r['title'].removeprefix(r['venue']).lstrip(':, ')}")
            continue
        items.append(
            {
                "paper_id": r["paper_id"],
                "title": r["title"],
                "published": r["published"],
                "venue": r["venue"],
                "tags": r["tags"],
                "est_tokens": r["est_tokens"],
                "card_quality": r["card_quality"],
                "code_urls": r["code_urls"],
                "thesis": r["thesis"],
            }
        )
    for book in books.values():
        book["chapters"].sort(key=lambda c: int(m.group(1)) if (m := re.search(r"\| Ch\. (\d+):", c)) else 0)
    page = items[safe_offset : safe_offset + safe_limit]
    return {
        "count": len(page),
        "offset": safe_offset,
        "limit": safe_limit,
        "filters": {"tag": tag, "venue": venue, "since": since},
        "papers": page,
    }


@mcp.tool()
def search_papers(
    query: str,
    mode: str = "hybrid",
    tag: str | None = None,
    since: str | None = None,
    scope: str = "all",
    top_k: int = 8,
    rerank: bool = False,
) -> dict[str, Any]:
    """Search the research library using hybrid BM25 + cached 2-stage local semantic embeddings (RRF).

    Args:
        query: Natural language concept, method name, acronym, author, or benchmark.
        mode: 'hybrid' (default, best), 'bm25' (exact keyword/acronym), or 'semantic' (conceptual).
        tag: Optional tag/topic filter (e.g., 'time-series', 'world-models', 'vector-search').
        since: Optional minimum date 'YYYY-MM-DD'.
        scope: 'all' (cards + sections), 'cards' (fast high-level), or 'sections' (deep body matches).
        top_k: Max papers to return (1-25).
        rerank: Optional local ONNX cross-encoder reranking over top-20 candidates.
    """
    store = _get_store()
    hits = store.search(
        query=query,
        mode=mode,
        tag=tag,
        since=since,
        scope=scope,
        top_k=min(max(top_k, 1), 25),
        rerank=rerank,
    )
    results = [
        {
            "paper_id": h.paper_id,
            "title": h.title,
            "score": h.score,
            "match_type": h.match_type,
            "matched_section": h.section_heading,
            "tags": h.tags,
            "published": h.published,
            "venue": h.venue,
            "est_tokens": h.est_tokens,
            "snippet": h.snippet,
        }
        for h in hits
    ]
    return {"query": query, "mode": mode, "rerank": rerank, "count": len(results), "results": results}


@mcp.tool()
def search_within_paper(
    paper_id: str,
    query: str,
    top_k: int = 3,
) -> dict[str, Any]:
    """Find the most relevant section(s) inside ONE paper or book chapter before calling get_paper_section.

    Saves tokens on long papers (30+ sections) by returning only top-k matching section orders, headings, and snippets.
    """
    store = _get_store()
    pid = paper_id.strip()
    matches = store.search_within_paper(pid, query=query, top_k=min(max(top_k, 1), 10))
    if not matches:
        return {"paper_id": pid, "query": query, "count": 0, "matches": []}
    return {"paper_id": pid, "query": query, "count": len(matches), "matches": matches}


@mcp.tool()
def get_paper_card(paper_id: str) -> dict[str, Any]:
    """Fetch the compact uniform Paper Card (~1000 tokens; metadata in its frontmatter) + top-level Section Map + Personal Notes."""
    store = _get_store()
    card = store.get_paper_card(paper_id.strip())
    if not card:
        return {"error": f"Paper '{paper_id}' not found. Call list_papers() or search_papers() to find valid IDs."}
    out = {"paper_id": card["paper_id"], "card_text": card["card_text"]}
    if card["notes"]:
        out["notes"] = card["notes"]
    return out


def _outline_text(outline: list[dict[str, Any]]) -> str:
    """One line per section: `order | heading | ~tokens`, subsections indented, appendix marked."""
    return "\n".join(
        f"{s['order']} | {'  ' * max(s['level'] - 2, 0)}{s['heading']} | {s['est_tokens']}{' | appendix' if s['is_appendix'] else ''}"
        for s in outline
    )


@mcp.tool()
def get_paper_outline(paper_id: str) -> dict[str, Any]:
    """Return all section headings as lines `order | heading | ~tokens` (subsections indented, appendix marked).

    Pass the order number to get_paper_section."""
    store = _get_store()
    outline = store.get_paper_outline(paper_id.strip())
    if not outline:
        return {"error": f"No outline found for paper '{paper_id}'."}
    return {"paper_id": paper_id.strip(), "sections": _outline_text(outline)}


@mcp.tool()
def get_paper_section(
    paper_id: str,
    section_query: str,
    find: str = "",
    max_tokens: int = 4500,
    offset: int = 0,
) -> dict[str, Any]:
    """Fetch ONE exact parent section from a cleaned paper (intact LaTeX equations & Markdown tables).

    Args:
        paper_id: Canonical paper ID (e.g., '2612.07395').
        section_query: Section order number from outline/card (e.g., '3'), exact heading, or partial heading (e.g., 'Method', 'Appendix B').
        find: What you need from the section, several things separated by ';' (e.g., 'learning rate; batch size'). Returns only the matching
            passages, table rows, code and formulas. Use it for any section above ~1500 tokens; exact names work best.
        max_tokens: Cap on returned tokens (default 4500, at most 6000).
        offset: Continue a long section from the `next_offset` of the previous call.
    """
    store = _get_store()
    sec = store.get_paper_section(
        paper_id=paper_id.strip(),
        section_query=section_query,
        max_tokens=min(max(max_tokens, 500), 6000),
        find=find,
        offset=offset,
    )
    if not sec:
        outline = store.get_paper_outline(paper_id.strip())
        return {
            "error": f"Section '{section_query}' not matched for paper '{paper_id}'.",
            "available_sections": _outline_text(outline),
        }
    return sec


@mcp.tool(structured_output=False)  # image content cannot go through the JSON structured-output path
def get_paper_figure(paper_id: str, figure: int) -> list[Any]:
    """Return a PNG snapshot of "Figure N" (architecture diagram, plot, pipeline) cropped from the paper PDF.

    Captions are already in the section text; call this only when the visual itself matters (~1-2k tokens).

    Args:
        paper_id: Canonical paper ID (e.g., '2610.11287').
        figure: Figure number as cited in the text (e.g., 3 for "Figure 3").
    """
    path = figure_path(paper_id.strip(), figure)
    if path is None or not path.exists():
        available = [{"figure": f["figure"], "caption": f["caption"][:120]} for f in load_figure_index(paper_id.strip())]
        return [{"error": f"Figure {figure} not available for paper '{paper_id}'.", "available_figures": available}]
    caption = next(f["caption"] for f in load_figure_index(paper_id.strip()) if f["figure"] == figure)
    return [caption, Image(path=path)]


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[*`]", "", text).split()).lower()


@mcp.tool()
def verify_quotes(paper_id: str, quotes: list[str]) -> dict[str, Any]:
    """Check that each quote appears word for word in the paper (case, spacing, * and ` ignored).

    Use before reporting claims: a quote that is not found was misremembered or paraphrased."""
    path = ROOT / "papers" / f"{paper_id.strip()}.md"
    if not path.exists():
        return {"error": f"Paper '{paper_id}' not found."}
    sections, heading = [], "Abstract"
    for block in re.split(r"(?m)^(?=#{2,4} )", path.read_text(encoding="utf-8")):
        if block.startswith("#"):
            heading = block.split("\n", 1)[0].lstrip("# ").strip()
        sections.append((heading, _norm(block)))
    out = []
    for q in quotes:
        where = next((h for h, text in sections if _norm(q) in text), None)
        out.append({"quote": q[:80], "found": where is not None, "section": where})
    return {"paper_id": paper_id.strip(), "verified": sum(o["found"] for o in out), "total": len(out), "quotes": out}


@mcp.tool()
def discover_papers(
    query: str,
    since: str = "",
    until: str = "",
    sort: str = "relevance",
    min_citations: int = 0,
    limit: int = 15,
) -> dict[str, Any]:
    """Find papers NOT yet in the library via OpenAlex (journals, conferences, arXiv; ~250M works).

    Use to discover new papers to ingest, not to read them. Each line:
    `arxiv id or DOI | title | date | venue | citations | open PDF | in library`.
    Judge quality by venue and citations: OpenAlex also lists weak journals.

    Args:
        query: Words matched in title and abstract, e.g. 'gradient boosting lag features forecasting'.
        since / until: Publication date bounds 'YYYY-MM-DD'.
        sort: 'relevance' or 'citations'.
        min_citations: Drop works cited fewer times.
        limit: 1-50.
    """
    filters = [f"title_and_abstract.search:{query.replace(',', ' ')}"]
    filters += [f"from_publication_date:{since}"] if since else []
    filters += [f"to_publication_date:{until}"] if until else []
    filters += [f"cited_by_count:>{min_citations - 1}"] if min_citations > 0 else []
    params = {
        "filter": ",".join(filters),
        "per-page": min(max(limit, 1), 50),
        "select": "doi,title,publication_date,cited_by_count,primary_location,best_oa_location,locations",
    }
    if sort == "citations":
        params["sort"] = "cited_by_count:desc"
    if key := os.environ.get("OPENALEX_API_KEY"):
        params["api_key"] = key
    resp = httpx.get("https://api.openalex.org/works", params=params, timeout=30)
    if resp.status_code != 200:
        return {"error": f"OpenAlex returned {resp.status_code}: {resp.text[:200]}"}
    data = resp.json()
    have = {p["paper_id"] for p in _get_store().list_papers(limit=1_000_000)}
    lines = []
    for w in data["results"]:
        urls = [loc.get("landing_page_url") or "" for loc in w.get("locations") or []]
        arxiv = next((m.group(1) for u in urls if (m := re.search(r"arxiv\.org/abs/(\d{4}\.\d{4,5})", u))), None)
        ident = arxiv or (w.get("doi") or "").removeprefix("https://doi.org/") or "-"
        venue = ((w.get("primary_location") or {}).get("source") or {}).get("display_name") or "-"
        pdf = (w.get("best_oa_location") or {}).get("pdf_url") or "-"
        lines.append(f"{ident} | {w['title']} | {w['publication_date']} | {venue} | {w['cited_by_count']} | {pdf} | {'yes' if ident in have else 'no'}")
    return {"query": query, "total_matches": data["meta"]["count"], "papers": "\n".join(lines)}


@mcp.tool()
def find_related_papers(paper_id: str, top_k: int = 5) -> dict[str, Any]:
    """Find semantically and topically related papers in the library for method comparison and ideation."""
    store = _get_store()
    rel = store.find_related_papers(paper_id.strip(), top_k=min(max(top_k, 1), 15))
    return {"paper_id": paper_id.strip(), "count": len(rel), "related": rel}


@mcp.tool()
def export_citations(
    paper_ids: list[str],
    style: str = "bibtex",
) -> dict[str, Any]:
    """Export verified BibTeX (default), IEEE, or GOST citations directly from stored library metadata.

    Args:
        paper_ids: List of canonical paper IDs (e.g., ['2612.07395', '2605.13684']).
        style: 'bibtex' (default), 'ieee', or 'gost'.
    """
    from research_kb.citations import format_citations

    store = _get_store()
    rows = store.get_papers_metadata(paper_ids=paper_ids[:50])
    found_ids = {r["paper_id"] for r in rows}
    missing = [pid.strip() for pid in paper_ids[:50] if pid.strip() and pid.strip() not in found_ids]
    try:
        rendered = format_citations(rows, style=style)
    except ValueError as exc:
        return {"error": str(exc)}
    out: dict[str, Any] = {"style": style, "count": len(rows), "citations": rendered}
    if missing:
        out["missing"] = missing
    return out


@mcp.tool()
def citation_graph(
    paper_id: str = "",
    tag: str = "",
    top_k: int = 15,
) -> dict[str, Any]:
    """Query internal citation links built from refs/*.json across the local library.

    - Pass `paper_id` to see which library papers it cites and which library papers cite it.
    - Omit `paper_id` (optionally pass `tag`, e.g. 'time-series') to list the most-cited foundational papers in the library.
    """
    store = _get_store()
    if paper_id and paper_id.strip():
        return store.get_citation_links(paper_id.strip())
    top = store.top_cited_in_library(tag=tag.strip() or None, limit=min(max(top_k, 1), 50))
    return {"tag": tag.strip() or None, "count": len(top), "top_cited": top}


@mcp.tool()
def compare_papers(paper_ids: list[str]) -> dict[str, Any]:
    """Return thesis, method and key results of 2-6 papers side by side; get_paper_card has the rest."""
    store = _get_store()
    items = []
    missing = []
    for pid in paper_ids[:6]:
        card = store.get_paper_card(pid.strip())
        if not card:
            missing.append(pid)
            continue
        parts = re.split(r"\n(?=## )", card["card_text"])
        keep = [p.strip() for p in parts if p.startswith(("## One-Line Thesis", "## Method", "## Key Results"))]
        items.append({"paper_id": card["paper_id"], "title": card["title"], "card": "\n\n".join(keep)})
    out: dict[str, Any] = {"papers": items}
    if missing:
        out["missing"] = missing
    return out


@mcp.tool()
def save_paper_note(
    paper_id: str,
    note: str = "",
    add_tags: list[str] | None = None,
) -> dict[str, Any]:
    """Attach a persistent personal/project note and/or new free-form tags to a paper and update the index."""
    store = _get_store()
    try:
        return save_note_or_tags(
            paper_id=paper_id.strip(),
            store=store,
            note=note or None,
            add_tags=add_tags,
        )
    except Exception as exc:
        return {"error": str(exc)}


@mcp.tool()
def update_paper_card(paper_id: str, card_markdown: str) -> dict[str, Any]:
    """Upgrade a paper's card to a compact `card_quality: enriched` Markdown card (auto-synced Section Map, no authors) and re-index."""
    store = _get_store()
    try:
        return update_enriched_card(paper_id=paper_id.strip(), card_markdown=card_markdown, store=store)
    except Exception as exc:
        return {"error": str(exc)}


@mcp.tool()
def ingest_paper(
    url_or_id: str,
    tags: list[str] | None = None,
    venue: str = "",
    kind: str = "auto",
) -> dict[str, Any]:
    """Download, quality-clean to Markdown, generate a compact Paper Card, and index a new paper.

    Also takes a local PDF, scan or page picture. kind: "paper", "document" (contract, manual: every line kept) or
    "auto". extraction_method "ocr" means the text was read from a scan: check numbers against the original.
    """
    store = _get_store()
    res = ingest_single(
        source=url_or_id,
        store=store,
        tags=tags,
        venue=venue,
        compute_embeddings=True,
        rebuild_views=True,
        kind=kind,
    )
    return {
        "paper_id": res.paper_id,
        "status": res.status,
        "title": res.title,
        "extraction_method": res.extraction_method,
        "quality_score": res.quality_score,
        "est_tokens": res.est_tokens,
        "tags": res.tags,
        "message": res.message,
    }


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
