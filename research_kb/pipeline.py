"""End-to-end ingestion, verification, card enrichment, recleaning, and rebuild pipeline."""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

import yaml

from research_kb.cards import (
    extract_personal_notes,
    generate_paper_card,
    read_card_metadata,
    sync_enriched_card,
)
from research_kb.cleaner import assemble_cleaned_paper, parse_paper_file, parse_sections, score_cleaned_markdown
from research_kb.config import (
    CARDS_DIR,
    PAPERS_DIR,
    REFS_DIR,
    ensure_directories,
    load_topic_definitions,
)
from research_kb.documents import IMAGE_SUFFIXES
from research_kb.fetcher import (
    fetch_arxiv_metadata_batch,
    fetch_paper,
    file_slug,
    is_document,
    keep_document,
    make_http_client,
    resolve_source,
)
from research_kb.figures import annotate_figure_refs, fetch_and_save_figures, save_figures
from research_kb.models import CleanedPaper, PaperMeta
from research_kb.store import ResearchStore
from research_kb.topics import auto_tag_paper, normalize_tag, rebuild_index_and_topics


@dataclass
class IngestResult:
    paper_id: str
    source: str
    status: str  # ok | skipped | warning_title_mismatch | error
    title: str = ""
    expected_title: str = ""
    extraction_method: str = ""
    quality_score: int = 100
    est_tokens: int = 0
    tags: list[str] = field(default_factory=list)
    message: str = ""


def _title_similarity(a: str, b: str) -> float:
    na = re.sub(r"[^a-z0-9]+", " ", a.lower()).strip()
    nb = re.sub(r"[^a-z0-9]+", " ", b.lower()).strip()
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


