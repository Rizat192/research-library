"""Quality-gated paper resolver & 3-tier content fetcher (arXiv HTML -> LaTeX -> PDF / OpenReview / Local PDF).

Automatically scores each extraction tier and rejects degraded/truncated HTML renders
(e.g. LaTeXML expl3 macro errors or missing bibliographies) in favor of clean LaTeX or PDF.
"""

from __future__ import annotations

import hashlib
import html
import io
import re
import tarfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from pathlib import Path

import httpx

from research_kb.cleaner import (
    assemble_cleaned_paper,
    clean_arxiv_html,
    clean_latex_source,
    clean_pdf_bytes,
    extract_code_urls,
    score_cleaned_markdown,
)
from research_kb.config import HTTP_USER_AGENT
from research_kb.documents import IMAGE_SUFFIXES, DocumentText, looks_like_paper, ocr_note, read_document
from research_kb.models import CleanedPaper, PaperMeta

ARXIV_ID_RE = re.compile(
    r"(?:arxiv\.org/(?:abs|pdf|html|e-print)/|huggingface\.co/papers/)?(\d{4}\.\d{4,5})(?:v\d+)?",
    re.IGNORECASE,
)
PDF_TIER_PENALTY = 15
OPENREVIEW_ID_RE =re.compile(r"openreview\.net/(?:forum|pdf)\?id=([A-Za-z0-9_\-]+)", re.IGNORECASE)

ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}


@dataclass
class ResolvedSource:
    source_type: str  # arxiv | openreview | local_pdf
    canonical_id: str
    raw_id: str
    url: str
    local_path: Path | None = None


_CYRILLIC = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюяәғқңөұүһіїєґ",
    "a b v g d e e zh z i y k l m n o p r s t u f kh ts ch sh shch _ y _ e yu ya a g q n o u u h i i e g".replace("_", "").split(" "),
))


def file_slug(stem: str) -> str:
    """ASCII id for a file name; Cyrillic is transliterated, other scripts get a hash."""
    low = stem.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", "".join(_CYRILLIC.get(c, c) for c in low)).strip("-")
    return slug or hashlib.sha1(low.encode()).hexdigest()[:10]


def resolve_source(source: str) -> ResolvedSource:
    """Resolve an arXiv ID/URL, HuggingFace Papers URL, OpenReview URL, or local PDF path."""
    s = source.strip()

    p = Path(s)
    if p.exists() and p.is_file():
        slug = file_slug(p.stem)[:60]
        return ResolvedSource(
            source_type="local_pdf",
            canonical_id=f"local-{slug}",
            raw_id=p.stem,
            url=p.resolve().as_uri(),
            local_path=p.resolve(),
        )

    or_m = OPENREVIEW_ID_RE.search(s)
    if or_m:
        oid = or_m.group(1)
        return ResolvedSource(
            source_type="openreview",
            canonical_id=f"openreview-{oid}",
            raw_id=oid,
            url=f"https://openreview.net/forum?id={oid}",
        )

    ax_m = ARXIV_ID_RE.search(s)
    if ax_m:
        aid = ax_m.group(1)
        return ResolvedSource(
            source_type="arxiv",
            canonical_id=aid,
            raw_id=aid,
            url=f"https://arxiv.org/abs/{aid}",
        )

    raise ValueError(
        f"Unrecognized paper source (expected arXiv ID/URL, OpenReview URL, HF Papers URL, or local PDF): {source}"
    )


def make_http_client(timeout: float = 30.0) -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": HTTP_USER_AGENT},
        follow_redirects=True,
        timeout=httpx.Timeout(timeout, connect=15.0),
    )


def _get_with_retry(client: httpx.Client, url: str, retries: int = 3, delay: float = 1.5) -> httpx.Response | None:
    for attempt in range(retries):
        try:
            resp = client.get(url)
            if resp.status_code == 200:
                return resp
            if resp.status_code in (404, 410):
                return resp
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(delay * (attempt + 1))
                continue
            return resp
        except httpx.HTTPError:
            if attempt + 1 < retries:
                time.sleep(delay * (attempt + 1))
    return None


