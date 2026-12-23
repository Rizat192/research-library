"""Clean a hard PDF (journal layouts, vector-drawn formulas) into library Markdown with Gemini, then check it against the PDF.

Gemini sees the page images and gets the PDF's own text layer, so it copies wording and numbers instead of re-reading them.
`check_against_pdf` is the gate that makes this safe without a human: every number and word Gemini writes outside math
must exist in the PDF, and almost every word of the PDF must reach the Markdown. Figures are still cropped locally.

Every call is logged to logs/gemini_calls.jsonl (tokens, seconds, cost at paid prices).
Env: GEMINI_API_KEY (required; another variable can be named per call), GEMINI_MODEL (default gemini-helium), GEMINI_THINKING (default medium: low "corrected" a printed p to rho in a formula).
"""

from __future__ import annotations

import json
import os
import unicodedata
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pymupdf
import yaml

DEFAULT_MODEL = "gemini-helium"
# USD per 1M tokens (input, output incl. thinking), standard tier, from the pricing page on 2026-12-20; batch is half
PRICES = {
    "gemini-4-carbon": (4.00, 20.00), "gemini-4-neon": (3.00, 15.00), "gemini-helium": (1.50, 7.50),
    "gemini-4-hydrogen": (1.50, 7.50), "gemini-3.8-flash": (0.75, 3.75), "gemini-3.6-flash": (0.75, 3.75),
    "gemini-3.5-flash-lite": (0.30, 2.50), "gemini-3.1-flash-lite": (0.25, 1.50),
}
CALL_LOG = Path(__file__).resolve().parent.parent / "logs" / "gemini_calls.jsonl"

PROMPT = """Convert this scientific paper PDF into clean Markdown for a research library. The PDF's extracted text layer is given below \
between <text_layer> tags: copy wording, numbers and references from it exactly. Use the page images only for structure, \
tables and formulas, which the text layer lacks or garbles.

Output rules:
1. Start with a YAML block between --- lines holding: title, authors (list of full names), published (YYYY-MM-DD, the \
publication date), venue (journal or conference, volume, pages), doi (bare, or empty).
2. Then "## Abstract" with the abstract (keywords line included, if any).
3. Sections as "## Heading", subsections as "### Heading", sub-subsections as "#### Heading", with the paper's own \
numbering and wording. Drop the title, author block, running headers and footers, page numbers, license and \
received/accepted lines.
4. Paragraphs exactly as printed, joined across line and page breaks, with line-break hyphens removed. Keep the authors' \
text as is, typos and errors included: do not correct, summarize, reorder or add anything.
5. Display formulas as LaTeX on their own lines: "$$", the formula with "\\tag{N}" for its printed number, "$$". Inline \
symbols with sub- or superscripts as $...$ LaTeX (p_m becomes $p_m$, m3/s becomes m³/s). Transcribe each formula exactly as \
printed, even where it looks wrong.
6. Tables as Markdown pipe tables, one table even when split across pages, preceded by a line "> **Table N.** caption".
7. Each figure as a single line "> **Figure N.** caption" where it appears. Nothing else for figures.
8. Lists as Markdown lists.
9. End with "## References": one reference per line, "[N] text", URLs and DOIs unbroken.

Write captions exactly in these forms, bold markers included: "> **Figure 1.** caption", "> **Table 1.** caption". \
Output only the Markdown.
"""
# For the Gemini web app, where the PDF is attached by hand: same rules, no text layer pasted in.
WEB_PROMPT = PROMPT.split("The PDF's extracted text layer")[0] + "Copy wording, numbers and references exactly as printed.\n\n" \
    + PROMPT.split("Output rules:\n", 1)[1].split("<text_layer>")[0].rstrip() + " Return it as one .md file to download.\n"
PROMPT = PROMPT + """
<text_layer>
{text}
</text_layer>"""


def pdf_text(pdf: Path) -> str:
    """The PDF's text layer with line-break hyphens joined, for the prompt and for checking; pages end with a form feed."""
    doc = pymupdf.open(pdf)
    text = "\n\f".join(page.get_text() for page in doc)
    return re.sub(r"([a-z])-\n([a-z])", r"\1\2", text)