def _write_paper_artifacts(
    paper: CleanedPaper,
    force_card: bool = False,
) -> tuple[Path, Path, str]:
    """Write papers/<id>.md, refs/<id>.json, and compact cards/<id>.md.

    Preserves existing `card_quality: enriched` syntheses via `sync_enriched_card`
    (unless `force_card=True`), and preserves any `## Personal Notes`.
    """
    ensure_directories()
    pid = paper.meta.paper_id
    annotated = annotate_figure_refs(pid, paper.full_markdown)
    if annotated != paper.full_markdown:  # update in place so callers index the annotated sections too
        paper.full_markdown = annotated
        paper.body_markdown = annotate_figure_refs(pid, paper.body_markdown)
        paper.sections = parse_sections(annotated)

    paper_path = PAPERS_DIR / f"{pid}.md"
    card_path = CARDS_DIR / f"{pid}.md"
    refs_path = REFS_DIR / f"{pid}.json"

    # Check existing card BEFORE writing paper so card_quality stays accurate in paper frontmatter too
    existing_fm, _ = read_card_metadata(card_path)
    existing_raw = card_path.read_text(encoding="utf-8") if card_path.exists() else ""
    existing_notes = extract_personal_notes(existing_raw)

    if existing_fm.get("card_quality") == "enriched" and not force_card and existing_raw.strip():
        paper.meta.card_quality = "enriched"
        card_text = sync_enriched_card(existing_raw, paper)
        card_path.write_text(card_text, encoding="utf-8")
        # Re-assemble frontmatter with updated tags/card_quality
        paper = assemble_cleaned_paper(paper.meta, paper.body_markdown, paper.references)
    else:
        card_text = generate_paper_card(paper, existing_notes=existing_notes)
        card_path.write_text(card_text, encoding="utf-8")

    paper_path.write_text(paper.full_markdown, encoding="utf-8")

    if paper.references:
        refs_path.write_text(
            json.dumps(
                {"paper_id": pid, "count": len(paper.references), "references": paper.references},
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    return paper_path, card_path, card_text


def ingest_single(
    source: str,
    store: ResearchStore | None = None,
    tags: list[str] | None = None,
    venue: str = "",
    seed_summary: str = "",
    expected_title: str = "",
    force: bool = False,
    compute_embeddings: bool = True,
    rebuild_views: bool = True,
    prefetched_meta: PaperMeta | None = None,
    kind: str = "auto",
) -> IngestResult:
    """Ingest a single paper from arXiv, HuggingFace Papers, OpenReview, or local PDF."""
    ensure_directories()
    active_store = store or ResearchStore()
    topic_defs = load_topic_definitions()

    try:
        resolved = resolve_source(source)
    except Exception as exc:
        return IngestResult(paper_id="unknown", source=source, status="error", message=str(exc))

    paper_path = PAPERS_DIR / f"{resolved.canonical_id}.md"
    if paper_path.exists() and not force:
        cleaned = load_cleaned_paper_from_disk(resolved.canonical_id, store=active_store)
        if cleaned is not None:
            if tags:
                cleaned.meta.tags = sorted(set(cleaned.meta.tags) | {normalize_tag(t) for t in tags if normalize_tag(t)})
            if venue and not cleaned.meta.venue:
                cleaned.meta.venue = venue
            if seed_summary and not cleaned.meta.seed_summary:
                cleaned.meta.seed_summary = seed_summary
            _, _, card_text = _write_paper_artifacts(cleaned, force_card=False)
            active_store.upsert_paper(cleaned, card_text, compute_embeddings=compute_embeddings)
            if rebuild_views:
                rebuild_index_and_topics(active_store.list_papers(limit=10000), topic_defs=topic_defs)
            return IngestResult(
                paper_id=cleaned.meta.paper_id,
                source=source,
                status="skipped",
                title=cleaned.meta.title,
                expected_title=expected_title,
                extraction_method=cleaned.meta.extraction_method,
                est_tokens=cleaned.meta.est_tokens,
                tags=cleaned.meta.tags,
                message="Already downloaded; synced index & card.",
            )

    try:
        cleaned = fetch_paper(source, prefetched_meta=prefetched_meta, kind=kind)
    except Exception as exc:
        return IngestResult(
            paper_id=resolved.canonical_id,
            source=source,
            status="error",
            expected_title=expected_title,
            message=str(exc),
        )

    # A failed download (e.g. arXiv rate limiting) must never overwrite an existing full paper with a stub
    if paper_path.exists() and cleaned.meta.extraction_method == "metadata_only":
        return IngestResult(
            paper_id=resolved.canonical_id,
            source=source,
            status="error",
            expected_title=expected_title,
            message="All extraction tiers failed; kept the existing paper.",
        )

    if venue and not cleaned.meta.venue:
        cleaned.meta.venue = venue
    if seed_summary:
        cleaned.meta.seed_summary = seed_summary

    cleaned.meta.tags = auto_tag_paper(cleaned.meta, seed_tags=tags, topic_defs=topic_defs)
    cleaned = assemble_cleaned_paper(cleaned.meta, cleaned.body_markdown, cleaned.references)

    q_score, q_issues = _score(cleaned)
    status = "ok"
    msg = ", ".join(q_issues) if q_issues else ""
    if expected_title:
        sim = _title_similarity(expected_title, cleaned.meta.title)
        if sim < 0.65:
            status = "warning_title_mismatch"
            msg = f"Title mismatch (sim={sim:.2f}): expected '{expected_title}', fetched '{cleaned.meta.title}'"

    _save_paper_figures(cleaned.meta.paper_id, cleaned.meta.pdf_url, resolved.local_path)
    _, _, card_text = _write_paper_artifacts(cleaned, force_card=False)
    active_store.upsert_paper(cleaned, card_text, compute_embeddings=compute_embeddings)

    if rebuild_views:
        rebuild_index_and_topics(active_store.list_papers(limit=10000), topic_defs=topic_defs)

    return IngestResult(
        paper_id=cleaned.meta.paper_id,
        source=source,
        status=status,
        title=cleaned.meta.title,
        expected_title=expected_title,
        extraction_method=cleaned.meta.extraction_method,
        quality_score=q_score,
        est_tokens=cleaned.meta.est_tokens,
        tags=cleaned.meta.tags,
        message=msg,
    )


def index_document(doc_id: str, store: ResearchStore | None = None) -> None:
    """Puts a stored document, with a person's corrections, into the search index; its tags and notes stay."""
    from research_kb import docstore

    active_store = store or ResearchStore()
    rec = docstore.load(doc_id)
    body, method = keep_document(doc_id, rec["file"], docstore.source_path(rec).read_bytes())
    old = load_cleaned_paper_from_disk(doc_id, store=active_store)
    url = docstore.source_path(rec).as_uri()
    meta = old.meta if old else PaperMeta(paper_id=doc_id, title=rec["title"], url=url, pdf_url=url, source_type="local_pdf")
    meta.extraction_method = method
    cleaned = assemble_cleaned_paper(meta, body, [])
    _, _, card_text = _write_paper_artifacts(cleaned)
    active_store.upsert_paper(cleaned, card_text)
    rebuild_index_and_topics(active_store.list_papers(limit=10000), topic_defs=load_topic_definitions())


def _score(cleaned: CleanedPaper) -> tuple[int, list[str]]:
    """The quality score is built for papers; a document only says when it must be checked against the original."""
    if cleaned.meta.extraction_method in ("document", "ocr"):
        head = cleaned.body_markdown[:800]
        issues = ["read_by_ocr_check_numbers"] if cleaned.meta.extraction_method == "ocr" else []
        return (50, [*issues, "poor_scan"]) if "> " in head and "Poor scan" in head else (100, issues)
    return score_cleaned_markdown(cleaned.body_markdown, cleaned.references, expect_references=False)


def _save_paper_figures(paper_id: str, pdf_url: str, local_path: Path | None) -> None:
    """Crop figure snapshots from the paper PDF (local file or download); failures leave the paper without figures."""
    if local_path is not None and local_path.suffix.lower() == ".pdf":
        try:
            save_figures(paper_id, Path(local_path).read_bytes())
        except RuntimeError:  # pymupdf raises FileDataError (a RuntimeError) on unreadable PDFs
            pass
    elif pdf_url.startswith("http"):
        fetch_and_save_figures(paper_id, pdf_url)


def _load_batch_entries(batch_path: Path) -> list[dict[str, Any]]:
    text = batch_path.read_text(encoding="utf-8")
    if batch_path.suffix.lower() in (".yaml", ".yml"):
        raw = yaml.safe_load(text) or {}
        items = raw.get("papers") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            raise ValueError("YAML batch file must contain a list or a 'papers:' list.")
        out: list[dict[str, Any]] = []
        for item in items:
            if isinstance(item, str):
                out.append({"url": item})
            elif isinstance(item, dict) and (item.get("url") or item.get("id") or item.get("source")):
                out.append(
                    {
                        "url": str(item.get("url") or item.get("id") or item.get("source")),
                        "title": str(item.get("title") or ""),
                        "venue": str(item.get("venue") or ""),
                        "tags": list(item.get("tags") or []),
                        "seed_summary": str(item.get("seed_summary") or ""),
                    }
                )
        return out

    entries: list[dict[str, Any]] = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        entries.append({"url": s})
    return entries


def ingest_batch(
    batch_path: Path,
    store: ResearchStore | None = None,
    force: bool = False,
    compute_embeddings: bool = True,
    max_workers: int = 4,
    on_progress: Callable[[IngestResult, int, int], None] | None = None,
) -> list[IngestResult]:
    """Batch-ingest a YAML or text list of papers with quality-gated fetching & preserved enriched cards."""
    ensure_directories()
    active_store = store or ResearchStore()
    topic_defs = load_topic_definitions()
    entries = _load_batch_entries(batch_path)
    total = len(entries)

    arxiv_ids: list[str] = []
    for ent in entries:
        try:
            r = resolve_source(ent["url"])
            if r.source_type == "arxiv":
                arxiv_ids.append(r.raw_id)
        except ValueError:
            pass

    # Reuse existing disk metadata if present, only querying arXiv API for missing ones
    prefetched: dict[str, PaperMeta] = {}
    need_api_ids: list[str] = []
    for aid in sorted(set(arxiv_ids)):
        existing = load_cleaned_paper_from_disk(aid, store=active_store)
        if existing is not None:
            m = existing.meta
            m.extraction_method = ""  # Allow fresh extraction when force=True
            prefetched[aid] = m
        else:
            need_api_ids.append(aid)

    if need_api_ids:
        with make_http_client() as client:
            prefetched.update(fetch_arxiv_metadata_batch(need_api_ids, client))

    def _download_worker(ent: dict[str, Any]) -> tuple[dict[str, Any], CleanedPaper | None, IngestResult | None]:
        src = ent["url"]
        expected_title = ent.get("title", "")
        try:
            resolved = resolve_source(src)
        except Exception as exc:
            return ent, None, IngestResult("unknown", src, "error", expected_title=expected_title, message=str(exc))

        paper_path = PAPERS_DIR / f"{resolved.canonical_id}.md"
        if paper_path.exists() and not force:
            existing = load_cleaned_paper_from_disk(resolved.canonical_id, store=active_store)
            if existing is not None:
                if ent.get("tags"):
                    existing.meta.tags = sorted(
                        set(existing.meta.tags) | {normalize_tag(t) for t in ent["tags"] if normalize_tag(t)}
                    )
                if ent.get("venue") and not existing.meta.venue:
                    existing.meta.venue = ent["venue"]
                return ent, existing, IngestResult(
                    paper_id=existing.meta.paper_id,
                    source=src,
                    status="skipped",
                    title=existing.meta.title,
                    expected_title=expected_title,
                    extraction_method=existing.meta.extraction_method,
                    est_tokens=existing.meta.est_tokens,
                    tags=existing.meta.tags,
                    message="Already on disk",
                )

        meta_hint = prefetched.get(resolved.raw_id) if resolved.source_type == "arxiv" else None
        try:
            time.sleep(0.15)
            cleaned = fetch_paper(src, prefetched_meta=meta_hint)
        except Exception as exc:
            return ent, None, IngestResult(
                paper_id=resolved.canonical_id,
                source=src,
                status="error",
                expected_title=expected_title,
                message=str(exc),
            )

        if paper_path.exists() and cleaned.meta.extraction_method == "metadata_only":
            return ent, None, IngestResult(
                paper_id=resolved.canonical_id,
                source=src,
                status="error",
                expected_title=expected_title,
                message="All extraction tiers failed; kept the existing paper.",
            )

        if ent.get("venue") and not cleaned.meta.venue:
            cleaned.meta.venue = ent["venue"]
        if ent.get("seed_summary"):
            cleaned.meta.seed_summary = ent["seed_summary"]
        cleaned.meta.tags = auto_tag_paper(cleaned.meta, seed_tags=ent.get("tags"), topic_defs=topic_defs)
        cleaned = assemble_cleaned_paper(cleaned.meta, cleaned.body_markdown, cleaned.references)

        q_score, q_issues = _score(cleaned)
        status = "ok"
        msg = ", ".join(q_issues) if q_issues else ""
        if expected_title:
            sim = _title_similarity(expected_title, cleaned.meta.title)
            if sim < 0.65:
                status = "warning_title_mismatch"
                msg = f"Title mismatch (sim={sim:.2f}): expected '{expected_title}' vs fetched '{cleaned.meta.title}'"
        _save_paper_figures(cleaned.meta.paper_id, cleaned.meta.pdf_url, resolved.local_path)

        return ent, cleaned, IngestResult(
            paper_id=cleaned.meta.paper_id,
            source=src,
            status=status,
            title=cleaned.meta.title,
            expected_title=expected_title,
            extraction_method=cleaned.meta.extraction_method,
            quality_score=q_score,
            est_tokens=cleaned.meta.est_tokens,
            tags=cleaned.meta.tags,
            message=msg,
        )

    results: list[IngestResult] = []
    done_count = 0
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futs = [pool.submit(_download_worker, ent) for ent in entries]
        for fut in as_completed(futs):
            _ent, cleaned, res = fut.result()
            done_count += 1
            if cleaned is not None and res is not None:
                _, _, card_text = _write_paper_artifacts(cleaned, force_card=False)
                active_store.upsert_paper(cleaned, card_text, compute_embeddings=compute_embeddings)
            if res is not None:
                results.append(res)
                if on_progress:
                    on_progress(res, done_count, total)

    rebuild_index_and_topics(active_store.list_papers(limit=10000), topic_defs=topic_defs)
    return results


def _load_dir_metadata(meta_path: Path | None) -> dict[str, dict[str, Any]]:
    """Load optional JSON/YAML sidecar metadata indexed by filename, stem, and id."""
    if not meta_path or not meta_path.exists():
        return {}
    raw_text = meta_path.read_text(encoding="utf-8")
    data = json.loads(raw_text) if meta_path.suffix.lower() == ".json" else (yaml.safe_load(raw_text) or {})
    by_key: dict[str, dict[str, Any]] = {}
    items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(data, dict):
        if isinstance(data.get("papers"), list):
            items = [("", x) for x in data["papers"] if isinstance(x, dict)]
        else:
            items = [(str(k), v) for k, v in data.items() if isinstance(v, dict)]
    elif isinstance(data, list):
        items = [("", x) for x in data if isinstance(x, dict)]

    for key, rec in items:
        for cand in (key, rec.get("file"), rec.get("filename"), rec.get("id"), rec.get("paper_id")):
            if cand:
                c = str(cand).strip()
                by_key[c.lower()] = rec
                by_key[Path(c).stem.lower()] = rec
    return by_key


def _match_pdf_meta(pdf_path: Path, meta_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    for cand in (pdf_path.name.lower(), pdf_path.stem.lower()):
        if cand in meta_map:
            return meta_map[cand]
    stem_low = pdf_path.stem.lower()
    for k, rec in meta_map.items():
        if len(k) >= 6 and k in stem_low:
            return rec
    return {}


def _clean_pdf_with_docling(pdf_path: Path) -> tuple[str, list[str], str]:
    """Optional Docling converter (lazy-imported only when --parser docling is requested)."""
    try:
        from docling.document_converter import DocumentConverter  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("Docling is not installed in this environment. Use --parser pymupdf or install docling.") from exc
    from research_kb.cleaner import _normalize_whitespace, _strip_noise_markdown_sections

    res = DocumentConverter().convert(str(pdf_path))
    md = res.document.export_to_markdown()
    # Extract references section if present before stripping boilerplate
    refs: list[str] = []
    ref_m = re.search(r"(?im)^#{1,3}\s+(?:References|Bibliography)\s*\n+(.*?)(?=\n#{1,3}\s+|\Z)", md, flags=re.DOTALL)
    if ref_m:
        for ln in ref_m.group(1).splitlines():
            s = ln.strip().lstrip("-* ").strip()
            if len(s) > 20:
                refs.append(s)
    md = _strip_noise_markdown_sections(md)
    abstract = ""
    abs_m = re.search(r"(?im)^#{1,3}\s+Abstract\s*\n+(.*?)(?=\n#{1,3}\s+|\Z)", md, flags=re.DOTALL)
    if abs_m:
        abstract = _normalize_whitespace(abs_m.group(1))
        md = md[: abs_m.start()] + "\n" + md[abs_m.end() :]
    return _normalize_whitespace(md), refs, abstract


def ingest_directory(
    folder: Path,
    meta_path: Path | None = None,
    tags: list[str] | None = None,
    venue: str = "",
    parser: str = "pymupdf",
    kind: str = "auto",
    force: bool = False,
    compute_embeddings: bool = True,
    store: ResearchStore | None = None,
    on_progress: Callable[[IngestResult, int, int], None] | None = None,
) -> list[IngestResult]:
    """Batch-ingest local PDFs and page pictures from a drop folder with optional JSON/YAML sidecar metadata."""
    from research_kb.cleaner import clean_pdf_bytes

    ensure_directories()
    active_store = store or ResearchStore()
    topic_defs = load_topic_definitions()
    meta_map = _load_dir_metadata(meta_path)
    pdfs = sorted(p for p in folder.iterdir() if p.suffix.lower() in {".pdf", *IMAGE_SUFFIXES})
    total = len(pdfs)
    results: list[IngestResult] = []

    for idx, pdf_path in enumerate(pdfs, 1):
        rec = _match_pdf_meta(pdf_path, meta_map)
        raw_id = str(rec.get("paper_id") or rec.get("id") or "").strip()
        if raw_id and not raw_id.startswith(("openreview-", "pdf-", "doi-")) and "openreview" in str(rec.get("url") or "").lower():
            pid = f"openreview-{raw_id}"
        elif raw_id:
            pid = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_id).strip("-")
        else:
            pid = f"pdf-{file_slug(pdf_path.stem)[:48]}"

        paper_path = PAPERS_DIR / f"{pid}.md"
        if paper_path.exists() and not force:
            existing = load_cleaned_paper_from_disk(pid, store=active_store)
            res = IngestResult(
                paper_id=pid,
                source=str(pdf_path),
                status="skipped",
                title=existing.meta.title if existing else pdf_path.stem,
                extraction_method=existing.meta.extraction_method if existing else "",
                est_tokens=existing.meta.est_tokens if existing else 0,
                tags=existing.meta.tags if existing else [],
                message="Already on disk",
            )
            results.append(res)
            if on_progress:
                on_progress(res, idx, total)
            continue

        try:
            pdf_bytes = pdf_path.read_bytes()
            if parser == "docling":
                body_md, refs, abstract = _clean_pdf_with_docling(pdf_path)
                ext_method = "pdf_docling"
            elif is_document(pdf_path, pdf_bytes, kind):
                body_md, ext_method = keep_document(pid, pdf_path.name, pdf_bytes)
                refs, abstract = [], ""
            else:
                body_md, refs, abstract = clean_pdf_bytes(pdf_bytes)
                ext_method = "pdf"

            rec_tags = list(rec.get("tags") or [])
            merged_seed_tags = list(tags or []) + rec_tags
            url = str(rec.get("url") or pdf_path.resolve().as_uri())
            src_type = str(rec.get("source_type") or ("openreview" if "openreview" in url.lower() or pid.startswith("openreview-") else "local_pdf"))
            meta = PaperMeta(
                paper_id=pid,
                title=str(rec.get("title") or pdf_path.stem.replace("_", " ").replace("-", " ")),
                authors=list(rec.get("authors") or []),
                published=str(rec.get("published") or ""),
                venue=str(rec.get("venue") or venue),
                abstract=str(rec.get("abstract") or abstract),
                url=url,
                pdf_url=str(rec.get("pdf_url") or ""),
                source_type=src_type,
                extraction_method=ext_method,
            )
            meta.tags = auto_tag_paper(meta, seed_tags=merged_seed_tags or None, topic_defs=topic_defs)
            cleaned = assemble_cleaned_paper(meta, body_md, refs)
            q_score, q_issues = _score(cleaned)

            _save_paper_figures(pid, "", pdf_path)
            _, _, card_text = _write_paper_artifacts(cleaned, force_card=False)
            active_store.upsert_paper(cleaned, card_text, compute_embeddings=compute_embeddings)

            res = IngestResult(
                paper_id=pid,
                source=str(pdf_path),
                status="ok",
                title=cleaned.meta.title,
                extraction_method=ext_method,
                quality_score=q_score,
                est_tokens=cleaned.meta.est_tokens,
                tags=cleaned.meta.tags,
                message=", ".join(q_issues) if q_issues else "",
            )
        except Exception as exc:
            res = IngestResult(paper_id=pid, source=str(pdf_path), status="error", message=str(exc))

        results.append(res)
        if on_progress:
            on_progress(res, idx, total)

    if any(r.status == "ok" for r in results):
        rebuild_index_and_topics(active_store.list_papers(limit=10000), topic_defs=topic_defs)
    return results


def load_cleaned_paper_from_disk(paper_id: str, store: ResearchStore | None = None) -> CleanedPaper | None:
    """Reconstruct a CleanedPaper object from papers/<paper_id>.md and refs/<paper_id>.json."""
    paper_path = PAPERS_DIR / f"{paper_id}.md"
    if not paper_path.exists():
        return None
    full_text = paper_path.read_text(encoding="utf-8")
    fm, body, sections = parse_paper_file(full_text)

    abstract = ""
    for sec in sections:
        if sec.heading.lower() == "abstract":
            lines = [ln for ln in sec.content.splitlines() if not ln.strip().startswith("#")]
            abstract = "\n".join(lines).strip()
            break

    refs: list[str] = []
    refs_path = REFS_DIR / f"{paper_id}.json"
    if refs_path.exists():
        try:
            refs = json.loads(refs_path.read_text(encoding="utf-8")).get("references") or []
        except Exception:
            refs = []

    authors = list(fm.get("authors") or [])
    if not authors and store is not None:
        authors = store.get_existing_authors(paper_id)

    meta = PaperMeta(
        paper_id=str(fm.get("id") or paper_id),
        title=str(fm.get("title") or paper_id),
        authors=authors,
        published=str(fm.get("published") or ""),
        venue=str(fm.get("venue") or ""),
        abstract=abstract,
        url=str(fm.get("url") or f"https://arxiv.org/abs/{paper_id}"),
        pdf_url=str(fm.get("pdf_url") or f"https://arxiv.org/pdf/{paper_id}.pdf"),
        source_type=str(fm.get("source_type") or "arxiv"),
        extraction_method=str(fm.get("extraction_method") or ""),
        arxiv_categories=list(fm.get("arxiv_categories") or []),
        tags=list(fm.get("tags") or []),
        code_urls=list(fm.get("code_urls") or []),
        card_quality=str(fm.get("card_quality") or "auto"),
        word_count=int(fm.get("word_count") or len(body.split())),
        est_tokens=int(fm.get("est_tokens") or 0),
    )

    return CleanedPaper(
        meta=meta,
        body_markdown=body,
        sections=sections,
        references=refs,
        full_markdown=full_text,
    )


def rebuild_library(
    store: ResearchStore | None = None,
    reembed: bool = False,
    regenerate_auto_cards: bool = False,
) -> dict[str, Any]:
    """Rebuild SQLite index, slimmed cards, INDEX.md dashboard, and curated topics/*.md from disk."""
    ensure_directories()
    active_store = store or ResearchStore()
    topic_defs = load_topic_definitions()

    paper_files = sorted(PAPERS_DIR.glob("*.md"))
    reindexed = 0
    for pf in paper_files:
        pid = pf.stem
        cleaned = load_cleaned_paper_from_disk(pid, store=active_store)
        if not cleaned:
            continue
        card_path = CARDS_DIR / f"{pid}.md"
        if regenerate_auto_cards or not card_path.exists():
            _, _, card_text = _write_paper_artifacts(cleaned, force_card=False)
        else:
            fm, _ = read_card_metadata(card_path)
            if fm.get("card_quality") == "enriched":
                cleaned.meta.card_quality = "enriched"
                card_text = sync_enriched_card(card_path.read_text(encoding="utf-8"), cleaned)
                card_path.write_text(card_text, encoding="utf-8")
            else:
                card_text = card_path.read_text(encoding="utf-8")
        active_store.upsert_paper(cleaned, card_text, compute_embeddings=reembed)
        reindexed += 1

    summary = rebuild_index_and_topics(active_store.list_papers(limit=10000), topic_defs=topic_defs)
    summary["reindexed"] = reindexed
    summary["citation_edges"] = active_store.rebuild_citations()
    return summary


def save_note_or_tags(
    paper_id: str,
    store: ResearchStore | None = None,
    note: str | None = None,
    add_tags: list[str] | None = None,
) -> dict[str, Any]:
    active_store = store or ResearchStore()
    cleaned = load_cleaned_paper_from_disk(paper_id, store=active_store)
    if cleaned is None:
        raise FileNotFoundError(f"Paper not found in library: {paper_id}")

    if note and note.strip():
        active_store.add_note(paper_id, note.strip())

    changed_tags = False
    if add_tags:
        new_tags = {normalize_tag(t) for t in add_tags if normalize_tag(t)}
        merged = sorted(set(cleaned.meta.tags) | new_tags)
        if merged != sorted(set(cleaned.meta.tags)):
            cleaned.meta.tags = merged
            changed_tags = True

    card_path = CARDS_DIR / f"{paper_id}.md"
    card_text = card_path.read_text(encoding="utf-8") if card_path.exists() else generate_paper_card(cleaned)

    if note and note.strip():
        if "## Personal Notes" in card_text:
            card_text = card_text.rstrip() + f"\n- {note.strip()}\n"
        else:
            card_text = card_text.rstrip() + f"\n\n## Personal Notes\n\n- {note.strip()}\n"
        card_path.write_text(card_text, encoding="utf-8")

    if changed_tags:
        paper_path = PAPERS_DIR / f"{paper_id}.md"
        raw_paper = paper_path.read_text(encoding="utf-8")
        fm, body, _ = parse_paper_file(raw_paper)
        fm["tags"] = cleaned.meta.tags
        fm.pop("authors", None)
        fm_yaml = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()
        paper_path.write_text(f"---\n{fm_yaml}\n---\n\n{body}\n", encoding="utf-8")

        cfm, cbody = read_card_metadata(card_path)
        if cfm:
            cfm["tags"] = cleaned.meta.tags
            cfm.pop("authors", None)
            cfm_yaml = yaml.safe_dump(cfm, sort_keys=False, allow_unicode=True).strip()
            card_text = f"---\n{cfm_yaml}\n---\n\n{cbody}\n"
            card_path.write_text(card_text, encoding="utf-8")

    cleaned = load_cleaned_paper_from_disk(paper_id, store=active_store) or cleaned
    active_store.upsert_paper(cleaned, card_text, compute_embeddings=False)
    rebuild_index_and_topics(active_store.list_papers(limit=10000))
    return {"paper_id": paper_id, "tags": cleaned.meta.tags, "note_added": bool(note and note.strip())}


def update_enriched_card(
    paper_id: str,
    card_markdown: str,
    store: ResearchStore | None = None,
) -> dict[str, Any]:
    """Save a Claude-enriched compact Paper Card (`card_quality: enriched`), strip authors, sync Section Map, and re-index."""
    active_store = store or ResearchStore()
    cleaned = load_cleaned_paper_from_disk(paper_id, store=active_store)
    if cleaned is None:
        raise FileNotFoundError(f"Paper not found in library: {paper_id}")

    card_path = CARDS_DIR / f"{paper_id}.md"
    if card_markdown.startswith("---\n"):
        end = card_markdown.find("\n---\n", 4)
        if end != -1:
            fm = yaml.safe_load(card_markdown[4:end]) or {}
            fm.pop("authors", None)
            fm["id"] = paper_id
            fm["card_quality"] = "enriched"
            if fm.get("tags"):
                cleaned.meta.tags = sorted({normalize_tag(str(t)) for t in fm["tags"] if normalize_tag(str(t))})
                fm["tags"] = cleaned.meta.tags
            fm_yaml = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()
            card_markdown = f"---\n{fm_yaml}\n---\n\n{card_markdown[end + 5:].strip()}\n"
    else:
        fm = cleaned.meta.to_frontmatter()
        fm["card_quality"] = "enriched"
        fm_yaml = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()
        card_markdown = f"---\n{fm_yaml}\n---\n\n{card_markdown.strip()}\n"

    # Enforce compact top-level Section Map & clean frontmatter automatically
    card_markdown = sync_enriched_card(card_markdown, cleaned)
    card_path.write_text(card_markdown, encoding="utf-8")
    cleaned.meta.card_quality = "enriched"
    active_store.upsert_paper(cleaned, card_markdown, compute_embeddings=True)
    rebuild_index_and_topics(active_store.list_papers(limit=10000))
    return {"paper_id": paper_id, "card_quality": "enriched", "card_path": str(card_path)}
