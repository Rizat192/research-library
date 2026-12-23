#!/usr/bin/env python3
"""Command-line interface for the local Research Knowledge Base."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rich.console import Console
from rich.markdown import Markdown
from rich.table import Table

from research_kb.cleaner import score_cleaned_markdown
from research_kb.config import CARDS_DIR, PAPERS_DIR
from research_kb.models import estimate_tokens
from research_kb.config import EMBEDDING_MODELS
from research_kb.pipeline import (
    IngestResult,
    ingest_batch,
    ingest_directory,
    ingest_single,
    load_cleaned_paper_from_disk,
    rebuild_library,
    save_note_or_tags,
)
from research_kb.store import ResearchStore

console = Console()


def cmd_ingest(args: argparse.Namespace) -> int:
    store = ResearchStore()
    res = ingest_single(
        source=args.source,
        store=store,
        tags=args.tag or None,
        venue=args.venue or "",
        force=args.force,
        compute_embeddings=not args.no_embed,
        rebuild_views=True,
        kind=args.kind,
    )
    if res.status == "error":
        console.print(f"[bold red]ERROR[/] [{res.paper_id}] {res.message}")
        return 1
    style = "yellow" if res.status == "warning_title_mismatch" else "green"
    console.print(
        f"[bold {style}]{res.status.upper()}[/] [{res.paper_id}] {res.title} "
        f"({res.extraction_method}, ~{res.est_tokens:,} tok, tags={res.tags})"
    )
    if res.message:
        console.print(f"  [dim]{res.message}[/]")
    return 0


def cmd_ingest_batch(args: argparse.Namespace) -> int:
    batch_path = Path(args.file)
    if not batch_path.exists():
        console.print(f"[bold red]File not found:[/] {batch_path}")
        return 1

    store = ResearchStore()

    def on_progress(res: IngestResult, done: int, total: int) -> None:
        if res.status == "ok":
            console.print(
                f"[{done:02d}/{total:02d}] [green]OK[/]       {res.paper_id:<22} "
                f"({res.extraction_method:<11} ~{res.est_tokens:>6,} tok) {res.title[:65]}"
            )
        elif res.status == "skipped":
            console.print(f"[{done:02d}/{total:02d}] [cyan]SKIP[/]     {res.paper_id:<22} {res.title[:65]}")
        elif res.status == "warning_title_mismatch":
            console.print(
                f"[{done:02d}/{total:02d}] [yellow]MISMATCH[/] {res.paper_id:<22} {res.message}"
            )
        else:
            console.print(
                f"[{done:02d}/{total:02d}] [red]ERROR[/]    {res.paper_id:<22} {res.message} "
                f"[dim](expected: {res.expected_title[:50]})[/]"
            )

    results = ingest_batch(
        batch_path=batch_path,
        store=store,
        force=args.force,
        compute_embeddings=not args.no_embed,
        max_workers=args.workers,
        on_progress=on_progress,
    )

    ok = sum(1 for r in results if r.status == "ok")
    skipped = sum(1 for r in results if r.status == "skipped")
    mismatch = [r for r in results if r.status == "warning_title_mismatch"]
    errors = [r for r in results if r.status == "error"]

    console.print("")
    console.rule("[bold]Batch Ingestion Summary[/]")
    console.print(
        f"Total: [bold]{len(results)}[/] | [green]OK: {ok}[/] | [cyan]Skipped: {skipped}[/] | "
        f"[yellow]Title Mismatches: {len(mismatch)}[/] | [red]Errors: {len(errors)}[/]"
    )
    if mismatch:
        console.print("\n[bold yellow]Title Mismatches (check arXiv IDs):[/]")
        for r in mismatch:
            console.print(f"  - {r.paper_id}: {r.message}")
    if errors:
        console.print("\n[bold red]Errors / Unavailable Papers:[/]")
        for r in errors:
            console.print(f"  - {r.source} ({r.expected_title}): {r.message}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    store = ResearchStore()
    hits = store.search(
        query=args.query,
        mode=args.mode,
        tag=args.tag,
        since=args.since,
        scope=args.scope,
        top_k=args.top_k,
        rerank=args.rerank,
    )
    if not hits:
        console.print("[yellow]No matching papers found.[/]")
        return 0

    table = Table(title=f"Search: {args.query} ({args.mode})", show_lines=True)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Score", justify="right", no_wrap=True)
    table.add_column("Title & Matched Section", style="bold")
    table.add_column("Snippet")
    for h in hits:
        table.add_row(
            f"{h.paper_id}\n[dim]{h.match_type}[/]",
            f"{h.score:.4f}",
            f"{h.title}\n[green]§ {h.section_heading}[/]\n[dim]{', '.join(h.tags[:4])}[/]",
            h.snippet,
        )
    console.print(table)
    return 0


def cmd_card(args: argparse.Namespace) -> int:
    store = ResearchStore()
    card = store.get_paper_card(args.paper_id)
    if not card:
        console.print(f"[red]Paper not found:[/] {args.paper_id}")
        return 1
    console.print(Markdown(card["card_text"]))
    return 0


def cmd_section(args: argparse.Namespace) -> int:
    store = ResearchStore()
    sec = store.get_paper_section(args.paper_id, args.section_query, max_tokens=args.max_tokens)
    if not sec:
        console.print(f"[red]Section not matched.[/] Outline for {args.paper_id}:")
        for s in store.get_paper_outline(args.paper_id):
            console.print(f"  [{s['order']}] {s['heading']} (~{s['est_tokens']:,} tok)")
        return 1
    console.print(f"[bold cyan]{sec['paper_id']} — § {sec['heading']}[/] (L{sec['line_start']}-L{sec['line_end']}, ~{sec['est_tokens']:,} tok)\n")
    console.print(sec["content"])
    return 0


def cmd_related(args: argparse.Namespace) -> int:
    store = ResearchStore()
    items = store.find_related_papers(args.paper_id, top_k=args.top_k)
    table = Table(title=f"Papers Related to {args.paper_id}")
    table.add_column("ID", style="cyan")
    table.add_column("Sim", justify="right")
    table.add_column("Title")
    table.add_column("Tags")
    for it in items:
        table.add_row(it["paper_id"], f"{it['similarity']:.3f}", it["title"], ", ".join(it["tags"][:4]))
    console.print(table)
    return 0


def cmd_note(args: argparse.Namespace) -> int:
    store = ResearchStore()
    res = save_note_or_tags(
        paper_id=args.paper_id,
        store=store,
        note=args.note,
        add_tags=args.tag or None,
    )
    console.print(f"[green]Updated {res['paper_id']}[/] | tags={res['tags']} | note_added={res['note_added']}")
    return 0


def cmd_search_model(args: argparse.Namespace) -> int:
    store = ResearchStore()
    name = EMBEDDING_MODELS[args.model]
    if store.embedding_model == name:
        console.print(f"Already in use: {name}")
        return 0
    console.print(f"Recomputing the search index with {name} (first use downloads the model)...")
    n = store.switch_embedding_model(name)
    console.print(f"[green]Done:[/] {n} sections.")
    return 0


def cmd_rebuild(args: argparse.Namespace) -> int:
    store = ResearchStore()
    summary = rebuild_library(
        store=store,
        reembed=args.reembed,
        regenerate_auto_cards=args.regen_cards,
    )
    console.print(f"[green]Rebuilt library:[/] {summary}")
    return 0


def cmd_audit(_args: argparse.Namespace) -> int:
    """Run automated quality gate over every paper and card on disk."""
    papers = sorted(PAPERS_DIR.glob("*.md"))
    bad_papers: list[tuple[str, int, list[str]]] = []
    bloated_cards: list[tuple[str, int]] = []
    card_tokens: list[int] = []
    for pf in papers:
        cp = load_cleaned_paper_from_disk(pf.stem)
        if not cp:
            continue
        sc, issues = score_cleaned_markdown(cp.body_markdown, cp.references, expect_references=False)
        if sc < 95 or issues:
            bad_papers.append((pf.stem, sc, issues))
        cf = CARDS_DIR / f"{pf.stem}.md"
        if cf.exists():
            ctok = estimate_tokens(cf.read_text(encoding="utf-8"))
            card_tokens.append(ctok)
            if ctok > 1400:
                bloated_cards.append((pf.stem, ctok))

    avg_card = int(sum(card_tokens) / max(len(card_tokens), 1))
    max_card = max(card_tokens, default=0)
    console.rule("[bold]Library Quality Audit[/]")
    console.print(
        f"Papers audited: [bold]{len(papers)}[/] | Clean (score>=95): [bold green]{len(papers)-len(bad_papers)}[/] | "
        f"Flagged: [bold {'red' if bad_papers else 'green'}]{len(bad_papers)}[/]"
    )
    console.print(
        f"Card size: avg [bold]~{avg_card:,} tok[/] | max [bold]~{max_card:,} tok[/] | "
        f"Over 1,400 tok: [bold {'yellow' if bloated_cards else 'green'}]{len(bloated_cards)}[/]"
    )
    for pid, sc, issues in bad_papers[:20]:
        console.print(f"  [yellow]PAPER[/] {pid}: score={sc} issues={issues}")
    for pid, ctok in bloated_cards[:20]:
        console.print(f"  [yellow]CARD[/]  {pid}: ~{ctok:,} tok")
    return 0 if not bad_papers else 1


def cmd_ingest_d2l(args: argparse.Namespace) -> int:
    from research_kb.book_d2l import import_book

    ids = import_book(Path(args.repo), args.published)
    print(f"Imported {len(ids)} chapters of Dive into Deep Learning")
    return 0


def cmd_ingest_sklearn(args: argparse.Namespace) -> int:
    from research_kb.book_sklearn import import_sklearn_book

    docs_dir = Path(args.docs_dir) if args.docs_dir else None
    res = import_sklearn_book(
        version=args.version,
        published=args.published,
        docs_dir=docs_dir,
        build_pdf=not args.no_pdf,
        ingest_kb=not args.pdf_only,
    )
    print(
        f"Done: scikit-learn {res['version']} | chapters={res['chapters']} | "
        f"ingested={len(res['ingested_ids'])} | pdf={res['pdf']}"
    )
    return 0


def cmd_ingest_dir(args: argparse.Namespace) -> int:
    folder = Path(args.folder)
    if not folder.is_dir():
        console.print(f"[bold red]Directory not found:[/] {folder}")
        return 1
    meta_path = Path(args.meta) if args.meta else None
    store = ResearchStore()

    def on_progress(res: IngestResult, done: int, total: int) -> None:
        if res.status == "ok":
            console.print(
                f"[{done:02d}/{total:02d}] [green]OK[/]       {res.paper_id:<28} "
                f"({res.extraction_method:<11} ~{res.est_tokens:>6,} tok) {res.title[:60]}"
            )
        elif res.status == "skipped":
            console.print(f"[{done:02d}/{total:02d}] [cyan]SKIP[/]     {res.paper_id:<28} {res.title[:60]}")
        else:
            console.print(f"[{done:02d}/{total:02d}] [red]ERROR[/]    {res.paper_id:<28} {res.message}")

    results = ingest_directory(
        folder=folder,
        meta_path=meta_path,
        tags=args.tag or None,
        venue=args.venue or "",
        parser=args.parser,
        kind=args.kind,
        force=args.force,
        compute_embeddings=not args.no_embed,
        store=store,
        on_progress=on_progress,
    )
    ok = sum(1 for r in results if r.status == "ok")
    skipped = sum(1 for r in results if r.status == "skipped")
    errors = sum(1 for r in results if r.status == "error")
    console.print(f"\nDirectory ingest: total={len(results)} | OK={ok} | Skipped={skipped} | Errors={errors}")
    return 1 if errors else 0


def cmd_ingest_claude_code(args: argparse.Namespace) -> int:
    from research_kb.book_claude_code import import_claude_code_book

    res = import_claude_code_book(
        published=args.published,
        build_pdf=not args.no_pdf,
        ingest_kb=not args.pdf_only,
        workers=args.workers,
        refresh=args.refresh,
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0


def cmd_ingest_gemini(args: argparse.Namespace) -> int:
    import json

    from research_kb.gemini_pdf import ingest_pdf_gemini

    failed = 0
    if args.md and len(args.md) != len(args.pdfs):
        print("--md needs one Markdown file per PDF, in the same order")
        return 2
    for i, pdf in enumerate(args.pdfs):
        verify_model = args.verify_model if args.verify_formulas else None
        report = ingest_pdf_gemini(
            Path(pdf),
            tags=args.tag,
            force=args.force,
            key_env=args.key_env,
            verify_model=verify_model,
            md_file=Path(args.md[i]) if args.md else None,
        )
        failed += not report["ingested"]
        print(json.dumps(report, ensure_ascii=False))
    return 1 if failed else 0


def cmd_export_bib(args: argparse.Namespace) -> int:
    from research_kb.citations import format_citations

    store = ResearchStore()
    ids = [x.strip() for x in args.ids.split(",") if x.strip()] if args.ids else None
    rows = store.get_papers_metadata(paper_ids=ids, tag=args.tag)
    if not rows:
        console.print("[yellow]No matching papers found to export.[/]")
        return 1
    rendered = format_citations(rows, style=args.format)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
        console.print(f"[green]Exported {len(rows)} {args.format} citations ->[/] {out_path}")
    else:
        print(rendered)
    return 0


def cmd_citations(args: argparse.Namespace) -> int:
    store = ResearchStore()
    if args.rebuild:
        n = store.rebuild_citations()
        console.print(f"[green]Rebuilt internal citation graph:[/] {n} edges")
    if args.paper_id:
        links = store.get_citation_links(args.paper_id)
        console.rule(f"[bold]Citation Links: {args.paper_id}[/]")
        console.print(f"[bold]Cites in library ({len(links['cites_in_library'])}):[/]")
        for it in links["cites_in_library"]:
            console.print(f"  -> {it['paper_id']} ({it['match_method']}) {it['title']}")
        console.print(f"\n[bold]Cited by in library ({len(links['cited_by_in_library'])}):[/]")
        for it in links["cited_by_in_library"]:
            console.print(f"  <- {it['paper_id']} ({it['match_method']}) {it['title']}")
        return 0
    top = store.top_cited_in_library(tag=args.tag, limit=args.top_k)
    table = Table(title=f"Most Cited Papers in Library{f' ({args.tag})' if args.tag else ''}")
    table.add_column("ID", style="cyan")
    table.add_column("Cited By", justify="right")
    table.add_column("Date", no_wrap=True)
    table.add_column("Title")
    for it in top:
        table.add_row(it["paper_id"], str(it["in_library_citations"]), it["published"][:10], it["title"])
    console.print(table)
    return 0


def cmd_stats(_args: argparse.Namespace) -> int:
    store = ResearchStore()
    stats = store.get_stats()
    console.rule("[bold]Research Knowledge Base Stats[/]")
    console.print(
        f"Papers: [bold]{stats['papers']}[/] | Sections: [bold]{stats['sections']}[/] | "
        f"Total Tokens: [bold]~{stats['total_tokens']:,}[/] | Embedded: [bold]{stats['embedded_papers']}[/] | "
        f"Enriched Cards: [bold]{stats['enriched_cards']}[/]"
    )
    console.print(f"Extraction methods: {stats['extraction_methods']}")
    top_tags = list(stats["tags"].items())[:20]
    console.print("Top tags: " + ", ".join(f"{k} ({v})" for k, v in top_tags))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="research-kb", description="Local Research Knowledge Base CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ing = sub.add_parser("ingest", help="Ingest a single arXiv/OpenReview/HF URL, arXiv ID, or local PDF")
    p_ing.add_argument("source", help="arXiv ID/URL, OpenReview URL, HF Papers URL, or local PDF path")
    p_ing.add_argument("--tag", action="append", help="Attach custom tag (repeatable)")
    p_ing.add_argument("--venue", default="", help="Optional venue label (e.g., 'NeurIPS 2026')")
    p_ing.add_argument("--force", action="store_true", help="Re-download and overwrite existing paper/card")
    p_ing.add_argument("--no-embed", action="store_true", help="Skip local embeddings (BM25 only)")
    p_ing.add_argument("--kind", choices=["auto", "paper", "document"], default="auto", help="paper: abstract, sections, references; document: keep every line (contracts, manuals, scans); auto: decide from the text")
    p_ing.set_defaults(func=cmd_ingest)

    p_batch = sub.add_parser("ingest-batch", help="Batch-ingest a YAML or text list of papers")
    p_batch.add_argument("file", help="Path to YAML seed file or plain-text URL list")
    p_batch.add_argument("--workers", type=int, default=4, help="Concurrent download workers (default: 4)")
    p_batch.add_argument("--force", action="store_true", help="Re-download existing papers")
    p_batch.add_argument("--no-embed", action="store_true", help="Skip local embeddings")
    p_batch.set_defaults(func=cmd_ingest_batch)

    p_search = sub.add_parser("search", help="Hybrid BM25 + local semantic search")
    p_search.add_argument("query", help="Search query")
    p_search.add_argument("--mode", choices=["hybrid", "bm25", "semantic"], default="hybrid")
    p_search.add_argument("--tag", default=None)
    p_search.add_argument("--since", default=None, help="Filter papers published >= YYYY-MM-DD")
    p_search.add_argument("--scope", choices=["all", "cards", "sections"], default="all")
    p_search.add_argument("--top-k", type=int, default=8)
    p_search.add_argument("--rerank", action="store_true", help="Apply local ONNX cross-encoder reranking")
    p_search.set_defaults(func=cmd_search)

    p_card = sub.add_parser("card", help="Display a paper's uniform Paper Card")
    p_card.add_argument("paper_id")
    p_card.set_defaults(func=cmd_card)

    p_sec = sub.add_parser("section", help="Display a specific parent section from a paper")
    p_sec.add_argument("paper_id")
    p_sec.add_argument("section_query", help="Section number, heading, or partial heading")
    p_sec.add_argument("--max-tokens", type=int, default=4500)
    p_sec.set_defaults(func=cmd_section)

    p_rel = sub.add_parser("related", help="Find related papers")
    p_rel.add_argument("paper_id")
    p_rel.add_argument("--top-k", type=int, default=5)
    p_rel.set_defaults(func=cmd_related)

    p_note = sub.add_parser("note", help="Attach a personal note and/or tags to a paper")
    p_note.add_argument("paper_id")
    p_note.add_argument("note", nargs="?", default="", help="Note text")
    p_note.add_argument("--tag", action="append", help="Add custom tag (repeatable)")
    p_note.set_defaults(func=cmd_note)

    p_mod = sub.add_parser("search-model", help="Meaning search in English only (default) or many languages; recomputes the index")
    p_mod.add_argument("model", choices=list(EMBEDDING_MODELS))
    p_mod.set_defaults(func=cmd_search_model)

    p_reb = sub.add_parser("rebuild", help="Rebuild SQLite index, INDEX.md, and topics/*.md from disk")
    p_reb.add_argument("--reembed", action="store_true", help="Recompute all local embeddings")
    p_reb.add_argument("--regen-cards", action="store_true", help="Regenerate auto cards (preserves enriched cards)")
    p_reb.set_defaults(func=cmd_rebuild)

    p_d2l = sub.add_parser("ingest-d2l", help="Import Dive into Deep Learning from a clone of github.com/smolix/d2l-neu")
    p_d2l.add_argument("repo", help="Path to the clone (needs chapter_*/*.md, _quarto.yml, d2l.bib, img/)")
    p_d2l.add_argument("--published", required=True, help="Book version date shown on d2l.ai, e.g. 2026-12-02")
    p_d2l.set_defaults(func=cmd_ingest_d2l)

    p_sk = sub.add_parser("ingest-sklearn", help="Download official scikit-learn HTML docs, ingest User Guide, and build bookshelf PDF")
    p_sk.add_argument("--version", default="1.10.0", help="scikit-learn version (default: 1.10.0)")
    p_sk.add_argument("--published", default="2026-12-09", help="Release date YYYY-MM-DD (default: 2026-12-09)")
    p_sk.add_argument("--docs-dir", default="", help="Optional already-extracted HTML docs folder")
    p_sk.add_argument("--no-pdf", action="store_true", help="Skip building bookshelf PDF")
    p_sk.add_argument("--pdf-only", action="store_true", help="Build bookshelf PDF only (skip KB ingestion)")
    p_sk.set_defaults(func=cmd_ingest_sklearn)

    p_cc = sub.add_parser("ingest-claude-code", help="Download official Claude Code docs, ingest 10 chapters, and build bookshelf PDF")
    p_cc.add_argument("--published", default="2026-12-20", help="Snapshot date YYYY-MM-DD (default: 2026-12-20)")
    p_cc.add_argument("--workers", type=int, default=6, help="Concurrent download workers (default: 6)")
    p_cc.add_argument("--refresh", action="store_true", help="Force re-download from code.claude.com/docs")
    p_cc.add_argument("--no-pdf", action="store_true", help="Skip building bookshelf PDF")
    p_cc.add_argument("--pdf-only", action="store_true", help="Build bookshelf PDF only (skip KB ingestion)")
    p_cc.set_defaults(func=cmd_ingest_claude_code)

    p_dir = sub.add_parser("ingest-dir", help="Batch-ingest local PDFs from a drop folder with optional JSON/YAML metadata")
    p_dir.add_argument("folder", help="Directory containing .pdf files")
    p_dir.add_argument("--meta", default="", help="Optional JSON or YAML metadata sidecar (e.g. openreview_meta.json)")
    p_dir.add_argument("--tag", action="append", help="Attach custom tag to all ingested PDFs (repeatable)")
    p_dir.add_argument("--venue", default="", help="Default venue label if missing in sidecar metadata")
    p_dir.add_argument("--parser", choices=["pymupdf", "docling"], default="pymupdf", help="PDF parser backend")
    p_dir.add_argument("--kind", choices=["auto", "paper", "document"], default="auto", help="paper: abstract, sections, references; document: keep every line (contracts, manuals, scans); auto: decide from the text")
    p_dir.add_argument("--force", action="store_true", help="Re-ingest existing papers")
    p_dir.add_argument("--no-embed", action="store_true", help="Skip local embeddings")
    p_dir.set_defaults(func=cmd_ingest_dir)

    p_gem = sub.add_parser("ingest-gemini", help="Clean hard PDFs (journal layouts, drawn formulas) with Gemini; needs GEMINI_API_KEY")
    p_gem.add_argument("pdfs", nargs="+", help="Local PDF files")
    p_gem.add_argument("--tag", action="append", default=[], help="Tag to add (repeatable)")
    p_gem.add_argument("--force", action="store_true", help="Add the paper even if the check against the PDF fails")
    p_gem.add_argument("--key-env", default="GEMINI_API_KEY", help="Environment variable holding the API key to use")
    p_gem.add_argument("--verify-formulas", action="store_true", help="Run a second Gemini pass to cross-check display formulas")
    p_gem.add_argument("--verify-model", default="gemini-3.8-flash", help="Model for --verify-formulas second pass")
    p_gem.add_argument("--md", nargs="+", help="Markdown already made in the Gemini web app, one per PDF (no API call)")
    p_gem.set_defaults(func=cmd_ingest_gemini)

    p_bib = sub.add_parser("export-bib", help="Export verified citations (BibTeX default, IEEE, or GOST)")
    p_bib.add_argument("--tag", default=None, help="Filter papers by tag (e.g. time-series)")
    p_bib.add_argument("--ids", default="", help="Comma-separated paper IDs")
    p_bib.add_argument("--format", choices=["bibtex", "ieee", "gost"], default="bibtex")
    p_bib.add_argument("--out", default="", help="Optional output file path (prints to stdout if omitted)")
    p_bib.set_defaults(func=cmd_export_bib)

    p_cit = sub.add_parser("citations", help="Inspect internal citation links built from refs/*.json")
    p_cit.add_argument("--paper-id", default="", help="Show cites/cited-by links for a single paper")
    p_cit.add_argument("--tag", default=None, help="Filter top-cited papers by tag")
    p_cit.add_argument("--top-k", type=int, default=15)
    p_cit.add_argument("--rebuild", action="store_true", help="Force rebuild of citations table from refs/*.json")
    p_cit.set_defaults(func=cmd_citations)

    p_st = sub.add_parser("stats", help="Show library statistics")
    p_st.set_defaults(func=cmd_stats)

    p_aud = sub.add_parser("audit", help="Run automated quality gate across all papers and cards")
    p_aud.set_defaults(func=cmd_audit)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