def fetch_arxiv_metadata_batch(arxiv_ids: list[str], client: httpx.Client) -> dict[str, PaperMeta]:
    """Fetch authoritative metadata for multiple arXiv IDs in batches via Atom API."""
    results: dict[str, PaperMeta] = {}
    batch_size = 25
    for i in range(0, len(arxiv_ids), batch_size):
        chunk = arxiv_ids[i : i + batch_size]
        url = f"https://export.arxiv.org/api/query?id_list={','.join(chunk)}&max_results={len(chunk)}"
        resp = _get_with_retry(client, url)
        if not resp or resp.status_code != 200:
            continue
        root = ET.fromstring(resp.text)
        for entry in root.findall("atom:entry", ATOM_NS):
            id_el = entry.find("atom:id", ATOM_NS)
            if id_el is None or not id_el.text:
                continue
            m = ARXIV_ID_RE.search(id_el.text)
            if not m:
                continue
            aid = m.group(1)
            title = re.sub(r"\s+", " ", (entry.findtext("atom:title", "", ATOM_NS) or "")).strip()
            if not title or title.lower() == "error":
                continue
            abstract = re.sub(r"\s+", " ", (entry.findtext("atom:summary", "", ATOM_NS) or "")).strip()
            published = (entry.findtext("atom:published", "", ATOM_NS) or "")[:10]
            updated = (entry.findtext("atom:updated", "", ATOM_NS) or "")[:10]
            authors = [
                (a.findtext("atom:name", "", ATOM_NS) or "").strip()
                for a in entry.findall("atom:author", ATOM_NS)
                if (a.findtext("atom:name", "", ATOM_NS) or "").strip()
            ]
            cats = [c.attrib.get("term", "") for c in entry.findall("atom:category", ATOM_NS) if c.attrib.get("term")]
            comment = (entry.findtext("arxiv:comment", "", ATOM_NS) or "").strip()
            journal_ref = (entry.findtext("arxiv:journal_ref", "", ATOM_NS) or "").strip()

            venue = journal_ref
            if not venue and comment:
                vm = re.search(
                    r"\b(NeurIPS|ICML|ICLR|CVPR|ICCV|ECCV|ACL|EMNLP|SIGMOD|VLDB|KDD|AAAI|IEEE BigData|RSS|CoRL)\s*20\d{2}\b",
                    comment,
                    re.IGNORECASE,
                )
                if vm:
                    venue = vm.group(0)

            results[aid] = PaperMeta(
                paper_id=aid,
                title=title,
                authors=authors,
                published=published,
                updated=updated,
                venue=venue,
                abstract=abstract,
                url=f"https://arxiv.org/abs/{aid}",
                pdf_url=f"https://arxiv.org/pdf/{aid}.pdf",
                source_type="arxiv",
                arxiv_categories=cats,
                code_urls=extract_code_urls(abstract, comment),
                extra={"comment": comment} if comment else {},
            )
        if i + batch_size < len(arxiv_ids):
            time.sleep(0.5)
    for aid in arxiv_ids:  # API rate-limited or down: the abs page carries the same metadata in citation_* tags
        if aid not in results and (meta := _metadata_from_abs_page(aid, client)):
            results[aid] = meta
    return results


def _metadata_from_abs_page(aid: str, client: httpx.Client) -> PaperMeta | None:
    resp = _get_with_retry(client, f"https://arxiv.org/abs/{aid}")
    if not resp or resp.status_code != 200:
        return None
    tags: dict[str, list[str]] = {}
    for name, value in re.findall(r'<meta name="citation_(\w+)" content="([^"]*)"', resp.text):
        tags.setdefault(name, []).append(html.unescape(value).strip())
    title = re.sub(r"\s+", " ", tags.get("title", [""])[0])
    if not title:
        return None
    abstract = re.sub(r"\s+", " ", tags.get("abstract", [""])[0])
    published = tags.get("date", [""])[0].replace("/", "-")
    return PaperMeta(
        paper_id=aid,
        title=title,
        authors=[" ".join(reversed(a.split(", ", 1))) for a in tags.get("author", [])],  # "Last, First" -> "First Last"
        published=published,
        updated=tags.get("online_date", [published])[0].replace("/", "-"),
        abstract=abstract,
        url=f"https://arxiv.org/abs/{aid}",
        pdf_url=f"https://arxiv.org/pdf/{aid}.pdf",
        source_type="arxiv",
        code_urls=extract_code_urls(abstract, ""),
    )


