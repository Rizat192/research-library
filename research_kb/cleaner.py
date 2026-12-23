"""High-fidelity v2 cleaners turning arXiv HTML, LaTeX source, and PDFs into spotless Markdown.

Core guarantees:
- Exact LaTeX math ($...$ / $$...$$), real Markdown tables, algorithms, and figure captions preserved.
- Zero author lists, emails, affiliation leaks (e.g. ACM obeypunctuation), review line numbers,
  LaTeXML error dumps (.ltx_ERROR / expl3 macro vomit), double bullets, acknowledgments, or checklists.
- Clean section granularity (## and ### only; \\paragraph{} rendered as bold lead-in prose).
- Automated quality scoring (`score_cleaned_markdown`) so the fetcher automatically rejects
  broken/truncated HTML renders and picks the cleanest tier (HTML vs LaTeX vs PDF).
"""

from __future__ import annotations

import re
from typing import Any

import yaml
from bs4 import BeautifulSoup, NavigableString, Tag

from research_kb.models import CleanedPaper, PaperMeta, PaperSection, estimate_tokens

# ---------------------------------------------------------------------------
# Regexes
# ---------------------------------------------------------------------------

CODE_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:github\.com|gitlab\.com|huggingface\.co|bitbucket\.org)/[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)?",
    re.IGNORECASE,
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")

NOISE_SECTION_RE = re.compile(
    r"^(?:(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)\.?\s*)?"
    r"(?:"
    r"acknowledg(?:e)?ments?(?:\s+and\s+disclos[^\n]*)?|"
    r"funding(?:\s+statement)?|"
    r"author\s+contributions?|"
    r"contributions?(?:\s+statement)?|"
    r"competing\s+interests?|"
    r"conflicts?\s+of\s+interest|"
    r"data\s+availability(?:\s+statement)?|"
    r"ethics?(?:\s+statement|\s+considerations?|\s+and\s+broader\s+impact)?|"
    r"ethical\s+considerations?|"
    r"(?:broader\s+|societal\s+)?impact(?:\s+statement)?|"
    r"reproducibility(?:\s+statement|\s+checklist)?|"
    r"(?:neurips|icml|iclr|aaai)?\s*(?:paper\s+)?checklist|"
    r"(?:use\s+of\s+)?llms?(?:\s+usage|\s+disclosure)?|"
    r"disclosure\s+of\s+llm\s+usage"
    r")\s*\.?$",
    re.IGNORECASE,
)
REFERENCES_HEADING_RE = re.compile(
    r"^(?:(?:\d+|[A-Z])\.?\s*)?(?:references|bibliography)\s*\.?$",
    re.IGNORECASE,
)
APPENDIX_HEADING_RE = re.compile(
    r"^(?:appendix|appendices|supplementary(?:\s+material)?|[A-Z](?:\.\d+)*\.?\s+[A-Z])",
    re.IGNORECASE,
)
ROMAN_HEADING_RE = re.compile(r"^[IVX]+\.?\s+[A-Z]")
ARXIV_WATERMARK_RE = re.compile(
    r"arXiv:\d{4}\.\d{4,5}(?:v\d+)?\s+\[[^\]]+\]\s+\d{1,2}\s+\w+\s+\d{4}",
    re.IGNORECASE,
)

# Noise lines that leak from LaTeXML / ACM / IEEE templates
NOISE_LINE_RE = re.compile(
    r"^(?:"
    r"obeypunctuation\s*=\s*true\].*|"
    r"\[\*\]\s*Equal\s+contribution.*|"
    r"\*+\s*Equal\s+contribution.*|"
    r"Corresponding\s+authors?:.*|"
    r"Work\s+done\s+during\s+(?:an?\s+)?internship.*|"
    r"Preprint\.?\s*(?:Under\s+review\.?|Work\s+in\s+progress\.?)?|"
    r"Published\s+as\s+a\s+conference\s+paper\s+at.*|"
    r"Proceedings\s+of\s+the\s+.*|"
    r"Copyright\s+©?\s*\d{4}.*"
    r")$",
    re.IGNORECASE,
)

# Detects LaTeXML expl3 / zref-clever macro dump garbage
EXPL3_VOMIT_RE = re.compile(
    r"(?:englishnamesep=|pairsep=|listsep=|tpairsep=|\\seq_if_in:|\\tl_set:|\\msg_info:)",
    re.IGNORECASE,
)


def extract_code_urls(*texts: str) -> list[str]:
    """Extract unique, cleaned code/dataset/model repository URLs."""
    seen: dict[str, str] = {}
    for text in texts:
        if not text:
            continue
        for match in CODE_URL_RE.findall(text):
            cleaned = match.rstrip(".,;:)]}>'\"")
            lower = cleaned.lower()
            if "/papers/" in lower or lower.endswith(("github.com", "huggingface.co", "gitlab.com")):
                continue
            key = lower.rstrip("/")
            if key not in seen:
                seen[key] = cleaned
    return list(seen.values())[:10]


def _normalize_text_chars(text: str) -> str:
    """Normalize non-breaking spaces, zero-width chars, and stray control characters."""
    text = (
        text.replace("\xa0", " ")
        .replace("\u2009", " ")
        .replace("\u202f", " ")
        .replace("\u200b", "")
        .replace("\ufeff", "")
        .replace("\ufffd", "")
    )
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    return text