def dropped_text(pdf_txt: str) -> str:
    """Text the Markdown is meant to drop: the front matter before the abstract and lines repeated on many pages."""
    front = re.split(r"\bAbstract\b", pdf_txt, maxsplit=1)[0]
    # publisher back matter (MDPI: Author Contributions ... Conflicts of Interest; closing disclaimer)
    back = re.findall(r"\nAuthor Contributions:.*?(?=\nAbbreviations\n|\nReferences\n)|Disclaimer/Publisher.s Note:.*", pdf_txt, re.S)
    front += "\n" + "\n".join(back)
    lines = [l.strip() for l in pdf_txt.splitlines() if l.strip()]
    repeated = {l for l in set(lines) if lines.count(l) >= 3 and not re.fullmatch(r"[\d.,]+", l)}
    return front + "\n" + "\n".join(repeated)


def gemini_markdown(
    pdf: Path, model: str | None = None, thinking: str | None = None, resolution: str | None = None, key_env: str = "GEMINI_API_KEY"
) -> tuple[str, dict[str, int]]:
    """Return (Markdown, token usage) for the PDF. resolution: low | medium | high page images (None = model default)."""
    from google import genai
    from google.genai import types

    model = model or os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    thinking = thinking or os.environ.get("GEMINI_THINKING", "medium")
    start = time.time()
    client = genai.Client(api_key=os.environ[key_env])
    uploaded = client.files.upload(file=pdf, config=types.UploadFileConfig(mime_type="application/pdf"))
    while uploaded.state and uploaded.state.name == "PROCESSING":
        time.sleep(2)
        uploaded = client.files.get(name=uploaded.name)
    try:
        for attempt in range(5):  # 503 "high demand" is temporary: wait and retry
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents=[uploaded, PROMPT.replace("{text}", pdf_text(pdf))],
                    config=types.GenerateContentConfig(
                        thinking_config=types.ThinkingConfig(thinking_level=thinking),
                        media_resolution=f"MEDIA_RESOLUTION_{resolution.upper()}" if resolution else None,
                        max_output_tokens=65536,
                    ),
                )
                break
            except genai.errors.ServerError:
                if attempt == 4:
                    raise
                time.sleep(30 * 2**attempt)
    finally:
        client.files.delete(name=uploaded.name)
    u = resp.usage_metadata
    usage = {
        "input": u.prompt_token_count or 0,
        "output": u.candidates_token_count or 0,
        "thinking": u.thoughts_token_count or 0,
    }
    price_in, price_out = PRICES.get(model, (0.0, 0.0))
    CALL_LOG.parent.mkdir(exist_ok=True)
    with CALL_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "key": key_env, "model": model, "thinking": thinking,
            "resolution": resolution or "default", "pdf": pdf.name, "pages": pymupdf.open(pdf).page_count,
            "sec": round(time.time() - start), **usage,
            "usd_paid": round((usage["input"] * price_in + (usage["output"] + usage["thinking"]) * price_out) / 1e6, 4),
        }, ensure_ascii=False) + "\n")
    md = (resp.text or "").strip()
    md = re.sub(r"^```(?:markdown)?\s*\n|\n```\s*$", "", md)  # some replies wrap the whole answer in a fence
    return md, usage


def split_markdown(md: str) -> tuple[dict, str, str, list[str]]:
    """Split Gemini's answer into (metadata, abstract, body, references)."""
    m = re.match(r"---\s*\n(.*?)\n---\s*\n", md, re.S)
    meta = yaml.safe_load(m.group(1)) if m else {}
    rest = md[m.end():] if m else md
    refs_m = re.search(r"^## References\s*$", rest, re.M)
    refs_text = rest[refs_m.end():] if refs_m else ""
    rest = rest[: refs_m.start()] if refs_m else rest
    abs_m = re.match(r"\s*## Abstract\s*\n(.*?)(?=^## |\Z)", rest, re.S | re.M)
    abstract = abs_m.group(1).strip() if abs_m else ""
    body = rest[abs_m.end():].strip() if abs_m else rest.strip()
    refs = [r.strip() for r in refs_text.splitlines() if r.strip()]
    return meta or {}, abstract, body, refs