def _extract_tex_and_bbl_from_tar(raw_bytes: bytes) -> tuple[str | None, str]:
    """Extract and inline \\input{} files plus optional .bbl bibliography from an arXiv e-print archive."""
    if b"\\begin{document}" in raw_bytes[:100_000] and not raw_bytes[:2] == b"\x1f\x8b":
        return raw_bytes.decode("utf-8", errors="replace"), ""

    try:
        tf = tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:*")
    except tarfile.TarError:
        return None, ""

    tex_files: dict[str, str] = {}
    bbl_parts: list[str] = []
    with tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            low = member.name.lower()
            if low.endswith(".tex"):
                f = tf.extractfile(member)
                if f:
                    tex_files[member.name.lstrip("./")] = f.read().decode("utf-8", errors="replace")
            elif low.endswith((".bbl", ".bib")):
                f = tf.extractfile(member)
                if f:
                    bbl_parts.append(f.read().decode("utf-8", errors="replace"))

    if not tex_files:
        return None, "\n".join(bbl_parts)

    main_name = None
    for name, content in tex_files.items():
        if "\\begin{document}" in content:
            main_name = name
            break
    if not main_name:
        main_name = max(tex_files.items(), key=lambda kv: len(kv[1]))[0]

    def inline(content: str, depth: int = 0) -> str:
        if depth > 6:
            return content

        def repl(m: re.Match[str]) -> str:
            target = m.group(1).strip()
            for cand in (target, f"{target}.tex"):
                if cand in tex_files:
                    return inline(tex_files[cand], depth + 1)
                for k, v in tex_files.items():
                    if k.endswith("/" + cand) or k == cand:
                        return inline(v, depth + 1)
            return ""

        return re.sub(r"\\(?:input|include)\{([^}]+)\}", repl, content)

    return inline(tex_files[main_name]), "\n".join(bbl_parts)


def _abstract_is_dirty(abstract: str) -> bool:
    """Detect if a cached abstract contains leaked LaTeX headers or expl3 macro vomit."""
    return bool(re.search(r"\\author\{|\\title\{|\\IEEEauthorblock|englishnamesep=|pairsep=|obeypunctuation=", abstract))


def fetch_and_clean_arxiv(
    aid: str,
    client: httpx.Client,
    meta: PaperMeta | None = None,
    prefer_html: bool = True,
) -> CleanedPaper:
    """Fetch an arXiv paper via quality-gated 3-tier cascade: HTML -> LaTeX source -> PDF."""
    if meta is None:
        batch = fetch_arxiv_metadata_batch([aid], client)
        meta = batch.get(aid)
        if meta is None:
            raise FileNotFoundError(f"arXiv paper not found via API: {aid}")

    # Candidates: (score, method_name, body_md, references, extracted_abstract)
    candidates: list[tuple[int, str, str, list[str], str]] = []

    # Tier 1: arXiv HTML (LaTeXML)
    if prefer_html:
        html_resp = _get_with_retry(client, f"https://arxiv.org/html/{aid}", retries=2)
        if html_resp and html_resp.status_code == 200 and "ltx_document" in html_resp.text:
            body_md, refs, ext_abs, err_cnt = clean_arxiv_html(html_resp.text)
            q_score, _issues = score_cleaned_markdown(body_md, refs, ltx_error_count=err_cnt, expect_references=True)
            if body_md:
                candidates.append((q_score, "arxiv_html", body_md, refs, ext_abs))
                if q_score >= 88:
                    meta.extraction_method = "arxiv_html"
                    if ext_abs and (not meta.abstract or _abstract_is_dirty(meta.abstract)):
                        meta.abstract = ext_abs
                    return assemble_cleaned_paper(meta, body_md, refs)

    # Tier 2: arXiv LaTeX source (with brace-aware parser + real Markdown tables + .bbl refs)
    src_resp = _get_with_retry(client, f"https://arxiv.org/e-print/{aid}", retries=2)
    if src_resp and src_resp.status_code == 200 and src_resp.content:
        ctype = (src_resp.headers.get("content-type") or "").lower()
        if "pdf" not in ctype:
            tex, bbl = _extract_tex_and_bbl_from_tar(src_resp.content)
            if tex:
                body_md, refs, ext_abs = clean_latex_source(tex, bbl_text=bbl)
                q_score, _issues = score_cleaned_markdown(body_md, refs, expect_references=False)
                if body_md:
                    candidates.append((q_score, "arxiv_latex", body_md, refs, ext_abs))
                    if q_score >= 90:
                        if not refs:
                            for c in candidates:
                                if c[3]:
                                    refs = c[3]
                                    break
                        meta.extraction_method = "arxiv_latex"
                        if ext_abs and (not meta.abstract or _abstract_is_dirty(meta.abstract)):
                            meta.abstract = ext_abs
                        return assemble_cleaned_paper(meta, body_md, refs)

    # Tier 3: arXiv PDF (pymupdf4llm)
    pdf_resp = _get_with_retry(client, f"https://arxiv.org/pdf/{aid}.pdf", retries=2)
    if pdf_resp and pdf_resp.status_code == 200 and pdf_resp.content[:4] == b"%PDF":
        body_md, refs, ext_abs = clean_pdf_bytes(pdf_resp.content)
        q_score, _issues = score_cleaned_markdown(body_md, refs, expect_references=False)
        if body_md:
            # PDF text has no LaTeX math or Markdown tables, so the content detectors find nothing to flag
            # and it scores deceptively high; penalize it so HTML/LaTeX win unless they are clearly broken.
            candidates.append((max(0, q_score - PDF_TIER_PENALTY), "pdf", body_md, refs, ext_abs))

    if candidates:
        candidates.sort(key=lambda c: (c[0], len(c[2])), reverse=True)
        _, best_method, best_body, best_refs, best_abs = candidates[0]
        # Borrow references from another tier if the winning tier lacked refs (e.g. .bbl absent)
        if not best_refs:
            for c in candidates:
                if c[3]:
                    best_refs = c[3]
                    break
        meta.extraction_method = best_method
        if best_abs and (not meta.abstract or _abstract_is_dirty(meta.abstract)):
            meta.abstract = best_abs
        return assemble_cleaned_paper(meta, best_body, best_refs)

    meta.extraction_method = "metadata_only"
    return assemble_cleaned_paper(meta, "", [])