def _normalize_whitespace(md: str) -> str:
    """Collapse excessive blank lines, strip template noise lines, and clean spacing."""
    md = _normalize_text_chars(md)
    lines = [line.rstrip() for line in md.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    out: list[str] = []
    blank_run = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            blank_run += 1
            if blank_run <= 2:
                out.append("")
            continue
        if NOISE_LINE_RE.match(stripped):
            continue
        # Fix double bullets like "- • text"
        line = re.sub(r"^(\s*-\s+)[•◦▪▫]+\s+", r"\1", line)
        blank_run = 0
        out.append(line)
    return "\n".join(out).strip()


def _fix_inline_markdown_spacing(text: str) -> str:
    """Fix common inline Markdown spacing glitches without touching math blocks or bold markers."""
    # Un-bold single/two-letter acronym highlights embedded inside words (e.g. **A**ctive -> Active)
    text = re.sub(r"(?<=[A-Za-z])\*\*([A-Za-z]{1,2})\*\*", r"\1", text)
    text = re.sub(r"\*\*([A-Za-z]{1,2})\*\*(?=[a-z])", r"\1", text)
    # Remove only whitespace-only bold/italic spans (must have >=1 space so '**' is never stripped!)
    text = re.sub(r"\*\*\s+\*\*|(?<!\*)\*\s+\*(?!\*)", " ", text)
    # Clean empty parens left by stripped footnotes
    text = re.sub(r"\(\s*\)", "", text)
    return text


# ---------------------------------------------------------------------------
# Quality Scoring (Automatic Multi-Tier Gate)
# ---------------------------------------------------------------------------

_MATH_SPAN_RE = re.compile(r"\$\$.*?\$\$|\$[^$\n]+\$", re.DOTALL)
_LEAKED_MACRO_RE = re.compile(
    r"\\(?:reportnumber|uselogo|comptag|newcommand|renewcommand|def|maketitle|vspace|hspace|label|ref|cite[tp]?|footnote|textbf|emph)\b"
)
_TABLE_CAPTION_RE = re.compile(r"^(?:>\s*)?\*\*Table\s*[\dIVX]+", re.IGNORECASE)
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|[\s\-:|]+\|\s*$")


_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")


def _strip_fenced_code(body_md: str) -> str:
    """Replace fenced code blocks (CommonMark-aware: honors 3+ backticks/tildes and nesting) with blank lines."""
    out: list[str] = []
    in_fence = False
    f_char = ""
    f_len = 0
    for ln in body_md.split("\n"):
        m = _FENCE_OPEN_RE.match(ln)
        if not in_fence:
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                in_fence = True
                f_char = m.group(1)[0]
                f_len = len(m.group(1))
                out.append("")
            else:
                out.append(ln)
        else:
            if m and m.group(1)[0] == f_char and len(m.group(1)) >= f_len and not m.group(2).strip():
                in_fence = False
                f_char = ""
                f_len = 0
            out.append("")
    return "\n".join(out)


def detect_markdown_defects(body_md: str) -> dict[str, int]:
    """Count content defects the extraction can leave behind (lost tables, shifted headers, leaked LaTeX)."""
    no_code = _strip_fenced_code(body_md)
    lines = no_code.split("\n")
    no_math = _INLINE_CODE_RE.sub(" ", _MATH_SPAN_RE.sub(" ", no_code))
    defects: dict[str, int] = {}

    unresolved = no_math.count("??")
    if unresolved >= 3:
        defects["unresolved_refs"] = unresolved
    leaked = len(_LEAKED_MACRO_RE.findall(no_math))
    if leaked:
        defects["leaked_macros"] = leaked

    # Caption immediately followed by prose/heading instead of a table body = table lost in conversion
    lost = 0
    for i, ln in enumerate(lines):
        if _TABLE_CAPTION_RE.match(ln.strip()):
            nxt = next((x for x in lines[i + 1 : i + 6] if x.strip()), "")
            if not nxt.lstrip().startswith("|"):
                lost += 1
    if lost:
        defects["caption_without_table"] = lost

    bad = 0
    i = 0
    while i < len(lines):
        if not lines[i].lstrip().startswith("|"):
            i += 1
            continue
        block = []
        while i < len(lines) and lines[i].lstrip().startswith("|"):
            block.append(lines[i])
            i += 1
        # Only inspect actual Markdown tables (must contain a separator row like | --- |)
        if not any(_TABLE_SEPARATOR_RE.match(r) for r in block):
            continue
        rows = [r for r in block if not _TABLE_SEPARATOR_RE.match(r)]
        # "\|" is a literal pipe inside a cell (e.g. $\|x\|$), not a column border
        widths = {len(re.split(r"(?<!\\)\|", r.strip().strip("|"))) for r in rows}
        # Flattened multi-row header shifted left: second header row (no digits) ends in empty cells
        sub = block[2] if len(block) > 3 and _TABLE_SEPARATOR_RE.match(block[1]) else ""
        sub_cells = re.split(r"(?<!\\)\|", sub.strip().strip("|")) if sub else []
        shifted = (
            len(sub_cells) >= 4
            and not re.search(r"\d", sub)
            and not sub_cells[-1].strip()
            and sub_cells[0].strip() != ""
            and sum(1 for c in sub_cells if c.strip()) >= 2
            # shifted cells form one run from the left; group headers ("A | | B | |") leave gaps
            and "".join("x" if c.strip() else "." for c in sub_cells).rstrip(".").count(".") == 0
        )
        if len(widths) > 1 or shifted:
            bad += 1
    if bad:
        defects["table_shape"] = bad
    return defects


def score_cleaned_markdown(
    body_md: str,
    references: list[str],
    ltx_error_count: int = 0,
    expect_references: bool = True,
) -> tuple[int, list[str]]:
    """Score extracted Markdown quality (0-100) and report specific defect flags.

    Used by fetcher.py to automatically reject broken/truncated HTML renders and
    choose the cleanest extraction tier (HTML vs LaTeX vs PDF).
    """
    score = 100
    issues: list[str] = []

    if not body_md or len(body_md) < 1500:
        return 0, ["too_short"]

    # Severe: LaTeXML expl3/cleveref macro vomit
    expl3_hits = len(EXPL3_VOMIT_RE.findall(body_md))
    if expl3_hits > 0:
        score -= min(60, 25 + expl3_hits * 2)
        issues.append(f"expl3_macro_vomit({expl3_hits})")

    # Severe: Raw unparsed LaTeX table/author/title commands
    raw_tabular = len(re.findall(r"\\begin\{tabular\}|\\toprule|\\midrule|\\bottomrule|\\IEEEauthorblock", body_md))
    if raw_tabular > 0:
        score -= min(55, 20 + raw_tabular * 2)
        issues.append(f"raw_latex_tabular_or_header({raw_tabular})")

    raw_layout = len(re.findall(r"obeypunctuation=|\\linewidth|\\columnwidth|\\textwidth|\\scalebox|\\resizebox", body_md))
    if raw_layout > 0:
        score -= min(30, raw_layout * 3)
        issues.append(f"raw_latex_layout({raw_layout})")

    # Content defects: lost tables matter most (results/hyperparameters live there)
    penalties = {"caption_without_table": (8, 36), "table_shape": (3, 18), "unresolved_refs": (1, 20), "leaked_macros": (2, 12)}
    for name, count in detect_markdown_defects(body_md).items():
        per, cap = penalties[name]
        score -= min(cap, per * count)
        issues.append(f"{name}({count})")

    # Missing bibliography on HTML render often indicates truncated LaTeXML output
    if expect_references and not references:
        score -= 22
        issues.append("missing_references")

    # Many LaTeXML errors indicate degraded HTML rendering
    if ltx_error_count >= 25:
        score -= 25
        issues.append(f"many_ltx_errors({ltx_error_count})")
    elif ltx_error_count >= 10:
        score -= 10
        issues.append(f"some_ltx_errors({ltx_error_count})")

    # Check headings exist (structured paper)
    headings = re.findall(r"^#{2,3}\s+.+$", body_md, flags=re.M)
    if len(headings) < 2:
        score -= 20
        issues.append("few_headings")

    # Unclosed $$ display math delimiters
    if len(re.findall(r"^\$\$\s*$", body_md, flags=re.M)) % 2 != 0:
        score -= 15
        issues.append("unclosed_display_math")

    return max(0, score), issues


# ---------------------------------------------------------------------------
# 1. arXiv HTML (LaTeXML) -> Clean Markdown
# ---------------------------------------------------------------------------

def _cell_span(cell: Tag, kind: str) -> int:
    """colspan/rowspan from the HTML attribute or LaTeXML's ltx_colspan_N / ltx_rowspan_N class."""
    val = str(cell.get(kind, "") or "")
    if not val.isdigit():
        m = re.search(rf"ltx_{kind}_(\d+)", " ".join(cell.get("class") or []))
        val = m.group(1) if m else "1"
    return max(1, min(int(val), 9))


def _is_tabular(el: Tag) -> bool:
    return el.name == "table" or "ltx_tabular" in (el.get("class") or [])


def _table_rows(table: Tag) -> list[tuple[Tag, list[Tag]]]:
    """Rows and cells of a <table> or of LaTeXML's span-based tabular (span.ltx_tr / span.ltx_td)."""
    if table.name == "table":
        return [(tr, tr.find_all(["th", "td"], recursive=False)) for tr in table.find_all("tr")]
    rows = [tr for tr in table.find_all(class_="ltx_tr") if tr.find_parent(class_="ltx_tabular") is table]
    return [
        (tr, [c for c in tr.find_all(recursive=False) if {"ltx_td", "ltx_th"} & set(c.get("class") or [])])
        for tr in rows
    ]


def _html_table_to_markdown(table: Tag) -> str:
    """Convert an HTML table into a clean GitHub-Flavored Markdown table."""
    rows: list[list[str]] = []
    carry: dict[int, int] = {}  # column -> rows still covered by a rowspan cell above
    for _, row_cells in _table_rows(table):
        cells: list[str] = []
        for cell in row_cells:
            while carry.get(len(cells), 0) > 0:
                carry[len(cells)] -= 1
                cells.append("")
            text = _render_inline_html(cell).strip()
            text = _normalize_text_chars(text)
            text = re.sub(r"\s+", " ", text).replace("|", "\\|")
            rowspan = _cell_span(cell, "rowspan")
            for k in range(_cell_span(cell, "colspan")):
                if rowspan > 1:
                    carry[len(cells)] = rowspan - 1
                cells.append(text if k == 0 else "")
        for col in sorted(c for c, left in carry.items() if left > 0 and c >= len(cells)):
            cells.extend([""] * (col - len(cells)))
            carry[col] -= 1
            cells.append("")
        if any(c for c in cells):
            rows.append(cells)

    if not rows:
        return ""
    max_cols = max(len(r) for r in rows)
    norm_rows = [r + [""] * (max_cols - len(r)) for r in rows]

    lines = [
        "| " + " | ".join(norm_rows[0]) + " |",
        "| " + " | ".join(["---"] * max_cols) + " |",
    ]
    for r in norm_rows[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def _wrap_inline_style(inner: str, marker: str) -> str:
    """Wrap inline bold/italic while preserving leading/trailing whitespace OUTSIDE markers."""
    if not inner or not inner.strip():
        return inner
    lead = " " if inner[0].isspace() else ""
    trail = " " if inner[-1].isspace() else ""
    core = inner.strip()
    # Avoid double-wrapping if already wrapped
    if core.startswith(marker) and core.endswith(marker) and len(core) > len(marker) * 2:
        return f"{lead}{core}{trail}"
    return f"{lead}{marker}{core}{marker}{trail}"


def _render_inline_html(node: Tag | NavigableString) -> str:
    """Recursively render inline LaTeXML HTML, preserving exact LaTeX from <math alttext>."""
    if isinstance(node, NavigableString):
        return _normalize_text_chars(str(node))
    if not isinstance(node, Tag):
        return ""

    name = node.name.lower()
    classes = set(node.get("class") or [])

    # Skip decorative, invisible, or LaTeXML error elements
    if name in ("script", "style", "svg", "img", "noscript", "button"):
        return ""
    if classes & {
        "ltx_tag_equation",
        "ltx_page_footer",
        "ltx_page_navbar",
        "ltx_role_email",
        "ltx_ERROR",
        "ltx_note_mark",
    }:
        return ""

    # Skip inline author/equal-contribution footnotes
    if "ltx_note" in classes or "ltx_note_outer" in classes:
        note_txt = node.get_text(" ", strip=True)
        if re.search(r"equal\s+contribution|correspond|@|internship|grant|funded", note_txt, re.I):
            return ""

    # Exact LaTeX math recovery from LaTeXML <math alttext="...">
    if name == "math":
        alt = (node.get("alttext") or "").strip()
        if alt:
            alt = re.sub(r"\s+", " ", alt)
            alt = _strip_command_calls(alt, ("scalebox", "adjustbox"), keep_arg_index=1, num_args=2).strip()
            alt = _strip_command_calls(alt, ("resizebox",), keep_arg_index=2, num_args=3).strip()
            alt = alt.strip("$").strip()
            display = node.get("display") == "block" or "ltx_display" in classes
            return f"\n$$\n{alt}\n$$\n" if display else f"${alt}$"
        text = node.get_text(" ", strip=True)
        return f"${text}$" if text else ""

    if name == "br":
        return "\n"

    if name == "code":
        inner = node.get_text("", strip=True)
        return f"`{inner}`" if inner else ""

    if name == "a":
        inner = "".join(_render_inline_html(c) for c in node.children)
        href = (node.get("href") or "").strip()
        if href.startswith(("http://", "https://")) and inner.strip() and inner.strip() != href:
            lead = " " if inner[:1].isspace() else ""
            trail = " " if inner[-1:].isspace() else ""
            return f"{lead}[{inner.strip()}]({href}){trail}"
        return inner

    inner = "".join(_render_inline_html(c) for c in node.children)

    if name in ("strong", "b") or "ltx_font_bold" in classes:
        return _wrap_inline_style(inner, "**")
    if name in ("em", "i") or "ltx_font_italic" in classes:
        return _wrap_inline_style(inner, "*")
    if name == "sup":
        s = inner.strip()
        return f"^{{{s}}}" if s else ""
    if name == "sub":
        s = inner.strip()
        return f"_{{{s}}}" if s else ""

    return inner


def _clean_heading_text(raw: str) -> str:
    text = _normalize_text_chars(raw)
    text = re.sub(r"\s+", " ", text).strip()
    # Remove stray bold/italic wrapping on headings
    text = re.sub(r"^\*\*(.+)\*\*$", r"\1", text).strip()
    # Collapse duplicate numbering like "1 1 Introduction"
    text = re.sub(r"^(\d+(?:\.\d+)*)\s+\1\b", r"\1", text)
    return text


def clean_arxiv_html(html: str) -> tuple[str, list[str], str, int]:
    """Convert arXiv LaTeXML HTML to (clean_markdown_body, references, extracted_abstract, ltx_error_count)."""
    soup = BeautifulSoup(html, "lxml")

    article_raw = soup.select_one("article.ltx_document") or soup.select_one("div.ltx_page_main") or soup.body or soup
    ltx_error_count = len(article_raw.select(".ltx_ERROR"))

    # Remove non-content chrome & LaTeXML error nodes
    for selector in (
        "script",
        "style",
        "nav",
        "header",
        "footer",
        ".ltx_page_navbar",
        ".ltx_page_footer",
        ".ltx_page_header",
        ".ltx_TOC",
        ".ltx_authors",
        ".ltx_dates",
        ".ltx_role_affiliation",
        ".ltx_role_email",
        ".ltx_role_acknowledgements",
        ".ltx_acknowledgements",
        ".ltx_classification",
        ".ltx_keywords",
        ".package-alerts",
        ".ar5iv-footer",
        ".ltx_ERROR",
        "h1.ltx_title_document",
    ):
        for el in soup.select(selector):
            el.decompose()

    # Extract references cleanly before body walk
    references: list[str] = []
    for bib in soup.select("section.ltx_bibliography, .ltx_bibliography, #bib"):
        for item in bib.select("li.ltx_bibitem, li"):
            ref_text = _normalize_text_chars(re.sub(r"\s+", " ", item.get_text(" ", strip=True))).strip()
            if ref_text and len(ref_text) > 10:
                references.append(ref_text)
        bib.decompose()

    # Extract abstract if present
    abstract_text = ""
    abs_el = soup.select_one("div.ltx_abstract, section.ltx_abstract")
    if abs_el:
        for h in abs_el.select("h6, h2, h3, .ltx_title_abstract"):
            h.decompose()
        abstract_text = _normalize_whitespace(_fix_inline_markdown_spacing(_render_inline_html(abs_el)))
        abs_el.decompose()

    article = soup.select_one("article.ltx_document") or soup.select_one("div.ltx_page_main") or soup.body or soup

    blocks: list[str] = []
    skip_until_level: int | None = None

    def walk(container: Tag) -> None:
        nonlocal skip_until_level
        for child in container.children:
            if not isinstance(child, Tag):
                continue
            name = child.name.lower()
            classes = set(child.get("class") or [])

            if name in ("script", "style", "nav", "header", "footer", "svg"):
                continue

            # LaTeX \paragraph{Title.} -> render as bold lead-in prose, NOT a section heading!
            if "ltx_title_paragraph" in classes or "ltx_title_subparagraph" in classes or name in ("h5", "h6"):
                if skip_until_level is not None:
                    continue
                ptitle = _clean_heading_text(_render_inline_html(child))
                if ptitle and ptitle.lower() != "abstract" and not NOISE_SECTION_RE.match(ptitle):
                    blocks.append(f"**{ptitle}**")
                continue

            # Headings (h1..h4 -> clamped to ##..###; subsubsections stay inside parent or ###)
            if name in ("h1", "h2", "h3", "h4"):
                raw_lvl = int(name[1])
                level = 2 if raw_lvl <= 2 else 3
                heading = _clean_heading_text(_render_inline_html(child))
                if not heading:
                    continue
                if heading.lower() == "abstract":
                    continue
                if skip_until_level is not None and level <= skip_until_level:
                    skip_until_level = None
                if NOISE_SECTION_RE.match(heading) or REFERENCES_HEADING_RE.match(heading):
                    skip_until_level = level
                    continue
                if skip_until_level is None:
                    blocks.append(f"{'#' * level} {heading}")
                continue

            if skip_until_level is not None:
                if name in ("section", "div", "article", "figure"):
                    walk(child)
                continue

            # Display equations
            if "ltx_equation" in classes or "ltx_equationgroup" in classes:
                maths = child.find_all("math")
                eq_parts = []
                for m in maths:
                    alt = (m.get("alttext") or "").strip()
                    if alt:
                        alt = re.sub(r"\s+", " ", alt)
                        alt = _strip_command_calls(alt, ("scalebox", "adjustbox"), keep_arg_index=1, num_args=2).strip()
                        alt = _strip_command_calls(alt, ("resizebox",), keep_arg_index=2, num_args=3).strip()
                        alt = alt.strip("$").strip()
                        if alt:
                            eq_parts.append(alt)
                if eq_parts:
                    blocks.append("$$\n" + "\n".join(eq_parts) + "\n$$")
                continue

            # Figures, Tables, Algorithms
            if name == "figure":
                # Broken LaTeXML markup can nest later sections inside a float; walk it so nothing is cut off
                if child.find(["h2", "h3", "h4"]):
                    walk(child)
                    continue
                caption_el = child.find("figcaption")
                caption = _clean_heading_text(_render_inline_html(caption_el)) if caption_el else ""

                # Algorithm float
                if "ltx_float_algorithm" in classes or "ltx_algorithm" in classes:
                    algo_lines = [
                        _render_inline_html(ln).strip()
                        for ln in child.select(".ltx_listingline, .ltx_p, p")
                        if _render_inline_html(ln).strip()
                    ]
                    if caption:
                        blocks.append(f"**{caption}**")
                    if algo_lines:
                        blocks.append("```text\n" + "\n".join(algo_lines) + "\n```")
                    continue

                # Table inside figure
                # LaTeXML renders \resizebox-ed tabulars as span.ltx_tabular, not <table>; a float may hold several
                tabulars = [
                    t
                    for t in child.find_all(_is_tabular)
                    if not t.find_parent(_is_tabular) and not {"ltx_equation", "ltx_eqn_table"} & set(t.get("class") or [])
                ]
                if tabulars:
                    md_tbl = "\n\n".join(m for m in (_html_table_to_markdown(t) for t in tabulars) if m)
                    if caption:
                        blocks.append(f"**{caption}**")
                    if md_tbl:
                        blocks.append(md_tbl)
                    continue

                # Standard figure -> preserve caption only (no base64/SVG bloat)
                if caption:
                    blocks.append(f"> **{caption}**")
                continue

            if name == "table" or "ltx_tabular" in classes:
                if "ltx_equation" in classes or "ltx_eqn_table" in classes:
                    maths = child.find_all("math")
                    eqs = [(m.get("alttext") or "").strip() for m in maths if (m.get("alttext") or "").strip()]
                    if eqs:
                        blocks.append("$$\n" + "\n".join(eqs) + "\n$$")
                else:
                    md_tbl = _html_table_to_markdown(child)
                    if md_tbl:
                        blocks.append(md_tbl)
                continue

            # Definition lists (<dl><dt><dd>)
            if name == "dl":
                dl_lines: list[str] = []
                cur_dt = ""
                for sub in child.find_all(["dt", "dd"], recursive=False):
                    txt = _fix_inline_markdown_spacing(re.sub(r"\s+", " ", _render_inline_html(sub)).strip())
                    if sub.name == "dt":
                        cur_dt = txt
                    elif sub.name == "dd" and txt:
                        dl_lines.append(f"- **{cur_dt}:** {txt}" if cur_dt else f"- {txt}")
                        cur_dt = ""
                if dl_lines:
                    blocks.append("\n".join(dl_lines))
                continue

            # Lists
            if name in ("ul", "ol"):
                list_lines: list[str] = []
                for idx, li in enumerate(child.find_all("li", recursive=False), start=1):
                    item_txt = _fix_inline_markdown_spacing(re.sub(r"\s+", " ", _render_inline_html(li)).strip())
                    item_txt = re.sub(r"^[•◦▪▫–—\-]+\s+", "", item_txt)
                    if item_txt:
                        prefix = f"{idx}." if name == "ol" else "-"
                        list_lines.append(f"{prefix} {item_txt}")
                if list_lines:
                    blocks.append("\n".join(list_lines))
                continue

            # Code / listing blocks
            if name == "pre" or "ltx_listing" in classes:
                code_txt = _normalize_text_chars(child.get_text("\n", strip=False)).strip()
                if code_txt:
                    blocks.append(f"```text\n{code_txt}\n```")
                continue

            # Paragraphs
            if name == "p":
                txt = re.sub(r"[ \t]+", " ", _render_inline_html(child)).strip()
                txt = _fix_inline_markdown_spacing(EMAIL_RE.sub("", txt)).strip()
                if txt and len(txt) > 1 and not NOISE_LINE_RE.match(txt):
                    blocks.append(txt)
                continue

            # Theorem / Proof / Lemma / Definition blocks
            if "ltx_theorem" in classes or "ltx_proof" in classes:
                title_el = child.find(["h6", "span"], class_=re.compile(r"ltx_title_theorem|ltx_title_proof"))
                title_txt = _clean_heading_text(_render_inline_html(title_el)) if title_el else ""
                if title_el:
                    title_el.decompose()
                body_txt = _fix_inline_markdown_spacing(re.sub(r"[ \t]+", " ", _render_inline_html(child)).strip())
                if title_txt and body_txt:
                    blocks.append(f"**{title_txt}** {body_txt}")
                elif body_txt:
                    blocks.append(body_txt)
                continue

            # Recurse into structural wrappers
            if name in ("section", "div", "article", "main", "blockquote"):
                walk(child)

    walk(article)
    body_md = _strip_noise_markdown_sections(_normalize_whitespace("\n\n".join(blocks)))
    return body_md, references, abstract_text, ltx_error_count


# ---------------------------------------------------------------------------
# 2. arXiv LaTeX Source -> Clean Markdown (Brace-Aware + Real Tabular Parser)
# ---------------------------------------------------------------------------

def _read_braced_arg(text: str, pos: int) -> tuple[str, int] | None:
    """Read a balanced {...} argument starting at pos (skipping whitespace)."""
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n or text[pos] != "{":
        return None
    depth = 0
    start = pos + 1
    i = pos
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return None


def _skip_optional_arg(text: str, pos: int) -> int:
    n = len(text)
    i = pos
    while i < n and text[i].isspace():
        i += 1
    if i >= n or text[i] != "[":
        return pos
    depth = 0
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return pos


def _replace_command_with_template(text: str, command: str, formatter) -> str:
    """Linear-time O(N) brace-balanced replacement for \\command[opt]{arg}."""
    pattern = re.compile(r"\\" + re.escape(command) + r"\*?(?![A-Za-z])")
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = pattern.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        cur = _skip_optional_arg(text, m.end())
        res = _read_braced_arg(text, cur)
        if res is not None:
            out.append(formatter(res[0]))
            pos = res[1]
        else:
            pos = m.end()
    return "".join(out)


def _strip_command_calls(text: str, commands: tuple[str, ...], keep_arg_index: int | None = None, num_args: int = 1) -> str:
    """Brace-aware removal or unwrapping of LaTeX commands like \\author{...} or \\resizebox{w}{h}{body}."""
    pattern = re.compile(r"\\(?:" + "|".join(re.escape(c) for c in commands) + r")\*?(?![A-Za-z])")
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = pattern.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        cur = _skip_optional_arg(text, m.end())
        args: list[str] = []
        ok = True
        for _ in range(num_args):
            while (nxt := _skip_optional_arg(text, cur)) != cur:  # \parbox[c][h][c]{w}{x} has several
                cur = nxt
            res = _read_braced_arg(text, cur)
            if res is None:
                ok = False
                break
            args.append(res[0])
            cur = res[1]
        if ok:
            if keep_arg_index is not None and 0 <= keep_arg_index < len(args):
                out.append(args[keep_arg_index])
            pos = cur
        else:
            pos = m.end()
    return "".join(out)


def _extract_preamble_macros(preamble: str) -> dict[str, str]:
    """Harvest safe zero-argument \\newcommand / \\def macros from LaTeX preamble."""
    macros: dict[str, str] = {}
    for m in re.finditer(
        r"\\(?:(?:re)?newcommand|providecommand|DeclareRobustCommand)\*?\s*\{?\\([A-Za-z]+)\}?\s*",
        preamble,
    ):
        name = m.group(1)
        rest = preamble[m.end() :]
        one_arg = rest.startswith("[1]")  # \newcommand{\env}[1]{\textsc{#1}}: expanded per call below
        if rest.startswith("[") and not one_arg:
            continue
        res = _read_braced_arg(preamble, m.end() + (3 if one_arg else 0))
        if res is None:
            continue
        val = res[0].strip()
        if 0 < len(val) <= 80 and "\\begin{" not in val and name not in ("section", "subsection", "cite", "ref"):
            macros[name] = val
    for m in re.finditer(r"\\def\\([A-Za-z]+)\s*", preamble):
        name = m.group(1)
        if name in macros:
            continue
        res = _read_braced_arg(preamble, m.end())
        if res is None:
            continue
        val = res[0].strip()
        if 0 < len(val) <= 80 and "\\begin{" not in val and "#" not in val:
            macros[name] = val
    return macros


def _latex_tabular_to_markdown(tabular_body: str) -> str:
    """Convert a LaTeX tabular/tabularx/longtable body into a clean GitHub-Flavored Markdown table."""
    # Remove column specification argument(s)
    cur = 0
    cur = _skip_optional_arg(tabular_body, cur)
    # tabularx / tabular* have a width argument first
    first = _read_braced_arg(tabular_body, cur)
    if first:
        spec_cand = first[0]
        cur = first[1]
        # If first arg looked like width (\linewidth, \columnwidth, 0.9\textwidth), read next arg as col spec
        if any(tok in spec_cand for tok in ("width", "pt", "cm", "mm", "em", "in")):
            nxt = _read_braced_arg(tabular_body, cur)
            if nxt:
                cur = nxt[1]

    content = tabular_body[cur:]
    # longtable repeats its header for continuation pages: keep the first header and the body only
    if "\\endfirsthead" in content:
        head, _, rest = content.partition("\\endfirsthead")
        tail = re.split(r"\\end(?:lastfoot|foot|head)\b", rest)[-1]
        content = head + "\\\\" + tail
    # A line break inside a stacked cell must not end the table row
    for cmd in ("makecell", "shortstack", "thead"):
        content = _replace_command_with_template(content, cmd, lambda s: re.sub(r"\\\\(?:\s*\[[^\]]*\])?", " ", s))
    content = _strip_command_calls(content, ("rotatebox",), keep_arg_index=1, num_args=2)
    # Strip table rule/color commands
    content = re.sub(
        r"\\(?:toprule|midrule|bottomrule|hline|noalign\{[^}]*\}|addlinespace(?:\[[^\]]*\])?|arrayrulecolor\{[^}]*\})",
        "",
        content,
    )
    content = re.sub(r"\\(?:cline|cdashline|cmidrule)(?:\([^)]*\))?\{[^}]*\}", "", content)
    content = re.sub(r"\\rowcolor(?:\[[^\]]*\])?\{[^}]*\}", "", content)
    content = re.sub(r"\\cellcolor(?:\[[^\]]*\])?\{[^}]*\}", "", content)
    content = re.sub(r"\\(?:tabularnewline)\b", r"\\\\", content)

    # Split rows by \\ (ignoring \\[2pt] spacing args)
    raw_rows = re.split(r"\\\\(?:\s*\[[^\]]*\])?", content)
    rows: list[list[str]] = []
    for rr in raw_rows:
        rr = rr.strip()
        if not rr:
            continue
        # Split on unescaped &
        raw_cells = re.split(r"(?<!\\)&", rr)
        cells: list[str] = []
        for cell in raw_cells:
            c = cell.strip()
            # Handle \multicolumn{N}{align}{text}
            c = re.sub(r"^(?:\[[^\]]*\]\s*)+", "", c)  # leftover \\[2pt] spacing
            mc_m = re.match(r"^\\multicolumn\{(\d+)\}\{[^}]*\}\{(.*)\}$", c, flags=re.DOTALL)
            span = 1
            if mc_m:
                span = min(max(int(mc_m.group(1)), 1), 8)
                c = mc_m.group(2)
            # Handle \multirow{N}{width}{text}
            c = _strip_command_calls(c, ("multirow",), keep_arg_index=2, num_args=3)
            c = _clean_latex_inline(c).replace("|", "\\|").strip()
            # Strip leftover single braces like { Text }
            if c.startswith("{") and c.endswith("}") and c.count("{") == 1:
                c = c[1:-1].strip()
            cells.append(c)
            for _ in range(span - 1):
                cells.append("")
        if any(c for c in cells):
            rows.append(cells)

    if not rows:
        return ""
    max_cols = max(len(r) for r in rows)
    norm = [r + [""] * (max_cols - len(r)) for r in rows]
    lines = [
        "| " + " | ".join(norm[0]) + " |",
        "| " + " | ".join(["---"] * max_cols) + " |",
    ]
    for r in norm[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return "\n\n" + "\n".join(lines) + "\n\n"


def _extract_references_from_bbl_or_tex(text: str) -> list[str]:
    refs: list[str] = []
    bib_m = re.search(r"\\begin\{thebibliography\}.*?\\end\{thebibliography\}", text, flags=re.DOTALL)
    if bib_m:
        for item in re.split(r"\\bibitem(?:\[[^\]]*\])?\{[^}]+\}", bib_m.group(0))[1:]:
            cleaned = _clean_latex_inline(item)
            if cleaned and len(cleaned) > 10:
                refs.append(cleaned)
        return refs
    # Fallback: parse BibTeX @article / @inproceedings entries if a .bib file was provided
    for m in re.finditer(r"@\w+\s*\{([^,]+),(.*?)\n\}", text, flags=re.DOTALL):
        entry = m.group(2)
        title_m = re.search(r"\btitle\s*=\s*[\{\"]([^\n\}\"]+)", entry, re.IGNORECASE)
        author_m = re.search(r"\bauthor\s*=\s*[\{\"]([^\n\}\"]+)", entry, re.IGNORECASE)
        year_m = re.search(r"\byear\s*=\s*[\{\"]?(\d{4})", entry, re.IGNORECASE)
        if title_m:
            parts = []
            if author_m:
                parts.append(author_m.group(1).strip())
            if year_m:
                parts.append(f"({year_m.group(1)})")
            parts.append(title_m.group(1).strip().strip("{}"))
            refs.append(" ".join(parts))
    return refs


def _parse_newtheorem_decls(preamble: str) -> dict[str, tuple[str, str, bool]]:
    """Parse \\newtheorem{env}[shared]{Display}[parent] from preamble -> {env: (Display, counter_key, per_section)}."""
    decls: dict[str, tuple[str, str, bool]] = {
        "theorem": ("Theorem", "theorem", False),
        "thm": ("Theorem", "theorem", False),
        "lemma": ("Lemma", "lemma", False),
        "lem": ("Lemma", "lemma", False),
        "proposition": ("Proposition", "proposition", False),
        "prop": ("Proposition", "proposition", False),
        "corollary": ("Corollary", "corollary", False),
        "cor": ("Corollary", "corollary", False),
        "definition": ("Definition", "definition", False),
        "defn": ("Definition", "definition", False),
        "remark": ("Remark", "remark", False),
        "rem": ("Remark", "remark", False),
        "claim": ("Claim", "claim", False),
        "clm": ("Claim", "claim", False),
        "assumption": ("Assumption", "assumption", False),
        "assump": ("Assumption", "assumption", False),
        "example": ("Example", "example", False),
        "fact": ("Fact", "fact", False),
        "observation": ("Observation", "observation", False),
        "obs": ("Observation", "observation", False),
        "conjecture": ("Conjecture", "conjecture", False),
        "conj": ("Conjecture", "conjecture", False),
        "figure": ("Figure", "figure", False),
        "wrapfigure": ("Figure", "figure", False),
        "table": ("Table", "table", False),
        "wraptable": ("Table", "table", False),
        "longtable": ("Table", "table", False),
        "algorithm": ("Algorithm", "algorithm", False),
        "equation": ("Equation", "equation", False),
        "align": ("Equation", "equation", False),
        "gather": ("Equation", "equation", False),
        "multline": ("Equation", "equation", False),
    }
    rx = re.compile(
        r"\\newtheorem\*?\s*\{([A-Za-z]+)\}\s*(?:\[([A-Za-z]+)\])?\s*\{([^}]+)\}\s*(?:\[([A-Za-z]+)\])?"
    )
    for m in rx.finditer(preamble):
        env, shared, display, parent = m.group(1), m.group(2), m.group(3).strip(), m.group(4)
        if m.group(0).startswith("\\newtheorem*"):
            continue
        per_sec = parent in ("section", "subsection")
        if shared and shared in decls:
            _, shared_key, shared_per_sec = decls[shared]
            decls[env] = (display, shared_key, shared_per_sec)
        else:
            decls[env] = (display, shared or env, per_sec)
    return decls


def _number_latex_sections_and_resolve_refs(preamble: str, body: str) -> str:
    """Auto-number LaTeX sections/subsections/environments and resolve \\ref/\\cref/\\zcref/\\eqref labels.

    Turns raw internal labels like `(proof:UCintro)` into exact navigable targets like `Section 4.2`,
    and adds matching numbers to non-starred section headings (`## 4 ...`, `### 4.2 ...`, `## A ...`).
    """
    env_decls = _parse_newtheorem_decls(preamble)

    token_rx = re.compile(
        r"(?P<appendix>\\appendix(?![A-Za-z]))"
        r"|(?P<sec>\\(?P<sec_cmd>section|subsection|subsubsection)(?P<sec_star>\*?)(?:\[[^\]]*\])?)"
        r"|(?P<begin>\\begin\{(?P<begin_env>[A-Za-z]+)(?P<begin_star>\*?)\})"
        r"|(?P<end>\\end\{(?P<end_env>[A-Za-z]+)\*?\})"
        r"|(?P<label>\\label\{(?P<label_key>[^}]+)\})"
    )

    in_appendix = False
    sec_num = 0
    subsec_num = 0
    subsub_num = 0
    counters: dict[str, int] = {}
    per_sec_counters = {ck for _, ck, ps in env_decls.values() if ps}

    def _sec_prefix() -> str:
        if in_appendix:
            idx = max(1, sec_num)
            return chr(ord("A") + ((idx - 1) % 26))
        return str(max(1, sec_num))

    cur_sec_target: tuple[str, str] = ("Section", "1")
    env_stack: list[tuple[str, tuple[str, str]]] = []
    label_map: dict[str, tuple[str, str]] = {}
    heading_inserts: list[tuple[int, str]] = []  # (char_pos_after_open_brace, "4.2 ")

    for m in token_rx.finditer(body):
        if m.group("appendix"):
            in_appendix = True
            sec_num = 0
            subsec_num = 0
            subsub_num = 0
            continue

        if m.group("sec"):
            cmd = m.group("sec_cmd")
            starred = bool(m.group("sec_star"))
            arg = _read_braced_arg(body, m.end())
            if starred or arg is None:
                continue
            title_inner, _ = arg
            open_brace_pos = body.find("{", m.end())
            if cmd == "section":
                sec_num += 1
                subsec_num = 0
                subsub_num = 0
                for ck in per_sec_counters:
                    counters[ck] = 0
                num_str = _sec_prefix()
            elif cmd == "subsection":
                subsec_num += 1
                subsub_num = 0
                num_str = f"{_sec_prefix()}.{subsec_num}"
            else:
                subsub_num += 1
                num_str = f"{_sec_prefix()}.{max(1, subsec_num)}.{subsub_num}"

            kind = "Appendix" if in_appendix else "Section"
            cur_sec_target = (kind, num_str)
            # Only inject number if author didn't already write one at start of title
            if open_brace_pos != -1 and not re.match(r"^\s*(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)+)\b", title_inner):
                heading_inserts.append((open_brace_pos + 1, f"{num_str} "))
            continue

        if m.group("begin"):
            env = m.group("begin_env")
            starred = bool(m.group("begin_star"))
            if env == "restatable" and not starred:
                # \begin{restatable}[opt]{theorem}{MacroName}
                cur = _skip_optional_arg(body, m.end())
                inner_env = _read_braced_arg(body, cur)
                if inner_env and inner_env[0].strip() in env_decls:
                    display, ckey, per_sec = env_decls[inner_env[0].strip()]
                    counters[ckey] = counters.get(ckey, 0) + 1
                    num_str = f"{_sec_prefix()}.{counters[ckey]}" if (per_sec and sec_num > 0) else str(counters[ckey])
                    env_stack.append((env, (display, num_str)))
            elif not starred and env in env_decls:
                display, ckey, per_sec = env_decls[env]
                counters[ckey] = counters.get(ckey, 0) + 1
                num_str = f"{_sec_prefix()}.{counters[ckey]}" if (per_sec and sec_num > 0) else str(counters[ckey])
                env_stack.append((env, (display, num_str)))
            continue

        if m.group("end"):
            env = m.group("end_env")
            for idx in range(len(env_stack) - 1, -1, -1):
                if env_stack[idx][0] == env:
                    env_stack.pop(idx)
                    break
            continue

        if m.group("label"):
            key = m.group("label_key").strip()
            if key and key not in label_map:
                target = env_stack[-1][1] if env_stack else cur_sec_target
                label_map[key] = target

    # Inject auto-numbers into section headings (reverse offset order so indices stay valid)
    if heading_inserts:
        parts: list[str] = []
        last = 0
        for pos, prefix in heading_inserts:
            parts.append(body[last:pos])
            parts.append(prefix)
            last = pos
        parts.append(body[last:])
        body = "".join(parts)

    if not label_map:
        return body

    def _format_clever_refs(keys_str: str, fallback_kind: str = "") -> str:
        keys = [k.strip() for k in keys_str.split(",") if k.strip()]
        resolved: list[tuple[str, str]] = []
        for k in keys:
            if k in label_map:
                resolved.append(label_map[k])
            elif fallback_kind:
                resolved.append((fallback_kind, k))
            else:
                resolved.append(("", f"({k})"))
        if not resolved:
            return ""
        if len(resolved) == 1:
            knd, num = resolved[0]
            return f"{knd} {num}".strip()
        kinds = {knd for knd, _ in resolved if knd}
        if len(kinds) == 1:
            knd = next(iter(kinds))
            plural = "Appendices" if knd == "Appendix" else f"{knd}s"
            nums = [num for _, num in resolved]
            joined = f"{', '.join(nums[:-1])} and {nums[-1]}" if len(nums) > 2 else f"{nums[0]} and {nums[1]}"
            return f"{plural} {joined}"
        items = [f"{knd} {num}".strip() for knd, num in resolved]
        return f"{', '.join(items[:-1])} and {items[-1]}"

    # 1. Clever / auto / named-type refs (supply the noun + number: "Section 4.2", "Appendix A.1")
    body = re.sub(
        r"\\(?:[zZ]?[Cc]ref|autoref)\*?(?:\[[^\]]*\])?\{([^}]+)\}",
        lambda mo: _format_clever_refs(mo.group(1)),
        body,
    )
    for cmd_re, fkind in (
        (r"\\[Ss]ecref\*?\{([^}]+)\}", "Section"),
        (r"\\[Aa]ppref\*?\{([^}]+)\}", "Appendix"),
        (r"\\[Ff]igref\*?\{([^}]+)\}", "Figure"),
        (r"\\[Tt]abref\*?\{([^}]+)\}", "Table"),
    ):
        body = re.sub(cmd_re, lambda mo, fk=fkind: _format_clever_refs(mo.group(1), fk), body)

    # 2. Equation refs (\eqref{k} -> "(3)")
    def _repl_eqref(mo: re.Match[str]) -> str:
        k = mo.group(1).strip()
        if k in label_map:
            return f"({label_map[k][1]})"
        return f"({k})"

    body = re.sub(r"\\[Ee]qref\*?\{([^}]+)\}", _repl_eqref, body)

    # 3. Plain \ref{k} / \ref*{k} -> number only (since author writes "Section~\ref{k}" -> "Section 4.2")
    def _repl_ref(mo: re.Match[str]) -> str:
        k = mo.group(1).strip()
        if k in label_map:
            return label_map[k][1]
        return f"({k})"

    body = re.sub(r"\\ref\*?\{([^}]+)\}", _repl_ref, body)
    return body


def clean_latex_source(tex: str, bbl_text: str = "") -> tuple[str, list[str], str]:
    """Convert raw LaTeX source into clean Markdown with real Markdown tables & resolved cross-references."""
    tex = _normalize_text_chars(tex)
    # Strip line comments (not escaped \%)
    tex = re.sub(r"(?<!\\)%[^\n]*", "", tex)

    # Split preamble and document body
    m = re.search(r"\\begin\{document\}(.*?)\\end\{document\}", tex, flags=re.DOTALL)
    preamble = tex[: m.start()] if m else ""
    body = m.group(1) if m else tex

    # Harvest & expand simple zero-arg macros from preamble
    macros = _extract_preamble_macros(preamble)
    if macros:
        for mname, mval in macros.items():
            if "#1" in mval:
                body = _replace_command_with_template(body, mname, lambda arg, v=mval: v.replace("#1", arg))
                continue
            body = re.sub(rf"\\{re.escape(mname)}(?![A-Za-z])", lambda _mo, v=mval: v, body)

    # Extract bibliography from tex or .bbl sidecar
    references = _extract_references_from_bbl_or_tex(body)
    if not references and bbl_text:
        references = _extract_references_from_bbl_or_tex(bbl_text)
    body = re.sub(r"\\begin\{thebibliography\}.*?\\end\{thebibliography\}", "\n", body, flags=re.DOTALL)

    # Auto-number sections & resolve \ref/\cref/\zcref/\eqref labels BEFORE stripping \label{}
    body = _number_latex_sections_and_resolve_refs(preamble, body)

    # Extract abstract
    abstract_text = ""
    abs_m = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", body, flags=re.DOTALL)
    if abs_m:
        abstract_text = _clean_latex_inline(abs_m.group(1))
        body = body[: abs_m.start()] + "\n" + body[abs_m.end() :]

    # Strip TikZ / pgfpicture / lstset / raw graphic environments
    body = re.sub(r"\\begin\{(?:tikzpicture|pgfpicture|filecontents\*?)\}.*?\\end\{(?:tikzpicture|pgfpicture|filecontents\*?)\}", "", body, flags=re.DOTALL)

    # Strip title / author / affiliation / metadata blocks using brace-aware parser
    body = _strip_command_calls(
        body,
        (
            "title",
            "subtitle",
            "author",
            "icmltitle",
            "icmlauthor",
            "icmlaffiliation",
            "icmlcorrespondingauthor",
            "icmlkeywords",
            "affil",
            "affiliation",
            "institute",
            "date",
            "thanks",
            "email",
            "IEEEauthorblockN",
            "IEEEauthorblockA",
            "IEEEpeerreviewmaketitle",
            "keywords",
            "ccsdesc",
            "acmConference",
            "acmBooktitle",
            "acmDOI",
            "acmISBN",
            "copyrightyear",
            "acmYear",
            "setcopyright",
            "bibliographystyle",
            "bibliography",
            "label",
            "vspace",
            "hspace",
            "includegraphics",
            "pagestyle",
            "thispagestyle",
            "setcounter",
            "setlength",
            "addtolength",
            "hypersetup",
            "lstset",
            "footnote",
            "blfootnote",
        ),
        keep_arg_index=None,
        num_args=1,
    )
    # Strip 2-arg and 3-arg setup commands (colors, macros, layout wrappers)
    # A definition in the body is \newcommand{\X}[n][default]{body}: drop it whole, not just the name
    body = _strip_command_calls(body, ("newcommand", "renewcommand", "providecommand"), keep_arg_index=None, num_args=2)
    body = re.sub(r"\\def\\[A-Za-z@]+(?:#\d)*(?=\s*\{)", r"\\defbody", body)
    body = _strip_command_calls(body, ("defbody",), keep_arg_index=None, num_args=1)
    body = _strip_command_calls(body, ("IfFileExists",), keep_arg_index=None, num_args=3)
    body = _strip_command_calls(body, ("definecolor",), keep_arg_index=None, num_args=3)
    body = _strip_command_calls(body, ("DeclareMathOperator", "colorlet"), keep_arg_index=None, num_args=2)
    # Strip 2-arg layout wrappers while keeping their inner content
    body = _strip_command_calls(body, ("textcolor", "colorbox", "scalebox", "adjustbox"), keep_arg_index=1, num_args=2)
    body = _strip_command_calls(body, ("resizebox",), keep_arg_index=2, num_args=3)
    body = _strip_command_calls(body, ("makebox", "framebox", "fbox", "mbox"), keep_arg_index=0, num_args=1)
    body = _strip_command_calls(body, ("parbox",), keep_arg_index=1, num_args=2)
    body = _strip_command_calls(body, ("rowcolors",), keep_arg_index=None, num_args=3)
    body = re.sub(r"\\captionof\s*\{[^{}]*\}", r"\\caption", body)

    # Preserve display math environments
    body = re.sub(
        r"\\begin\{(equation|align|alignat|gather|multline|flalign)\*?\}(.*?)\\end\{\1\*?\}",
        lambda mo: f"\n\n$$\n{mo.group(2).strip()}\n$$\n\n",
        body,
        flags=re.DOTALL,
    )
    body = re.sub(r"\\\[(.*?)\\\]", lambda mo: f"\n\n$$\n{mo.group(1).strip()}\n$$\n\n", body, flags=re.DOTALL)

    # Convert tabular / tabularx / longtable to real Markdown tables, innermost first: a lazy match from the
    # outer \begin would end at the inner \end. A nested tabular is a stacked cell ("ICL\\Temp"), so inline it.
    innermost = re.compile(
        r"\\begin\{(tabular|tabularx|tabular\*|longtable)\}((?:(?!\\begin\{(?:tabular|tabularx|tabular\*|longtable)\}).)*?)\\end\{\1\}",
        re.DOTALL,
    )
    for _ in range(4):
        new_body = ""
        pos = 0
        for mo in innermost.finditer(body):
            before = body[:mo.start()]
            depth = len(re.findall(r"\\begin\{(?:tabular|tabularx|tabular\*|longtable)\}", before)) - len(
                re.findall(r"\\end\{(?:tabular|tabularx|tabular\*|longtable)\}", before)
            )
            if depth > 0:
                cell = re.sub(r"\\\\(?:\s*\[[^\]]*\])?", " ", mo.group(2)[_skip_optional_arg(mo.group(2), 0):])
                cell = re.sub(r"^\s*\{[^{}]*\}", "", cell)  # column spec
                repl = " ".join(cell.split())
            else:
                repl = _latex_tabular_to_markdown(mo.group(2))
            new_body += body[pos:mo.start()] + repl
            pos = mo.end()
        if not pos:
            break
        body = new_body + body[pos:]

    # Convert listings / verbatim / algorithmic environments to code blocks
    body = re.sub(
        r"\\begin\{(lstlisting|verbatim|minted|algorithmic)\*?\}(?:\[[^\]]*\])?(?:\{[^}]*\})?(.*?)\\end\{\1\*?\}",
        lambda mo: f"\n\n```text\n{mo.group(2).strip()}\n```\n\n",
        body,
        flags=re.DOTALL,
    )

    # Convert captions cleanly in strict linear O(N) time (no nested-brace regex backtracking!)
    body = _replace_command_with_template(body, "caption", lambda inner: f"\n> **Caption:** {_clean_latex_inline(inner)}\n")

    # Strip remaining wrapper environments (including multi-arg wrapfigure/subfigure/minipage/restatable)
    body = re.sub(
        r"\\(?:begin|end)\{(?:figure|subfigure|table|subtable|wrapfigure|wraptable|algorithm|center|flushleft|flushright|minipage|tcolorbox|adjustbox|IEEEkeywords|adjustwidth|quote|quotation|abstract|proof|theorem|lemma|proposition|corollary|definition|remark|restatable|threeparttable|tablenotes)\*?\}(?:\[[^\]]*\])?(?:\{[^{}]*\})?(?:\{[^{}]*\})?",
        "\n",
        body,
    )
    # Strip any stray brace-wrapped TeX dimension arguments (e.g. {0.35\textwidth}, {\columnwidth}, {\dimexpr...})
    body = re.sub(r"\{[0-9.]*\\(?:textwidth|linewidth|columnwidth|paperwidth|textheight)\}", "", body)
    body = re.sub(r"\{\s*\\dimexpr[^{}]*\}", "", body)

    # Convert section headings (## and ###; paragraph -> bold lead-in)
    # Strip bare \appendix (appendix sections are already auto-numbered A, B, C...)
    body = re.sub(r"\\appendix\b", "", body)
    body = re.sub(r"\\section\*?(?:\[[^\]]*\])?\{([^}]+)\}", lambda mo: f"\n\n## {_clean_heading_text(_clean_latex_inline(mo.group(1)))}\n\n", body)
    body = re.sub(r"\\subsection\*?(?:\[[^\]]*\])?\{([^}]+)\}", lambda mo: f"\n\n### {_clean_heading_text(_clean_latex_inline(mo.group(1)))}\n\n", body)
    body = re.sub(r"\\subsubsection\*?(?:\[[^\]]*\])?\{([^}]+)\}", lambda mo: f"\n\n### {_clean_heading_text(_clean_latex_inline(mo.group(1)))}\n\n", body)
    body = re.sub(r"\\(?:sub)?paragraph\*?(?:\[[^\]]*\])?\{([^}]+)\}", lambda mo: f"\n\n**{_clean_heading_text(_clean_latex_inline(mo.group(1)))}** ", body)

    # Lists
    body = re.sub(r"\\begin\{(?:itemize|enumerate|description)\}(?:\[[^\]]*\])?", "\n", body)
    body = re.sub(r"\\end\{(?:itemize|enumerate|description)\}", "\n", body)
    body = re.sub(r"\\item(?:\[([^\]]*)\])?\s*", lambda mo: f"\n- **{mo.group(1).strip()}:** " if mo.group(1) else "\n- ", body)

    # Remove bare layout commands
    body = re.sub(
        r"\\(?:maketitle|tableofcontents|centering|noindent|newpage|clearpage|cleardoublepage|pagebreak|"
        r"small|footnotesize|scriptsize|tiny|normalsize|large|Large|LARGE|huge|Huge|"
        r"bfseries|itshape|rmfamily|ttfamily|sffamily|scshape|mdseries|upshape|"
        r"hfill|vfill|smallskip|medskip|bigskip|quad|qquad|enspace|thinspace|"
        r"raggedright|raggedleft|par|newline|linebreak|and|mbox\{\}|protect|relax|xspace|"
        r"begingroup|endgroup|makeatletter|makeatother|toprule|midrule|bottomrule|hline)\b",
        " ",
        body,
    )

    body = _clean_latex_inline(body, keep_newlines=True)
    body = _strip_noise_markdown_sections(body)
    return _normalize_whitespace(body), references, _normalize_whitespace(abstract_text)


def _clean_latex_inline(text: str, keep_newlines: bool = False) -> str:
    text = _normalize_text_chars(text)
    # Symbol shortcuts
    text = text.replace("\\checkmark", "✓").replace("\\cmark", "✓").replace("\\xmark", "✗")
    text = text.replace("\\texttimes", "×").replace("\\times", "×")
    # Decorative glyph macros (legend swatches, logos) carry no text
    text = re.sub(r"\\(?:logo|color(?:square|circle|triangle|box)?)\s*\{[^{}]*\}", "", text)
    text = re.sub(r"\\textsuperscript\s*\{([^{}]*)\}", r"^{\1}", text)
    text = text.replace("\\,", " ").replace("\\ ", " ").replace("{}", "")
    # Brace-aware inline formatting (handles nested braces cleanly)
    for cmd, fmt in (("textbf", "**{}**"), ("emph", "*{}*"), ("textit", "*{}*"), ("textsl", "*{}*")):
        text = _replace_command_with_template(text, cmd, fmt.format)
    for _ in range(3):
        text = re.sub(r"\\(?:texttt|verb)\{([^{}]*)\}", r"`\1`", text)
        text = re.sub(r"\\(?:underline|textsc|textsf|textrm|textnormal)\{([^{}]*)\}", r"\1", text)
    text = re.sub(r"\\href\{([^}]*)\}\{([^}]*)\}", r"[\2](\1)", text)
    text = re.sub(r"\\url\{([^}]*)\}", r"\1", text)
    text = re.sub(r"\\cite[a-z]*\*?(?:\[[^\]]*\])*\{([^}]*)\}", r"[\1]", text)
    text = re.sub(r"\\(?:[Cc]ref|autoref|eqref|ref)\*?\{([^}]*)\}", r"(\1)", text)
    text = re.sub(r"\\hyperref\[[^\]]*\]\{([^{}]*)\}", r"\1", text)
    text = text.replace("~", " ").replace("\\&", "&").replace("\\%", "%").replace("\\_", "_").replace("\\#", "#")
    text = text.replace("``", '"').replace("''", '"')
    # Convert LaTeX em/en-dashes ONLY outside Markdown table separator rows (`| --- |`)
    text = re.sub(r"(?<!\| )---(?! \|)", "—", text)
    text = re.sub(r"(?<!-)--(?!-)", "–", text)
    text = EMAIL_RE.sub("", text)
    text = _fix_inline_markdown_spacing(text)
    if not keep_newlines:
        text = re.sub(r"\s+", " ", text).strip()
    return text


# ---------------------------------------------------------------------------
# 3. PDF (pymupdf4llm + Post-Cleaner) -> Clean Markdown
# ---------------------------------------------------------------------------

def clean_pdf_bytes(pdf_bytes: bytes) -> tuple[str, list[str], str]:
    """Fast (<1s), accurate structured Markdown extractor from PDF bytes using native PyMuPDF."""
    import pymupdf

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        size_counts: dict[float, int] = {}
        raw_pages: list[list[dict[str, Any]]] = []

        for page in doc:
            page_h = page.rect.height
            page_w = page.rect.width

            # Guarded multi-column table extraction via PyMuPDF for cleaner journal PDF tables.
            page_tables: list[tuple[tuple[float, float, float, float], float, str]] = []
            try:
                finder = page.find_tables()
                for tbl in getattr(finder, "tables", []):
                    rows = tbl.extract() or []
                    if len(rows) < 2:
                        continue
                    col_cnt = max((len(r) for r in rows if r), default=0)
                    if col_cnt < 2:
                        continue
                    flat = [str(c).strip() for r in rows for c in (r or [])]
                    non_empty = sum(1 for c in flat if c)
                    if not flat or (non_empty / len(flat)) < 0.5:
                        continue
                    norm_rows: list[list[str]] = []
                    for r in rows:
                        cells = [re.sub(r"\s+", " ", str(c or "")).replace("|", r"\|").strip() for c in r]
                        while len(cells) < col_cnt:
                            cells.append("")
                        norm_rows.append(cells[:col_cnt])
                    md_tbl = "\n".join(
                        [
                            "| " + " | ".join(norm_rows[0]) + " |",
                            "| " + " | ".join("---" for _ in range(col_cnt)) + " |",
                            *("| " + " | ".join(r) + " |" for r in norm_rows[1:]),
                        ]
                    )
                    tb = tuple(float(v) for v in tbl.bbox)
                    page_tables.append((tb, tb[1], md_tbl))
            except Exception:
                page_tables = []

            page_dict = page.get_text("dict")
            page_lines: list[dict[str, Any]] = []
            emitted_tables: set[int] = set()

            for block in page_dict.get("blocks", []):
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    x0, y0, x1, y1 = line.get("bbox", (0, 0, 0, 0))
                    if y0 < page_h * 0.04 or y1 > page_h * 0.955:
                        continue
                    if x1 < page_w * 0.075 and (y1 - y0) > 60:
                        continue

                    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
                    in_table = False
                    for tidx, (tb, ty0, md_tbl) in enumerate(page_tables):
                        if tb[0] - 2 <= cx <= tb[2] + 2 and tb[1] - 2 <= cy <= tb[3] + 2:
                            if tidx not in emitted_tables:
                                emitted_tables.add(tidx)
                                page_lines.append({
                                    "text": md_tbl,
                                    "size": 10.0,
                                    "bold": False,
                                    "y0_frac": ty0 / max(page_h, 1.0),
                                    "y1_frac": tb[3] / max(page_h, 1.0),
                                    "is_table": True,
                                })
                            in_table = True
                            break
                    if in_table:
                        continue

                    spans = line.get("spans", [])
                    text = _normalize_text_chars("".join(s.get("text", "") for s in spans)).strip()
                    if not text:
                        continue
                    if x1 < page_w * 0.16 and re.fullmatch(r"\d{1,4}", text):  # review-copy line numbers in the margin
                        continue
                    if re.fullmatch(r"\d{1,3}", text) and (y0 < page_h * 0.09 or y1 > page_h * 0.90):
                        continue
                    if ARXIV_WATERMARK_RE.search(text):
                        continue
                    if text.startswith("#"):  # big math brackets extract as "#": keep them from becoming headings
                        text = "\\" + text

                    max_size = max((round(float(s.get("size", 10.0)), 1) for s in spans), default=10.0)
                    is_bold = any(
                        "bold" in str(s.get("font", "")).lower() or (int(s.get("flags", 0)) & 16) for s in spans
                    )
                    size_counts[max_size] = size_counts.get(max_size, 0) + len(text)
                    page_lines.append({
                        "text": text,
                        "size": max_size,
                        "bold": is_bold,
                        "y0_frac": y0 / max(page_h, 1.0),
                        "y1_frac": y1 / max(page_h, 1.0),
                        "is_table": False,
                    })

            raw_pages.append(page_lines)
    finally:
        doc.close()

    # Strip repeated journal running headers & footers (normalized digits across margin lines).
    if len(raw_pages) >= 3:
        margin_counts: dict[str, int] = {}
        for plines in raw_pages:
            seen_on_page: set[str] = set()
            for item in plines:
                if item.get("is_table"):
                    continue
                if item.get("y0_frac", 0.5) < 0.12 or item.get("y1_frac", 0.5) > 0.88:
                    norm_pat = re.sub(r"\d+", "#", item["text"]).strip().lower()
                    if norm_pat and len(norm_pat) >= 4:
                        seen_on_page.add(norm_pat)
            for pat in seen_on_page:
                margin_counts[pat] = margin_counts.get(pat, 0) + 1
        repeat_thresh = max(3, len(raw_pages) // 3)
        repeated_margins = {pat for pat, cnt in margin_counts.items() if cnt >= repeat_thresh}
        if repeated_margins:
            named_hdr_keep = re.compile(
                r"^(Abstract|Introduction|Background|Related Work|Preliminaries|Method|Methodology|Approach|Experiments?|Evaluation|Results?|Discussion|Limitations?|Conclusion|Conclusions|Appendix|References|Bibliography)$",
                re.IGNORECASE,
            )
            for i, plines in enumerate(raw_pages):
                raw_pages[i] = [
                    it for it in plines
                    if it.get("is_table")
                    or not (it.get("y0_frac", 0.5) < 0.12 or it.get("y1_frac", 0.5) > 0.88)
                    or named_hdr_keep.match(it["text"])
                    or re.sub(r"\d+", "#", it["text"]).strip().lower() not in repeated_margins
                ]

    body_size = max(size_counts.items(), key=lambda kv: kv[1])[0] if size_counts else 10.0

    # ICLR-style headings put the number and the title on separate lines ("A" / "APPENDIX TITLE"): join them
    for i, page_lines in enumerate(raw_pages):
        merged: list[dict[str, Any]] = []
        for item in page_lines:
            prev = merged[-1] if merged else None
            if (
                prev is not None
                and prev["size"] >= body_size * 1.05
                and re.fullmatch(r"(?:[1-9]\d?(?:\.\d{1,2})*|[A-Z](?:\.\d{1,2})*)\.?", prev["text"])
                and abs(prev["size"] - item["size"]) < 0.3
                and re.match(r"[A-Z]", item["text"])
            ):
                prev["text"] = f"{prev['text']} {item['text']}"
                prev["bold"] = prev["bold"] or item["bold"]
                continue
            merged.append(item)
        raw_pages[i] = merged

    out_lines: list[str] = []
    in_references = False
    ref_lines: list[str] = []
    seen_first_section = False

    numbered_heading_re = re.compile(r"^(?:(\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)\.?\s+)([A-Z][^\n]{1,95})$")
    named_heading_re = re.compile(
        r"^(Abstract|Introduction|Background|Related Work|Preliminaries|Method|Methodology|Approach|Experiments?|Evaluation|Results?|Discussion|Limitations?|Conclusion|Conclusions|Appendix|References|Bibliography)$",
        re.IGNORECASE,
    )

    for page_idx, lines in enumerate(raw_pages):
        for item in lines:
            text = item["text"]
            size = item["size"]
            bold = item["bold"]

            if page_idx == 0 and not seen_first_section:
                if named_heading_re.match(text) or re.match(r"^1\.?\s+Introduction\b", text, re.IGNORECASE):
                    seen_first_section = True
                else:
                    continue  # Skip title/author/affiliation/email header before Abstract/Intro

            if REFERENCES_HEADING_RE.match(text) and (bold or size >= body_size * 1.05):
                in_references = True
                continue

            if in_references:
                if re.match(r"^(?:Appendix|A\.?\s+[A-Z])", text) and (bold or size >= body_size * 1.05):
                    in_references = False
                else:
                    ref_lines.append(text)
                    continue

            is_heading = False
            heading_level = 2
            if named_heading_re.match(text) and (bold or size >= body_size * 1.05):
                is_heading = True
                heading_level = 2
            elif (bold or size >= body_size * 1.10) and len(text) < 100 and not text.endswith("."):
                m = numbered_heading_re.match(text)
                if m:
                    is_heading = True
                    heading_level = 2 if m.group(1).count(".") == 0 else 3

            if is_heading:
                seen_first_section = True
                out_lines.append(f"\n{'#' * heading_level} {text}\n")
            else:
                out_lines.append(text)

    joined: list[str] = []
    for ln in out_lines:
        if ln.startswith("\n#") or ln.startswith("#"):
            joined.append(ln)
            continue
        if joined and not joined[-1].startswith("\n#") and not joined[-1].startswith("#"):
            prev = joined[-1]
            if prev.endswith("-") and len(prev) > 2 and ln and ln[0].islower():
                joined[-1] = prev[:-1] + ln
                continue
            if not prev.endswith((".", ":", "?", "!", ")")) and len(prev) > 40:
                joined[-1] = prev + " " + ln
                continue
        joined.append(ln)

    md = "\n\n".join(joined)
    md = EMAIL_RE.sub("", md)
    md = _strip_noise_markdown_sections(md)

    abstract_text = ""
    abs_m = re.search(r"(?:^|\n)## Abstract\n+(.*?)(?=\n## |\Z)", md, flags=re.DOTALL | re.IGNORECASE)
    if abs_m:
        abstract_text = _normalize_whitespace(abs_m.group(1))
        md = md[: abs_m.start()] + "\n" + md[abs_m.end() :]

    references: list[str] = []
    if ref_lines:
        buf = ""
        for rl in ref_lines:
            if re.match(r"^(?:\[\d+\]|\d+\.\s+[A-Z])", rl) and buf:
                references.append(buf.strip())
                buf = rl
            else:
                buf = (buf + " " + rl).strip()
        if buf:
            references.append(buf.strip())

    return _normalize_whitespace(_fix_inline_markdown_spacing(md)), references, abstract_text


# ---------------------------------------------------------------------------
# Section Parsing (## and ### only) & Final Paper Assembly
# ---------------------------------------------------------------------------

def _strip_noise_markdown_sections(md: str) -> str:
    """Remove boilerplate sections (Acknowledgments, Ethics, Checklists, References, etc.) from Markdown."""
    lines = md.split("\n")
    out: list[str] = []
    skip_level: int | None = None
    heading_re = re.compile(r"^(#{2,6})\s+(.+?)\s*$")

    for line in lines:
        m = heading_re.match(line)
        if m:
            level = len(m.group(1))
            title = _clean_heading_text(m.group(2))
            if skip_level is not None and level <= skip_level:
                skip_level = None
            if NOISE_SECTION_RE.match(title) or REFERENCES_HEADING_RE.match(title):
                skip_level = level
                continue
        if skip_level is None:
            out.append(line)
    return "\n".join(out)


def parse_sections(full_markdown: str) -> list[PaperSection]:
    """Parse cleaned paper Markdown into coherent parent sections (## and ### only) with exact line spans."""
    lines = full_markdown.split("\n")
    # Level 2 and 3 ONLY — keeps #### micro-paragraphs inside their parent section for scalable indexing!
    heading_re = re.compile(r"^(#{2,3})\s+(.+?)\s*$")

    # Skip YAML frontmatter
    start_idx = 0
    if lines and lines[0].strip() == "---":
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                start_idx = idx + 1
                break

    markers: list[tuple[int, int, str]] = []
    for idx in range(start_idx, len(lines)):
        m = heading_re.match(lines[idx])
        if m:
            markers.append((idx, len(m.group(1)), m.group(2).strip()))

    if not markers:
        body = "\n".join(lines[start_idx:]).strip()
        return [
            PaperSection(
                heading="Full Text",
                level=2,
                order=0,
                content=body,
                line_start=start_idx + 1,
                line_end=len(lines),
                is_appendix=False,
            )
        ]

    # IEEE-style Roman numbering ("I Introduction", "II Method") must not trigger the "A Proofs" appendix rule
    roman_numbered = any(
        lvl == 2 and ROMAN_HEADING_RE.match(h) and not h.startswith("I ") for _, lvl, h in markers
    )

    sections: list[PaperSection] = []
    in_appendix = False
    for order, (line_idx, level, heading) in enumerate(markers):
        next_idx = markers[order + 1][0] if order + 1 < len(markers) else len(lines)
        if roman_numbered and ROMAN_HEADING_RE.match(heading):
            pass
        elif level == 2 and APPENDIX_HEADING_RE.match(heading):
            in_appendix = True
        content = "\n".join(lines[line_idx:next_idx]).strip()
        sections.append(
            PaperSection(
                heading=heading,
                level=level,
                order=order,
                content=content,
                line_start=line_idx + 1,
                line_end=next_idx,
                is_appendix=in_appendix,
            )
        )
    return sections


def _clean_abstract_macros(abstract: str) -> str:
    """Clean inline LaTeX text macros (\\emph, \\textbf, \\textit, \\texttt) in API abstracts without breaking math."""
    if "\\" not in abstract:
        return abstract
    out = abstract
    for cmd, fmt in (("textbf", "**{}**"), ("emph", "*{}*"), ("textit", "*{}*"), ("textsl", "*{}*")):
        out = _replace_command_with_template(out, cmd, fmt.format)
    out = re.sub(r"\\texttt\{([^{}]*)\}", r"`\1`", out)
    out = out.replace("``", '"').replace("''", '"')
    return _fix_inline_markdown_spacing(out)


def assemble_cleaned_paper(meta: PaperMeta, body_md: str, references: list[str]) -> CleanedPaper:
    """Build the canonical minimal-frontmatter + Markdown document and parse its sections."""
    merged_code_urls = extract_code_urls(" ".join(meta.code_urls), meta.abstract, body_md)
    meta.code_urls = merged_code_urls

    clean_body = _normalize_whitespace(body_md)
    abstract_clean = _normalize_whitespace(_clean_abstract_macros(meta.abstract))
    meta.abstract = abstract_clean

    # A body loaded from disk already starts with "# Title" and "## Abstract": drop both, or they repeat
    title_line = f"# {meta.title}"
    if clean_body.startswith(title_line + "\n") or clean_body == title_line:
        clean_body = clean_body[len(title_line):].lstrip("\n")
    # Avoid duplicating Abstract if body already starts with ## Abstract
    clean_body = re.sub(r"^## Abstract\n+.*?(?=\n## |\Z)", "", clean_body, count=1, flags=re.DOTALL | re.IGNORECASE).strip()

    parts: list[str] = [f"# {meta.title}"]
    if abstract_clean:
        parts.append(f"## Abstract\n\n{abstract_clean}")
    if clean_body:
        parts.append(clean_body)

    content_without_fm = "\n\n".join(parts).strip() + "\n"
    meta.word_count = len(content_without_fm.split())
    meta.est_tokens = estimate_tokens(content_without_fm)

    fm_yaml = yaml.safe_dump(meta.to_frontmatter(), sort_keys=False, allow_unicode=True).strip()
    full_markdown = f"---\n{fm_yaml}\n---\n\n{content_without_fm}"
    sections = parse_sections(full_markdown)

    return CleanedPaper(
        meta=meta,
        body_markdown=clean_body,
        sections=sections,
        references=references,
        full_markdown=full_markdown,
    )


def parse_paper_file(text: str) -> tuple[dict[str, Any], str, list[PaperSection]]:
    """Load YAML frontmatter, body, and sections from an existing cleaned paper Markdown file."""
    fm: dict[str, Any] = {}
    body = text
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            fm = yaml.safe_load(text[4:end]) or {}
            body = text[end + 5 :].strip()
    sections = parse_sections(text)
    return fm, body, sections