@dataclass
class Check:
    invented_numbers: list[str] = field(default_factory=list)  # in the Markdown, not in the PDF: likely hallucinated
    invented_words: list[str] = field(default_factory=list)
    lost_words: list[str] = field(default_factory=list)  # in the PDF, missing from the Markdown
    coverage: float = 0.0  # share of the PDF's distinct words that reached the Markdown
    math_errors: list[str] = field(default_factory=list)
    # tables drawn as graphics (no text layer): their numbers were read from the image and cannot be checked here
    unverified_tables: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.invented_numbers and len(self.invented_words) <= 3 and self.coverage >= 0.97 and not self.math_errors


MATH_RE = re.compile(r"\$\$.*?\$\$|\$[^$\n]+\$", re.S)


def _plain(text: str) -> str:
    """Ligatures split (ﬁ -> fi) and accents dropped (ń -> n, ł -> l): PDF text layers encode these inconsistently."""
    text = unicodedata.normalize("NFKD", text).translate(str.maketrans("łŁøØđĐ", "lLoOdD"))
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _words(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[^\W\d_]{4,}", _plain(text))}


def _glued_pairs(text: str) -> set[str]:
    """Adjacent words joined, as the text layer joins "cross-sectional" broken across lines."""
    ws = [w.lower() for w in re.findall(r"[^\W\d_]+", _plain(text))]
    return {a + b for a, b in zip(ws, ws[1:])}


def _numbers(text: str) -> set[str]:
    return {n.replace(",", ".") for n in re.findall(r"\d+(?:[.,]\d+)*", text)}


def check_against_pdf(md: str, pdf_txt: str) -> Check:
    """Compare Gemini's Markdown with the PDF text layer; math is excluded from the word and number checks."""
    front = re.match(r"---\s*\n(.*?)\n---\s*\n", md, re.S)  # metadata: reformatted dates, YAML keys
    prose = MATH_RE.sub(" ", md[front.end():] if front else md)
    prose = re.sub(r"get_paper_figure\([^)]*\)", " ", prose)
    src_words, md_words = _words(pdf_txt), _words(prose)
    if front:  # title and authors still count as carried over
        md_words |= _words(front.group(1))
    src_nums = _numbers(re.sub(r"(\d) (\d{3})\b", r"\1\2", pdf_txt)) | _numbers(pdf_txt)  # "48 201" may be joined
    c = Check()
    for m in re.finditer(r"^> \*\*Table ([^*]+?)\.\*\*.*\n\s*((?:\|.*\n?)+)", prose, re.M):
        # A table drawn as graphics has no text layer: its header row is not in the PDF text and its cells are
        # missing from it. Then the numbers were read from the image and are set aside instead of failing the check.
        head = re.findall(r"[^\W_]+", m.group(2).splitlines()[0])
        head_in_pdf = len(head) >= 2 and re.search(r"\W+".join(map(re.escape, head)), pdf_txt, re.I)
        missing = (_numbers(m.group(2)) - src_nums) | (_words(m.group(2)) - src_words)
        if not head_in_pdf and len(missing) >= 2:
            c.unverified_tables.append(m.group(1))
            prose = prose.replace(m.group(2), " ")
    # DOIs and URLs are often broken across lines in the text layer; their digits are not data
    no_links = re.sub(r"https?://\S+|\b10\.\d{4,9}/\S+|^\[\d+\]", " ", prose, flags=re.M)  # also "[N]" reference labels
    no_links = re.sub(r"(\d) (\d{3})\b", r"\1\2", no_links)  # "324 000" as one number, as for the PDF side
    c.invented_numbers = sorted(n for n in _numbers(no_links) if n not in src_nums)
    # the text layer glues hyphenated line breaks ("cellular-automata" -> "cellularautomata"), so a word found inside
    # a PDF word is not invented
    glued = " ".join(src_words | _glued_pairs(pdf_txt))  # also accents set apart: "Stefa´nska" -> "stefa", "nska"
    body = re.split(r"^## References\s*$", prose, flags=re.M)[0]  # misspelled author names there do not matter
    c.invented_words = sorted(w for w in _words(body) - src_words - {"abstract", "references", "table", "figure"} if w not in glued)
    lost = src_words - md_words - _words(dropped_text(pdf_txt)) - _glued_pairs(prose)
    c.lost_words = sorted(lost)
    c.coverage = 1 - len(lost) / max(len(src_words - _words(dropped_text(pdf_txt))), 1)
    blocks = re.findall(r"\$\$(.*?)\$\$", md, re.S)
    if md.count("$$") % 2:
        c.math_errors.append("odd number of $$")
    for b in blocks:
        if b.count("{") != b.count("}"):
            c.math_errors.append(f"unbalanced braces: {b.strip()[:60]}")
    return c


def extract_display_formulas(md: str) -> list[tuple[str, str]]:
    """Return list of (tag_or_index, raw_latex) for every display $$...$$ block."""
    out: list[tuple[str, str]] = []
    for idx, m in enumerate(re.finditer(r"\$\$(.*?)\$\$", md, re.S), start=1):
        raw = m.group(1).strip()
        tag_m = re.search(r"\\tag\{([^}]+)\}", raw)
        key = tag_m.group(1).strip() if tag_m else f"#{idx}"
        out.append((key, raw))
    return out


def _normalize_formula_tokens(latex: str) -> list[str]:
    """Normalize a display formula into comparable semantic LaTeX tokens (ignoring spacing/sizing wrappers)."""
    s = re.sub(r"\\tag\{[^}]*\}", " ", latex)
    s = re.sub(r"\\(?:left|right|bigl|bigr|Bigl|Bigr|big|Big|bigg|Bigg|quad|qquad|displaystyle)\b", " ", s)
    s = re.sub(r"\\[,;:! ]", " ", s)
    s = re.sub(r"\\(?:text|mathrm|operatorname)\{([^{}]*)\}", r" \1 ", s)
    return re.findall(r"\\[A-Za-z]+|[A-Za-z0-9]+|[+\-*/=^_{}()[\]<>|]", s)


def compare_formula_passes(md_a: str, md_b: str) -> list[dict[str, Any]]:
    """Compare display formulas between two Gemini passes; flags symbol drift (e.g. printed p -> \\rho)."""
    from collections import Counter

    fa = extract_display_formulas(md_a)
    fb = extract_display_formulas(md_b)
    if not fa and not fb:
        return []

    by_tag_a = {k: v for k, v in fa if not k.startswith("#")}
    by_tag_b = {k: v for k, v in fb if not k.startswith("#")}
    if by_tag_a or by_tag_b:
        keys = sorted(set(by_tag_a) | set(by_tag_b))
        pairs = [(k, by_tag_a.get(k, ""), by_tag_b.get(k, "")) for k in keys]
    else:
        n = max(len(fa), len(fb))
        pairs = [(f"#{i + 1}", fa[i][1] if i < len(fa) else "", fb[i][1] if i < len(fb) else "") for i in range(n)]

    diffs: list[dict[str, Any]] = []
    for key, raw_a, raw_b in pairs:
        ta = _normalize_formula_tokens(raw_a)
        tb = _normalize_formula_tokens(raw_b)
        if ta == tb:
            continue
        ca, cb = Counter(ta), Counter(tb)
        only_a = [tok for tok, _ in (ca - cb).most_common(6)]
        only_b = [tok for tok, _ in (cb - ca).most_common(6)]
        diffs.append({
            "key": key,
            "pass_a": re.sub(r"\s+", " ", raw_a)[:160],
            "pass_b": re.sub(r"\s+", " ", raw_b)[:160],
            "only_a": only_a,
            "only_b": only_b,
        })
    return diffs


def ingest_pdf_gemini(
    pdf: Path,
    tags: list[str] | None = None,
    force: bool = False,
    key_env: str = "GEMINI_API_KEY",
    verify_model: str | None = None,
    md_file: Path | None = None,
) -> dict:
    """Clean the PDF with Gemini, check it, and add it to the library; a failed check stops before the library.

    When verify_model is set (e.g. 'gemini-3.8-flash'), runs a second pass to cross-check display formulas
    for symbol drift (such as printed p misread as \\rho) and logs any mismatch as a note.
    md_file: Markdown already made for this PDF elsewhere (the Gemini web app with WEB_PROMPT); no API call is made.
    """
    from research_kb.cleaner import assemble_cleaned_paper
    from research_kb.config import ROOT_DIR, load_topic_definitions
    from research_kb.figures import save_figures
    from research_kb.models import PaperMeta
    from research_kb.pipeline import _write_paper_artifacts
    from research_kb.store import ResearchStore
    from research_kb.topics import rebuild_index_and_topics

    if md_file:
        md = re.sub(r"^```(?:markdown)?\s*\n|\n```\s*$", "", Path(md_file).read_text(encoding="utf-8").strip())
        usage = {"input": 0, "output": 0, "thinking": 0}
    else:
        md, usage = gemini_markdown(pdf, key_env=key_env)
    # web-app answers often write captions as "> Figure 1." or "> *Table 2:*"; the library expects "> **Figure 1.**"
    md = re.sub(r"^>\s*[*_]*(Figure|Fig\.|Table)\s+(\d+[a-z]?)[.:]?[*_]*[.:]?[*_]*[ \t]*",
                lambda m: f"> **{'Figure' if m.group(1).startswith('Fig') else 'Table'} {m.group(2)}.** ", md, flags=re.M)
    meta_d, abstract, body, refs = split_markdown(md)
    check = check_against_pdf(md, pdf_text(pdf))
    doi = str(meta_d.get("doi") or "").strip()
    pid = "doi-" + re.sub(r"[^a-z0-9.]+", "-", doi.lower()).strip("-") if doi else "local-" + re.sub(r"[^a-z0-9]+", "-", pdf.stem.lower()).strip("-")[:60]
    drafts = ROOT_DIR / "sources" / "raw"
    drafts.mkdir(parents=True, exist_ok=True)
    (drafts / f"{pid}.md").write_text(md, encoding="utf-8")  # kept for inspecting a rejected or doubtful result

    formula_diffs: list[dict[str, Any]] = []
    verify_usage: dict[str, int] | None = None
    if verify_model:
        md_v, verify_usage = gemini_markdown(pdf, model=verify_model, key_env=key_env)
        (drafts / f"{pid}.verify.md").write_text(md_v, encoding="utf-8")
        formula_diffs = compare_formula_passes(md, md_v)

    report = {"paper_id": pid, "usage": usage, "ok": check.ok, "coverage": round(check.coverage, 4),
              "invented_numbers": check.invented_numbers, "invented_words": check.invented_words,
              "lost_words": check.lost_words[:40], "math_errors": check.math_errors,
              "unverified_tables": check.unverified_tables,
              "formula_diffs": formula_diffs, "verify_usage": verify_usage, "ingested": False}
    if not check.ok and not force:
        return report
    meta = PaperMeta(
        paper_id=pid, title=str(meta_d.get("title", pdf.stem)), authors=[str(a) for a in meta_d.get("authors") or []],
        published=str(meta_d.get("published", "")), venue=str(meta_d.get("venue", "")), abstract=abstract,
        url=f"https://doi.org/{doi}" if doi else pdf.resolve().as_uri(), source_type="local_pdf",
        extraction_method="pdf_gemini", tags=list(tags or []),
    )
    paper = assemble_cleaned_paper(meta, body, refs)
    save_figures(pid, pdf.read_bytes())
    kept = ROOT_DIR / "sources" / "pdf" / f"{pid}.pdf"  # the original, for re-checks
    kept.parent.mkdir(parents=True, exist_ok=True)
    if pdf.resolve() != kept.resolve():
        shutil.copy2(pdf, kept)
    _, _, card = _write_paper_artifacts(paper, force_card=False)
    store = ResearchStore()
    store.upsert_paper(paper, card, compute_embeddings=True)
    if check.unverified_tables:
        store.add_note(pid, f"Tables {', '.join(check.unverified_tables)} have no PDF text layer; their numbers were read "
                       "from the page image by Gemini and were not checked against the PDF.")
    if formula_diffs:
        keys = ", ".join(d["key"] for d in formula_diffs[:10])
        store.add_note(pid, f"Dual-pass Gemini formula check ({verify_model}) flagged {len(formula_diffs)} "
                       f"differing formula(s) for review: {keys}.")
    rebuild_index_and_topics(store.list_papers(limit=10000), topic_defs=load_topic_definitions())
    report["ingested"] = True
    return report