def fetch_and_clean_openreview(oid: str, client: httpx.Client) -> CleanedPaper:
    """Fetch metadata and PDF from OpenReview API v2 (with v1 fallback)."""
    note = None
    for base in ("https://api2.openreview.net/notes", "https://api.openreview.net/notes"):
        resp = _get_with_retry(client, f"{base}?id={oid}", retries=2)
        if resp and resp.status_code == 200:
            data = resp.json()
            notes = data.get("notes") or []
            if notes:
                note = notes[0]
                break

    if not note:
        raise FileNotFoundError(f"OpenReview forum not found or gated: {oid}")

    content = note.get("content") or {}

    def unwrap(val: object) -> object:
        if isinstance(val, dict) and "value" in val:
            return val["value"]
        return val

    title = str(unwrap(content.get("title")) or f"OpenReview {oid}").strip()
    authors_raw = unwrap(content.get("authors")) or []
    authors = [str(a).strip() for a in authors_raw] if isinstance(authors_raw, list) else []
    abstract = str(unwrap(content.get("abstract")) or "").strip()
    venue = str(unwrap(content.get("venue")) or "").strip()
    pdate = note.get("pdate") or note.get("cdate")
    published = ""
    if isinstance(pdate, (int, float)) and pdate > 0:
        import datetime

        published = datetime.datetime.fromtimestamp(pdate / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m-%d")

    pdf_url = f"https://openreview.net/pdf?id={oid}"
    meta = PaperMeta(
        paper_id=f"openreview-{oid}",
        title=title,
        authors=authors,
        published=published,
        venue=venue,
        abstract=abstract,
        url=f"https://openreview.net/forum?id={oid}",
        pdf_url=pdf_url,
        source_type="openreview",
        code_urls=extract_code_urls(abstract, str(unwrap(content.get("code")) or "")),
    )

    body_md = ""
    references: list[str] = []
    pdf_resp = _get_with_retry(client, pdf_url, retries=2)
    if pdf_resp and pdf_resp.status_code == 200 and pdf_resp.content[:4] == b"%PDF":
        body_md, references, extracted_abs = clean_pdf_bytes(pdf_resp.content)
        meta.extraction_method = "pdf"
        if not meta.abstract and extracted_abs:
            meta.abstract = extracted_abs
    else:
        meta.extraction_method = "metadata_only"

    return assemble_cleaned_paper(meta, body_md, references)


def read_local_document(data: bytes) -> tuple[str, str]:
    """(Markdown, extraction method) of an ordinary document or a scan; an unreadable one is an error, not an empty entry."""
    return document_body(read_document(data))


def document_body(text: DocumentText) -> tuple[str, str]:
    if len(text.empty_pages) == text.pages:
        raise ValueError("No text found, even by OCR: is the scan blank, handwritten or too blurred?")
    body = text.markdown
    if note := ocr_note(text):
        first, _, rest = body.partition("\n\n")
        body = f"{first}\n\n> {note}\n\n{rest}"
    return body, "ocr" if text.ocr_pages else "document"


def keep_document(doc_id: str, name: str, data: bytes) -> tuple[str, str]:
    from research_kb import docstore

    docstore.add(doc_id, name, data)
    try:
        body = document_body(docstore.read(doc_id))
    except Exception as exc:
        docstore.set_state(doc_id, status="error", error=str(exc))
        raise
    docstore.set_state(doc_id, status="ready", error="", dirty=False)
    return body


def is_document(path: Path, data: bytes, kind: str = "auto") -> bool:
    """Whether to keep every line (contract, manual, scan) instead of cleaning as a scientific paper."""
    if path.suffix.lower() in IMAGE_SUFFIXES or kind == "document":
        return True
    return kind == "auto" and not looks_like_paper(data)


def clean_local_pdf(path: Path, paper_id: str | None = None, title: str | None = None, kind: str = "auto", keep: bool = False) -> CleanedPaper:
    """Ingest and clean a local PDF file into the standard CleanedPaper representation.

    keep: a document is copied to documents/, where a person can correct it in the dashboard.
    """
    resolved = resolve_source(str(path))
    pdf_bytes = path.read_bytes()
    if is_document(path, pdf_bytes, kind):
        body_md, method = keep_document(resolved.canonical_id, path.name, pdf_bytes) if keep else read_local_document(pdf_bytes)
        meta = PaperMeta(
            paper_id=paper_id or resolved.canonical_id,
            title=title or path.stem.replace("_", " "),
            url=resolved.url,
            pdf_url=resolved.url,
            source_type="local_pdf",
            extraction_method=method,
        )
        return assemble_cleaned_paper(meta, body_md, [])
    body_md, references, extracted_abs = clean_pdf_bytes(pdf_bytes)

    import pymupdf

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        pdf_meta = doc.metadata or {}
    finally:
        doc.close()

    final_title = title or (pdf_meta.get("title") or "").strip() or path.stem.replace("_", " ").replace("-", " ").title()
    author_str = (pdf_meta.get("author") or "").strip()
    authors = [a.strip() for a in re.split(r"[,;]", author_str) if a.strip()] if author_str else []

    meta = PaperMeta(
        paper_id=paper_id or resolved.canonical_id,
        title=final_title,
        authors=authors,
        abstract=extracted_abs,
        url=resolved.url,
        pdf_url=resolved.url,
        source_type="local_pdf",
        extraction_method="pdf",
    )
    return assemble_cleaned_paper(meta, body_md, references)


def fetch_paper(
    source: str,
    client: httpx.Client | None = None,
    prefetched_meta: PaperMeta | None = None,
    kind: str = "auto",
) -> CleanedPaper:
    """Universal paper fetcher accepting arXiv ID/URL, HF Papers URL, OpenReview URL, or local PDF."""
    resolved = resolve_source(source)
    if resolved.source_type == "local_pdf" and resolved.local_path:
        cleaned = clean_local_pdf(resolved.local_path, kind=kind, keep=True)
        if prefetched_meta is None:
            return cleaned
        # A PDF downloaded by hand (e.g. from a bot-protected site) with metadata known from its source
        meta = replace(prefetched_meta, extraction_method=cleaned.meta.extraction_method, abstract=prefetched_meta.abstract or cleaned.meta.abstract)
        return assemble_cleaned_paper(meta, cleaned.body_markdown, cleaned.references)

    owns_client = client is None
    cli = client or make_http_client()
    try:
        if resolved.source_type == "arxiv":
            return fetch_and_clean_arxiv(resolved.raw_id, cli, meta=prefetched_meta)
        if resolved.source_type == "openreview":
            return fetch_and_clean_openreview(resolved.raw_id, cli)
        raise ValueError(f"Unsupported source type: {resolved.source_type}")
    finally:
        if owns_client:
            cli.close()
