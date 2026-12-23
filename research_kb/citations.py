"""Verified BibTeX / IEEE / GOST citation formatting and local internal citation graph.

Zero network calls: formats citations directly from SQLite metadata (`papers` table)
and links internal citations deterministically by scanning `refs/*.json`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from research_kb.config import REFS_DIR

_ARXIV_ID_RE = re.compile(r"\b(\d{4}\.\d{4,5})(?:v\d+)?\b")
_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s,;)\]>\"']+)", re.IGNORECASE)
_STOPWORDS = {"a", "an", "the", "on", "of", "for", "in", "to", "with", "via", "towards", "toward", "from", "and"}
_CONF_HINTS = (
    "neurips", "icml", "iclr", "cvpr", "iccv", "eccv", "acl", "emnlp", "naacl",
    "kdd", "www", "wsdm", "sigir", "sigmod", "vldb", "sosp", "osdi", "nsdi",
    "asplos", "mlsys", "bigdata", "icassp", "interspeech", "aaai", "ijcai",
    "conference", "symposium", "proceedings", "workshop",
)
_JOURNAL_HINTS = ("journal", "transactions", "trans.", "access", "nature", "science", "review", "vol.", "letters")


def _latex_escape(text: str) -> str:
    s = str(text or "").strip()
    for ch, rep in (("&", r"\&"), ("%", r"\%"), ("#", r"\#"), ("_", r"\_")):
        s = re.sub(rf"(?<!\\){re.escape(ch)}", lambda _m, r=rep: r, s)
    return s


def _year_of(row: dict[str, Any]) -> str:
    pub = str(row.get("published") or "")
    m = re.search(r"\b((?:19|20)\d{2})\b", pub)
    if m:
        return m.group(1)
    pid = str(row.get("paper_id") or row.get("id") or "")
    m2 = re.match(r"^(\d{2})(\d{2})\.\d{4,5}$", pid)
    if m2:
        return f"20{m2.group(1)}"
    return "n.d."


def _authors_list(row: dict[str, Any]) -> list[str]:
    raw = row.get("authors")
    if isinstance(raw, list):
        return [str(a).strip() for a in raw if str(a).strip()]
    aj = row.get("authors_json")
    if isinstance(aj, str) and aj.strip():
        try:
            parsed = json.loads(aj)
            if isinstance(parsed, list):
                return [str(a).strip() for a in parsed if str(a).strip()]
        except json.JSONDecodeError:
            pass
    return []


def _extract_doi(row: dict[str, Any]) -> str:
    url = str(row.get("url") or "")
    m = _DOI_RE.search(url)
    if m:
        return m.group(1).rstrip(".")
    pid = str(row.get("paper_id") or row.get("id") or "")
    if pid.startswith("doi-"):
        # Best-effort reconstruction only when URL had no DOI
        return ""
    return ""


def make_citekey(row: dict[str, Any]) -> str:
    """Deterministic ASCII BibTeX citation key (e.g. `zhang2026minimax`)."""
    authors = _authors_list(row)
    year = _year_of(row)
    if year == "n.d.":
        year = ""
    if authors:
        first = authors[0]
        surname = first.split(",")[0].strip() if "," in first else first.split()[-1].strip()
        surname = re.sub(r"[^a-z0-9]", "", surname.lower())
    else:
        pid = str(row.get("paper_id") or row.get("id") or "paper")
        surname = re.sub(r"[^a-z0-9]", "", pid.lower())[:14]

    title_words = re.findall(r"[A-Za-z0-9]+", str(row.get("title") or "").lower())
    keyword = next((w for w in title_words if w not in _STOPWORDS and len(w) >= 3), title_words[0] if title_words else "ref")
    key = f"{surname or 'ref'}{year}{keyword}"
    return re.sub(r"[^a-z0-9_]", "", key) or "ref"


def _protect_title_case(title: str) -> str:
    """Wrap uppercase acronyms/camelCase tokens in `{...}` so BibTeX preserves capitalization."""
    escaped = _latex_escape(title)
    return re.sub(r"\b([A-Za-z0-9]*[A-Z][A-Za-z0-9-]*[A-Z0-9][A-Za-z0-9-]*)\b", r"{\1}", escaped)


def format_bibtex(row: dict[str, Any], citekey: str | None = None) -> str:
    """Format a paper/book row into a verified BibTeX entry."""
    pid = str(row.get("paper_id") or row.get("id") or "")
    title = str(row.get("title") or pid).strip()
    authors = _authors_list(row)
    year = _year_of(row)
    venue = str(row.get("venue") or "").strip()
    url = str(row.get("url") or "").strip()
    src_type = str(row.get("source_type") or "").strip().lower()
    ext_method = str(row.get("extraction_method") or row.get("source") or "").strip().lower()
    doi = _extract_doi(row)
    is_arxiv = bool(re.match(r"^\d{4}\.\d{4,5}$", pid))

    venue_low = venue.lower()
    if ext_method == "book_markdown" or src_type == "book":
        entry_type = "incollection" if venue and venue.lower() != title.lower() else "book"
    elif venue and any(h in venue_low for h in _JOURNAL_HINTS):
        entry_type = "article"
    elif venue and any(h in venue_low for h in _CONF_HINTS):
        entry_type = "inproceedings"
    elif venue and not is_arxiv:
        entry_type = "inproceedings"
    else:
        entry_type = "misc"

    key = citekey or make_citekey(row)
    fields: list[tuple[str, str]] = [("title", f"{{{_protect_title_case(title)}}}")]
    if authors:
        fields.append(("author", "{" + " and ".join(_latex_escape(a) for a in authors) + "}"))
    if year != "n.d.":
        fields.append(("year", f"{{{year}}}"))

    if entry_type == "article":
        fields.append(("journal", f"{{{_latex_escape(venue)}}}"))
    elif entry_type in ("inproceedings", "incollection"):
        fields.append(("booktitle", f"{{{_latex_escape(venue)}}}"))
    elif venue:
        fields.append(("howpublished", f"{{{_latex_escape(venue)}}}"))

    if is_arxiv:
        fields.append(("eprint", f"{{{pid}}}"))
        fields.append(("archivePrefix", "{arXiv}"))
        cats = row.get("arxiv_categories") or []
        if isinstance(row.get("arxiv_categories_json"), str):
            try:
                cats = json.loads(row["arxiv_categories_json"] or "[]")
            except json.JSONDecodeError:
                cats = []
        if cats:
            fields.append(("primaryClass", f"{{{_latex_escape(cats[0])}}}"))

    if doi:
        fields.append(("doi", f"{{{doi}}}"))
    if url:
        fields.append(("url", f"{{{url}}}"))

    body = ",\n".join(f"  {k:<13} = {v}" for k, v in fields)
    return f"@{entry_type}{{{key},\n{body}\n}}"


def _short_author_ieee(name: str) -> str:
    parts = name.replace(",", " ").split()
    if len(parts) <= 1:
        return name
    initials = " ".join(f"{p[0]}." for p in parts[:-1] if p)
    return f"{initials} {parts[-1]}"


def format_ieee(row: dict[str, Any]) -> str:
    """Format a paper row in IEEE reference style."""
    pid = str(row.get("paper_id") or row.get("id") or "")
    title = str(row.get("title") or pid).strip()
    authors = _authors_list(row)
    year = _year_of(row)
    venue = str(row.get("venue") or "").strip()
    url = str(row.get("url") or "").strip()
    is_arxiv = bool(re.match(r"^\d{4}\.\d{4,5}$", pid))

    if len(authors) > 6:
        auth_str = f"{_short_author_ieee(authors[0])} et al."
    elif len(authors) > 1:
        auth_str = ", ".join(_short_author_ieee(a) for a in authors[:-1]) + f", and {_short_author_ieee(authors[-1])}"
    elif authors:
        auth_str = _short_author_ieee(authors[0])
    else:
        auth_str = "Unknown Author"

    where = venue or (f"arXiv preprint arXiv:{pid}" if is_arxiv else "")
    parts = [f'{auth_str}, "{title},"']
    if where:
        parts.append(f"{where},")
    parts.append(f"{year}.")
    if url:
        parts.append(f"[Online]. Available: {url}")
    return " ".join(parts)


def format_gost(row: dict[str, Any]) -> str:
    """Format a paper row in GOST R 7.0.5 / 7.0.100 style (for CIS/Kazakh/Russian theses)."""
    pid = str(row.get("paper_id") or row.get("id") or "")
    title = str(row.get("title") or pid).strip()
    authors = _authors_list(row)
    year = _year_of(row)
    venue = str(row.get("venue") or "").strip()
    url = str(row.get("url") or "").strip()
    is_arxiv = bool(re.match(r"^\d{4}\.\d{4,5}$", pid))

    def _gost_name(n: str) -> str:
        parts = n.replace(",", " ").split()
        if len(parts) <= 1:
            return n
        inits = " ".join(f"{p[0]}." for p in parts[:-1] if p)
        return f"{parts[-1]} {inits}"

    if len(authors) > 3:
        auth_str = f"{_gost_name(authors[0])} [et al.]"
    elif authors:
        auth_str = ", ".join(_gost_name(a) for a in authors)
    else:
        auth_str = ""

    where = venue or (f"arXiv:{pid}" if is_arxiv else "Preprint")
    head = f"{auth_str} {title}" if auth_str else title
    out = f"{head} // {where}. — {year}."
    if url:
        out += f" — URL: {url}"
    return out


def format_citations(rows: list[dict[str, Any]], style: str = "bibtex") -> str:
    """Format multiple paper rows with deduplicated BibTeX keys when style='bibtex'."""
    st = (style or "bibtex").strip().lower()
    if st not in ("bibtex", "ieee", "gost"):
        raise ValueError(f"Unsupported citation style: {style!r} (expected bibtex, ieee, or gost)")

    if st == "bibtex":
        used: dict[str, int] = {}
        blocks: list[str] = []
        for r in rows:
            base = make_citekey(r)
            cnt = used.get(base, 0)
            used[base] = cnt + 1
            key = base if cnt == 0 else f"{base}{chr(ord('a') + min(cnt - 1, 25))}"
            blocks.append(format_bibtex(r, citekey=key))
        return "\n\n".join(blocks)

    if st == "ieee":
        return "\n".join(f"[{i}] {format_ieee(r)}" for i, r in enumerate(rows, 1))

    return "\n".join(f"{i}. {format_gost(r)}" for i, r in enumerate(rows, 1))


# ---------------------------------------------------------------------------
# Internal Citation Graph Builder (refs/*.json -> library edges)
# ---------------------------------------------------------------------------

def _norm_title_for_match(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def build_citation_edges(
    papers_rows: list[dict[str, Any]],
    refs_dir: Path = REFS_DIR,
) -> list[tuple[str, str, str]]:
    """Link references in `refs/<id>.json` to papers present inside the library.

    Returns deduplicated `(citing_paper_id, cited_paper_id, match_method)` tuples.
    """
    arxiv_to_pid: dict[str, str] = {}
    doi_to_pid: dict[str, str] = {}
    title_to_pid: dict[str, str] = {}

    for r in papers_rows:
        pid = str(r.get("paper_id") or "")
        if not pid:
            continue
        if _ARXIV_ID_RE.fullmatch(pid):
            arxiv_to_pid[pid] = pid
        doi = _extract_doi(r).lower()
        if doi:
            doi_to_pid[doi] = pid
        # Skip short or book-chapter titles to prevent spurious matches
        if r.get("extraction_method") != "book_markdown":
            nt = _norm_title_for_match(str(r.get("title") or ""))
            if len(nt) >= 28 and len(nt.split()) >= 4:
                title_to_pid[nt] = pid

    edges: dict[tuple[str, str], str] = {}
    title_items = list(title_to_pid.items())

    for r in papers_rows:
        citing = str(r.get("paper_id") or "")
        if not citing:
            continue
        rpath = refs_dir / f"{citing}.json"
        if not rpath.is_file():
            continue
        try:
            refs = json.loads(rpath.read_text(encoding="utf-8")).get("references") or []
        except Exception:
            continue

        for raw_ref in refs:
            ref_str = str(raw_ref or "")
            if not ref_str:
                continue
            # 1. Exact arXiv ID match
            for m in _ARXIV_ID_RE.finditer(ref_str):
                target = arxiv_to_pid.get(m.group(1))
                if target and target != citing:
                    edges.setdefault((citing, target), "arxiv_id")
            # 2. Exact DOI match
            for m in _DOI_RE.finditer(ref_str):
                target = doi_to_pid.get(m.group(1).rstrip(".").lower())
                if target and target != citing:
                    edges.setdefault((citing, target), "doi")
            # 3. Exact normalized title match
            norm_ref = _norm_title_for_match(ref_str)
            if len(norm_ref) >= 28:
                for nt, target in title_items:
                    if target != citing and nt in norm_ref:
                        edges.setdefault((citing, target), "title")

    return [(src, dst, method) for (src, dst), method in sorted(edges.items())]
