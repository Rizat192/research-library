"""Import the official Claude Code documentation from code.claude.com/docs/llms.txt.

Builds two clean, deterministic outputs from Anthropic's official Markdown endpoints:
1. 10 logical book chapters in research-kb (source_type='book', extraction_method='book_markdown',
   tags=['claude-code', 'agents']) with clean Markdown, uniform pipe tables, balanced code fences,
   and intact links.
2. A publication-grade book PDF in bookshelf/claude-code-docs.pdf with a custom cover,
   syntax-highlighted code blocks, styled callouts, working offline internal PDF page-jump links,
   subtle page numbers, and 2-level TOC bookmarks matching the 10 indexed chapters 1-to-1.
"""

from __future__ import annotations

import html
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
import pymupdf
from markdown_it import MarkdownIt
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import TextLexer, get_lexer_by_name
from pygments.util import ClassNotFound

from research_kb.config import HTTP_USER_AGENT, ROOT_DIR
from research_kb.models import CleanedPaper, PaperMeta

LLMS_TXT_URL = "https://code.claude.com/docs/llms.txt"
BOOK_TITLE = "Claude Code Documentation"
PDF_FILENAME = "claude-code-docs.pdf"
DEFAULT_PUBLISHED = "2026-12-20"
BOOKSHELF_DIR = ROOT_DIR / "bookshelf"
CACHE_DIR = ROOT_DIR / ".cache" / "claude-code-docs"

_INTERNAL_LINK_PREFIX = "https://rkb-internal.local/"
_SKIP_SLUGS = {"changelog"}
_DOC_URL_RE = re.compile(r"^https?://code\.claude\.com/docs/(?:en/)?([a-zA-Z0-9_/\-]+?)(?:\.md|\.html)?(?:#(.*))?$")
_REL_DOC_RE = re.compile(r"^/(?:docs/)?(?:en/)?([a-zA-Z0-9_/\-]+?)(?:\.md|\.html)?(?:#(.*))?$")
_FRONTMATTER_RE = re.compile(r"\A---\r?\n.*?\r?\n---\r?\n?", re.DOTALL)
_DOC_INDEX_RE = re.compile(
    r"\A(?:>\s*##\s*Documentation Index\s*\r?\n(?:>.*\r?\n)*\r?\n*)+",
    re.IGNORECASE,
)
_LLMS_ITEM_RE = re.compile(r"-\s*\[([^\]]+)\]\((https://code\.claude\.com/docs/[^)\s]+\.md)\)(?::\s*(.*))?")

_AGENT_SDK_PART1_H4 = {"Agent SDK", "Build agents", "Core concepts", "Input and output", ""}

_CHAPTER_ORDER: list[tuple[str, str]] = [
    ("Getting Started & Core Concepts", "getting-started"),
    ("Platforms and Integrations", "platforms-and-integrations"),
    ("Code Review and Pull Requests", "code-review-and-pull-requests"),
    ("Agents, MCP, Skills & Automation", "agents-mcp-skills-automation"),
    ("Plugins and Marketplaces", "plugins-and-marketplaces"),
    ("Administration, Deployment & Security", "administration-deployment-security"),
    ("Configuration, Permissions & Environments", "configuration-permissions-environments"),
    ("CLI Reference & Glossary", "cli-reference-glossary"),
    ("Agent SDK: Core & Input/Output", "agent-sdk-core-io"),
    ("Agent SDK: Tools, Control & Deployment", "agent-sdk-tools-control"),
]


@dataclass
class DocPage:
    slug: str
    title: str
    url: str
    description: str
    h2: str
    h3: str
    h4: str


@dataclass
class ClaudeChapter:
    number: int
    title: str
    slug: str
    pages: list[DocPage] = field(default_factory=list)

    @property
    def paper_id(self) -> str:
        return f"claude-code-{self.number:02d}-{self.slug}"

    def record_title(self) -> str:
        return f"{BOOK_TITLE}, Ch. {self.number}: {self.title}"


def _is_html_document(raw: str) -> bool:
    head = (raw or "").lstrip()[:64].lower()
    return head.startswith(("<!doctype", "<html"))


def _slug_from_url(url: str) -> str:
    m = _DOC_URL_RE.match(url.strip())
    if m:
        return m.group(1).strip("/").replace("/", "__")
    path = urlparse(url).path.rstrip("/")
    name = path.rsplit("/", 1)[-1]
    return re.sub(r"\.(md|html)$", "", name) or "page"


def _canonical_slug(url_or_href: str) -> str | None:
    s = (url_or_href or "").strip()
    m = _DOC_URL_RE.match(s)
    if m:
        return m.group(1).strip("/").replace("/", "__")
    m = _REL_DOC_RE.match(s)
    if m:
        return m.group(1).strip("/").replace("/", "__")
    return None


def _assign_chapter_index(h2: str, h3: str, h4: str) -> int:
    h2l, h4l = h2.lower(), h4.lower()
    if h2l == "getting started":
        if "platform" in h4l or "integration" in h4l:
            return 2
        if "code review" in h4l or "pull request" in h4l:
            return 3
        return 1
    if h2l == "build with claude code":
        return 4
    if h2l == "plugins":
        return 5
    if h2l == "administration":
        return 6
    if h2l == "configuration":
        return 7
    if h2l in ("reference", "resources"):
        return 8
    if h2l == "agent sdk":
        return 9 if h4 in _AGENT_SDK_PART1_H4 else 10
    return 8


def fetch_and_parse_llms_txt(refresh: bool = False) -> list[ClaudeChapter]:
    """Fetch and parse code.claude.com/docs/llms.txt into 10 ordered chapters."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / "llms.txt"
    if not refresh and cache_file.is_file() and cache_file.stat().st_size > 1000:
        text = cache_file.read_text(encoding="utf-8", errors="replace")
    else:
        resp = httpx.get(
            LLMS_TXT_URL,
            headers={"User-Agent": HTTP_USER_AGENT},
            follow_redirects=True,
            timeout=30,
        )
        resp.raise_for_status()
        text = resp.text
        cache_file.write_text(text, encoding="utf-8")

    buckets: dict[int, list[DocPage]] = {i: [] for i in range(1, len(_CHAPTER_ORDER) + 1)}
    seen_urls: set[str] = set()
    cur_h2 = cur_h3 = cur_h4 = ""
    for line in text.splitlines():
        if line.startswith("## "):
            cur_h2, cur_h3, cur_h4 = line[3:].strip(), "", ""
        elif line.startswith("### "):
            cur_h3, cur_h4 = line[4:].strip(), ""
        elif line.startswith("#### "):
            cur_h4 = line[5:].strip()
        m = _LLMS_ITEM_RE.search(line)
        if not m:
            continue
        title, url, desc = m.group(1).strip(), m.group(2).strip(), (m.group(3) or "").strip()
        if url in seen_urls:
            continue
        seen_urls.add(url)
        slug = _slug_from_url(url)
        if slug in _SKIP_SLUGS:
            continue
        ch_idx = _assign_chapter_index(cur_h2, cur_h3, cur_h4)
        buckets[ch_idx].append(
            DocPage(
                slug=slug,
                title=title,
                url=url,
                description=desc,
                h2=cur_h2,
                h3=cur_h3,
                h4=cur_h4,
            )
        )

    chapters: list[ClaudeChapter] = []
    for num, (ch_title, ch_slug) in enumerate(_CHAPTER_ORDER, start=1):
        pages = buckets.get(num) or []
        if pages:
            chapters.append(ClaudeChapter(number=num, title=ch_title, slug=ch_slug, pages=pages))
    return chapters


def _fetch_one_page(page: DocPage, pages_dir: Path, refresh: bool) -> tuple[str, str]:
    target = pages_dir / f"{page.slug}.md"
    if not refresh and target.is_file() and target.stat().st_size > 20:
        return page.slug, target.read_text(encoding="utf-8", errors="replace")

    last_err: Exception | None = None
    for attempt in range(3):
        try:
            r = httpx.get(
                page.url,
                headers={"User-Agent": HTTP_USER_AGENT},
                follow_redirects=True,
                timeout=30,
            )
            r.raise_for_status()
            txt = r.text
            tmp = target.with_suffix(".md.part")
            tmp.write_text(txt, encoding="utf-8")
            tmp.replace(target)
            return page.slug, txt
        except Exception as exc:
            last_err = exc
            time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {page.url}: {last_err}")


def fetch_all_pages(
    chapters: list[ClaudeChapter],
    workers: int = 6,
    refresh: bool = False,
) -> dict[str, str]:
    """Download all documentation Markdown pages concurrently with local caching."""
    pages_dir = CACHE_DIR / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    all_pages = [p for ch in chapters for p in ch.pages]
    cached_count = sum(1 for p in all_pages if not refresh and (pages_dir / f"{p.slug}.md").is_file())
    print(f"Claude Code docs: {len(all_pages)} pages ({cached_count} cached), workers={workers}", flush=True)

    results: dict[str, str] = {}
    failed: list[str] = []
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(_fetch_one_page, p, pages_dir, refresh): p for p in all_pages}
        for fut in as_completed(futs):
            p = futs[fut]
            try:
                slug, txt = fut.result()
                results[slug] = txt
            except Exception as exc:
                print(f"  WARN: {p.slug}: {exc}", flush=True)
                failed.append(p.slug)
            done += 1
            if done % 40 == 0 or done == len(all_pages):
                print(f"  fetched {done}/{len(all_pages)} ({len(failed)} failed)", flush=True)
    if failed:
        print(f"  Skipped {len(failed)} unreachable pages: {failed[:5]}", flush=True)
    return results


# ── Markdown Normalization & KB Cleaning ──


def _normalize_pipe_table_block(lines: list[str]) -> list[str]:
    """Pad/trim Markdown pipe table rows to uniform column counts for audit-clean output."""
    if len(lines) < 2:
        return lines

    def split_row(ln: str) -> list[str]:
        s = ln.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|") and not s.endswith(r"\|"):
            s = s[:-1]
        cells = re.split(r"(?<!\\)\|", s)
        return [c.strip() for c in cells]

    parsed = [split_row(ln) for ln in lines]
    ncols = max(len(r) for r in parsed)
    if ncols <= 0:
        return lines

    out: list[str] = []
    for i, cells in enumerate(parsed):
        if len(cells) < ncols:
            fill = "---" if i == 1 else ""
            cells = cells + [fill] * (ncols - len(cells))
        elif len(cells) > ncols:
            cells = cells[: ncols - 1] + [" ".join(cells[ncols - 1 :])]
        if i == 1:
            norm_sep = []
            for c in cells:
                c_clean = c.strip()
                left = ":" if c_clean.startswith(":") else ""
                right = ":" if c_clean.endswith(":") else ""
                norm_sep.append(f"{left}---{right}")
            out.append("| " + " | ".join(norm_sep) + " |")
        else:
            out.append("| " + " | ".join(cells) + " |")
    return out


def _unescape_md_link_amps(text: str) -> str:
    return re.sub(r"\]\((https?://[^)\s]+)\)", lambda m: "](" + m.group(1).replace(r"\&", "&") + ")", text)


def _strip_frontmatter_and_index(raw: str) -> str:
    txt = raw.replace("\r\n", "\n").replace("\r", "\n")
    txt = _FRONTMATTER_RE.sub("", txt, count=1)
    txt = _DOC_INDEX_RE.sub("", txt.lstrip("\n"), count=1)
    # Remove Mintlify/HTML comment markers or dangling script/style tags outside fences
    txt = re.sub(r"<!--.*?-->", "", txt, flags=re.DOTALL)
    return txt.strip()


def clean_claude_doc_md(raw: str, page_title: str, for_kb: bool = True) -> tuple[str, str]:
    """Clean one official Claude Code .md page. Returns (lead_summary, cleaned_markdown)."""
    txt = _strip_frontmatter_and_index(raw)
    txt = _unescape_md_link_amps(txt)

    # Extract optional lead blockquote summary right under `# Title`
    lines = txt.splitlines()
    out_lines: list[str] = []
    lead_parts: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    saw_h1 = False
    capturing_lead = False
    i = 0

    while i < len(lines):
        ln = lines[i]
        stripped = ln.strip()

        # Track fenced code blocks accurately (handles 3+ backticks or tildes)
        fm = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
        if fm:
            marker, info = fm.group(1), fm.group(2)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                # Normalize info string to clean language identifier (strip title="..." etc.)
                lang = info.strip().split()[0] if info.strip() else ""
                lang = re.sub(r"[^a-zA-Z0-9_+\-#.]", "", lang)
                out_lines.append(f"{marker}{lang}" if lang else marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not info.strip():
                in_fence = False
                fence_char = ""
                fence_len = 0
                out_lines.append(marker)
            else:
                out_lines.append(ln)
            i += 1
            continue

        if in_fence:
            out_lines.append(ln)
            i += 1
            continue

        # Drop first `# Title` (re-emitted as `## <page_title>` by caller)
        if not saw_h1 and re.match(r"^#\s+", stripped):
            saw_h1 = True
            capturing_lead = True
            i += 1
            continue

        if capturing_lead:
            if not stripped:
                i += 1
                continue
            if stripped.startswith(">"):
                qtxt = stripped.lstrip(">").strip()
                if qtxt and not qtxt.startswith("[!") and not qtxt.startswith("[tab]"):
                    lead_parts.append(qtxt)
                i += 1
                continue
            capturing_lead = False

        # Normalize callouts & tab headers cleanly
        if stripped.startswith("> [tab] "):
            tab_label = stripped[len("> [tab] ") :].strip()
            out_lines.append(f"**{tab_label}**")
            i += 1
            continue
        m_alert = re.match(r"^>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$", stripped, re.IGNORECASE)
        if m_alert:
            kind = m_alert.group(1).title()
            rest = m_alert.group(2).strip()
            out_lines.append(f"> **{kind}:** {rest}" if rest else f"> **{kind}**")
            i += 1
            continue

        # Normalize Mintlify/GitHub HTML anchor/image artifacts in KB Markdown
        if for_kb and re.match(r"^<img\b[^>]*>$", stripped, re.IGNORECASE):
            i += 1
            continue

        # Normalize pipe tables as contiguous blocks
        if stripped.startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|[\s\-:|]+\|\s*$", lines[i + 1]):
            tbl_buf = [ln, lines[i + 1]]
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                tbl_buf.append(lines[i])
                i += 1
            out_lines.extend(_normalize_pipe_table_block(tbl_buf))
            continue

        # Shift headings down by 1 (## -> ###, ### -> ####, cap at ####) for chapter hierarchy
        if for_kb:
            hm = re.match(r"^(#{1,6})\s+(.+)$", stripped)
            if hm:
                hashes, htext = hm.group(1), hm.group(2).strip()
                # Avoid audit 'empty heading' / trailing hash clutter
                htext = re.sub(r"\s+#+$", "", htext).strip()
                if htext:
                    lvl = min(4, max(3, len(hashes) + 1))
                    out_lines.append(f"{'#' * lvl} {htext}")
                i += 1
                continue
        else:
            hm = re.match(r"^(#{1,6})\s+(.+)$", stripped)
            if hm:
                hashes, htext = hm.group(1), hm.group(2).strip()
                htext = re.sub(r"\s+#+$", "", htext).strip()
                if htext:
                    lvl = min(4, max(2, len(hashes)))
                    out_lines.append(f"{'#' * lvl} {htext}")
                i += 1
                continue

        # Strip leftover raw <div ...> / </div> / <br/> wrappers that break audit or markdown readers
        if for_kb and re.match(r"^</?(?:div|span|section|aside|details|summary|p|table|thead|tbody|tr|td|th)\b[^>]*>$", stripped, re.IGNORECASE):
            i += 1
            continue

        # Strip standalone horizontal rules (`---`) that can confuse frontmatter-like checks
        if stripped in ("---", "***", "___"):
            i += 1
            continue

        out_lines.append(ln)
        i += 1

    # Balance any unclosed code fence safely
    if in_fence:
        out_lines.append(fence_char * fence_len)

    cleaned = "\n".join(out_lines)
    # Remove excessive blank lines
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    lead = " ".join(lead_parts).strip()
    return lead, cleaned


def build_claude_code_papers(
    chapters: list[ClaudeChapter],
    raw_pages: dict[str, str],
    published: str = DEFAULT_PUBLISHED,
) -> list[CleanedPaper]:
    """Assemble the 10 chapter CleanedPaper objects ready for research-kb."""
    from research_kb.cleaner import assemble_cleaned_paper

    papers: list[CleanedPaper] = []
    for ch in chapters:
        body_parts: list[str] = []
        leads: list[str] = []
        for p in ch.pages:
            raw = raw_pages.get(p.slug)
            if not raw or _is_html_document(raw):
                continue
            lead, body = clean_claude_doc_md(raw, p.title, for_kb=True)
            if lead and len(leads) < 2:
                leads.append(lead)
            section_lines = [f"## {p.title}"]
            if lead:
                section_lines.append(lead)
            if body:
                section_lines.append(body)
            body_parts.append("\n\n".join(section_lines))

        if not body_parts:
            continue
        abstract = leads[0] if leads else f"Official Claude Code documentation — Chapter {ch.number}: {ch.title} ({len(ch.pages)} pages)."
        if ch.number == 1:
            abstract = f"{abstract} Release changelog: https://code.claude.com/docs/en/changelog"
        elif len(ch.pages) > 1 and len(abstract) < 220:
            topic_preview = ", ".join(p.title for p in ch.pages[:8])
            if len(ch.pages) > 8:
                topic_preview += f", and {len(ch.pages) - 8} more"
            abstract = f"{abstract} Covers: {topic_preview}."

        first_url = ch.pages[0].url.replace(".md", "")
        meta = PaperMeta(
            paper_id=ch.paper_id,
            title=ch.record_title(),
            authors=["Anthropic"],
            published=published,
            venue=BOOK_TITLE,
            abstract=abstract[:1400],
            url=first_url,
            source_type="book",
            extraction_method="book_markdown",
            tags=["claude-code", "agents"],
        )
        papers.append(assemble_cleaned_paper(meta, "\n\n".join(body_parts), []))
    return papers


# ── Publication-Grade PDF Builder ──


def _highlight_code(code: str, lang: str, _attrs: Any = None) -> str:
    clean_lang = (lang or "").strip().split()[0] if lang else ""
    try:
        lexer = get_lexer_by_name(clean_lang, stripall=False) if clean_lang else TextLexer(stripall=False)
    except ClassNotFound:
        lexer = TextLexer(stripall=False)
    formatter = HtmlFormatter(nowrap=True, noclasses=False)
    highlighted = highlight(code, lexer, formatter)
    lang_badge = f'<div class="code-lang">{html.escape(clean_lang)}</div>' if clean_lang else ""
    return f'<div class="code-block">{lang_badge}<pre><code>{highlighted}</code></pre></div>'


def _make_md_renderer() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False, "breaks": False, "highlight": _highlight_code})
    md.enable(["table", "strikethrough"])
    return md


def _rewrite_internal_doc_links_md(md_text: str, in_book_slugs: set[str]) -> str:
    def repl(m: re.Match[str]) -> str:
        lbl, href = m.group(1), m.group(2).strip()
        if href.startswith("#"):
            return m.group(0)
        parsed = urlparse(href)
        frag = f"#{parsed.fragment}" if parsed.fragment else ""
        base_href = href.split("#", 1)[0]
        slug = _canonical_slug(base_href)
        if slug and slug in in_book_slugs:
            return f"[{lbl}]({_INTERNAL_LINK_PREFIX}{slug}{frag})"
        if href.startswith("/"):
            return f"[{lbl}](https://code.claude.com{href})"
        return m.group(0)

    return re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", repl, md_text)


def _make_cover_html(chapter_count: int, page_count: int, published: str) -> str:
    pub_label = published[:7]
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  @page {{ size: 7.5in 10in; margin: 0; }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 7.5in;
    height: 10in;
    overflow: hidden;
    font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, 'Helvetica Neue', Arial, sans-serif;
    background: #141413;
    color: #faf9f5;
  }}
  .page {{
    position: relative;
    width: 7.5in;
    height: 10in;
    padding: 0.85in 0.78in 0.78in;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    background: linear-gradient(155deg, #1b1a18 0%, #141413 52%, #0e0e0d 100%);
    overflow: hidden;
  }}
  .art {{
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    pointer-events: none;
  }}
  .top-bar {{
    position: relative;
    z-index: 2;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }}
  .wordmark {{
    display: inline-flex;
    align-items: center;
    gap: 10px;
    font-size: 13pt;
    font-weight: 600;
    letter-spacing: -0.01em;
    color: #faf9f5;
  }}
  .dot {{
    width: 11px;
    height: 11px;
    border-radius: 50%;
    background: #d97757;
    box-shadow: 0 0 0 4px rgba(217,119,87,0.18);
  }}
  .edition-pill {{
    font-family: Consolas, ui-monospace, monospace;
    font-size: 9pt;
    font-weight: 600;
    letter-spacing: 0.06em;
    color: #f3c4b3;
    border: 1px solid rgba(217,119,87,0.45);
    background: rgba(217,119,87,0.12);
    padding: 5px 12px;
    border-radius: 999px;
  }}
  .hero {{
    position: relative;
    z-index: 2;
    margin-top: 1.5in;
  }}
  .kicker {{
    font-family: Consolas, ui-monospace, monospace;
    font-size: 9.5pt;
    text-transform: uppercase;
    letter-spacing: 0.14em;
    color: #d97757;
    margin-bottom: 18px;
  }}
  h1 {{
    font-size: 46pt;
    font-weight: 700;
    line-height: 1.03;
    letter-spacing: -0.035em;
    color: #faf9f5;
    margin-bottom: 22px;
  }}
  .subtitle {{
    font-size: 14pt;
    line-height: 1.48;
    color: #b5b2a8;
    max-width: 5.2in;
  }}
  .accent-rule {{
    width: 78px;
    height: 4px;
    background: linear-gradient(90deg, #d97757 0%, #e9a385 100%);
    border-radius: 2px;
    margin-top: 32px;
  }}
  .footer {{
    position: relative;
    z-index: 2;
    border-top: 1px solid rgba(250,249,245,0.14);
    padding-top: 18px;
    display: flex;
    align-items: flex-end;
    justify-content: space-between;
  }}
  .authors {{
    font-size: 12pt;
    font-weight: 600;
    color: #faf9f5;
  }}
  .meta-line {{
    font-family: Consolas, ui-monospace, monospace;
    font-size: 9.2pt;
    color: #8f8c82;
    margin-top: 4px;
  }}
  .right-meta {{
    text-align: right;
    font-family: Consolas, ui-monospace, monospace;
    font-size: 9.2pt;
    color: #8f8c82;
    line-height: 1.55;
  }}
  .right-meta strong {{
    color: #d97757;
    font-weight: 700;
  }}
</style>
</head>
<body>
  <div class="page">
    <svg class="art" viewBox="0 0 750 1000" fill="none" xmlns="http://www.w3.org/2000/svg">
      <g stroke="rgba(250,249,245,0.045)" stroke-width="1">
        <path d="M0 160 H750 M0 300 H750 M0 440 H750 M0 580 H750 M0 720 H750 M0 860 H750"/>
        <path d="M125 0 V1000 M250 0 V1000 M375 0 V1000 M500 0 V1000 M625 0 V1000"/>
      </g>
      <circle cx="620" cy="220" r="170" stroke="rgba(217,119,87,0.18)" stroke-width="1.5"/>
      <circle cx="620" cy="220" r="105" stroke="rgba(217,119,87,0.12)" stroke-width="1"/>
      <g stroke="rgba(217,119,87,0.28)" stroke-width="1.75">
        <path d="M620 175 V265 M575 220 H665 M588 188 L652 252 M652 188 L588 252"/>
      </g>
      <path d="M-20 800 C 180 710, 350 860, 560 720 C 660 655, 720 675, 780 610" stroke="rgba(217,119,87,0.38)" stroke-width="2.2"/>
      <path d="M-20 842 C 190 748, 360 895, 570 760 C 670 695, 725 710, 780 652" stroke="rgba(250,249,245,0.16)" stroke-width="1.5"/>
      <circle cx="240" cy="765" r="4.5" fill="#d97757"/>
      <circle cx="515" cy="744" r="4.5" fill="#faf9f5" fill-opacity="0.7"/>
    </svg>

    <div>
      <div class="top-bar">
        <div class="wordmark"><span class="dot"></span><span>Anthropic</span></div>
        <span class="edition-pill">{pub_label}</span>
      </div>
      <div class="hero">
        <div class="kicker">Official Reference Manual</div>
        <h1>Claude Code<br>Documentation</h1>
        <p class="subtitle">Agentic coding in the terminal, IDE, desktop, and web — workflows, skills, subagents, hooks, MCP, plugins, security, and the Agent SDK.</p>
        <div class="accent-rule"></div>
      </div>
    </div>

    <div class="footer">
      <div>
        <div class="authors">Anthropic Docs</div>
        <div class="meta-line">code.claude.com/docs</div>
      </div>
      <div class="right-meta">
        <div><strong>{chapter_count} Chapters</strong> · {page_count} Docs</div>
        <div>Snapshot {published}</div>
      </div>
    </div>
  </div>
</body>
</html>
"""


def _build_chapter_css() -> str:
    pygments_css = HtmlFormatter(style="friendly").get_style_defs(".code-block")
    return f"""
  @page {{
    size: 7.5in 10in;
    margin: 0.62in 0.56in 0.66in 0.56in;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    background: #ffffff;
    color: #18181b;
    font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, 'Helvetica Neue', Arial, sans-serif;
    font-size: 9.5pt;
    line-height: 1.5;
    margin: 0;
    padding: 0;
    overflow: visible;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }}
  ::-webkit-scrollbar {{ display: none; width: 0; height: 0; }}
  .ch-cover {{
    border-top: 4px solid #d97757;
    padding: 20pt 0 18pt;
    margin-bottom: 18pt;
    border-bottom: 1px solid #e4e4e7;
    break-after: avoid;
  }}
  .ch-kicker {{
    font-family: Consolas, ui-monospace, monospace;
    font-size: 8.5pt;
    text-transform: uppercase;
    letter-spacing: 0.12em;
    color: #c25b39;
    margin-bottom: 6pt;
  }}
  .ch-cover h1 {{
    font-size: 24pt;
    font-weight: 700;
    letter-spacing: -0.025em;
    color: #09090b;
    margin: 0 0 8pt;
    line-height: 1.15;
  }}
  .ch-toc {{
    margin-top: 10pt;
    padding-left: 16pt;
    color: #52525b;
    font-size: 8.7pt;
    columns: 2;
    column-gap: 18pt;
  }}
  .ch-toc li {{ margin: 2pt 0; break-inside: avoid; }}
  .doc-section {{
    margin-top: 22pt;
    padding-top: 12pt;
    border-top: 1px solid #e4e4e7;
  }}
  .doc-section:first-of-type {{
    margin-top: 0;
    border-top: none;
    padding-top: 0;
  }}
  h1.doc-title {{
    font-size: 17pt;
    font-weight: 700;
    letter-spacing: -0.02em;
    color: #09090b;
    margin: 0 0 6pt;
    break-after: avoid;
  }}
  .doc-lead {{
    color: #52525b;
    font-size: 9.8pt;
    border-left: 3px solid #d97757;
    padding: 4pt 10pt;
    background: #fafaf9;
    margin: 6pt 0 12pt;
    border-radius: 0 4px 4px 0;
  }}
  h2 {{
    font-size: 12.8pt;
    font-weight: 650;
    color: #18181b;
    margin: 14pt 0 6pt;
    padding-bottom: 2.5pt;
    border-bottom: 1px solid #f0f0f2;
    break-after: avoid;
  }}
  h3 {{ font-size: 10.6pt; font-weight: 650; color: #27272a; margin: 11pt 0 4pt; break-after: avoid; }}
  h4 {{ font-size: 9.6pt; font-weight: 600; color: #3f3f46; margin: 9pt 0 3pt; break-after: avoid; }}
  p {{ margin: 0 0 7pt; overflow-wrap: break-word; }}
  ul, ol {{ margin: 0 0 8pt; padding-left: 18pt; }}
  li {{ margin: 2.5pt 0; }}
  a {{ color: #b44f2e; text-decoration: none; }}
  blockquote {{
    margin: 8pt 0;
    padding: 6pt 10pt;
    border-left: 2.5px solid #a1a1aa;
    background: #f8fafc;
    color: #3f3f46;
    font-size: 9pt;
    border-radius: 0 4px 4px 0;
    break-inside: avoid;
  }}
  blockquote p:last-child {{ margin-bottom: 0; }}
  code {{
    font-family: Consolas, 'Cascadia Mono', ui-monospace, monospace;
    font-size: 8.3pt;
    background: #f4f4f5;
    padding: 1pt 3pt;
    border-radius: 3px;
    color: #18181b;
  }}
  .code-block {{
    margin: 8pt 0;
    border: 1px solid #e4e4e7;
    border-radius: 6px;
    background: #f8fafc;
    overflow: hidden;
    break-inside: avoid;
  }}
  .code-lang {{
    font-family: Consolas, ui-monospace, monospace;
    font-size: 7.2pt;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: #71717a;
    background: #f1f5f9;
    border-bottom: 1px solid #e4e4e7;
    padding: 2pt 8pt;
  }}
  .code-block pre {{
    margin: 0;
    padding: 7pt 9pt;
    white-space: pre-wrap;
    word-break: break-word;
    font-family: Consolas, 'Cascadia Mono', ui-monospace, monospace;
    font-size: 7.7pt;
    line-height: 1.4;
    background: transparent;
    border: none;
  }}
  .code-block pre code {{
    background: transparent;
    padding: 0;
    font-size: inherit;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    margin: 8pt 0;
    font-size: 8.3pt;
    break-inside: avoid;
  }}
  th, td {{
    border: 1px solid #d4d4d8;
    padding: 4pt 6pt;
    text-align: left;
    vertical-align: top;
    overflow-wrap: break-word;
  }}
  th {{
    background: #f4f4f5;
    font-weight: 600;
    color: #18181b;
  }}
  img {{ max-width: 100%; height: auto; }}
  {pygments_css}
"""


def _render_chapter_html(
    md: MarkdownIt,
    ch: ClaudeChapter,
    ch_pages: list[DocPage],
    raw_pages: dict[str, str],
    in_book_slugs: set[str],
    css: str,
) -> str:
    items = "".join(
        f'<li><a href="{_INTERNAL_LINK_PREFIX}{html.escape(x.slug)}">{html.escape(x.title)}</a></li>'
        for x in ch_pages
    )
    sections_html: list[str] = [
        f'<div class="ch-cover">'
        f'<div class="ch-kicker">Chapter {ch.number}</div>'
        f'<h1>{html.escape(ch.title)}</h1>'
        f'<ol class="ch-toc">{items}</ol>'
        f'</div>'
    ]
    if ch.number == 1:
        sections_html.append(
            '<p class="doc-lead">For chronological release notes, see the live '
            '<a href="https://code.claude.com/docs/en/changelog">Claude Code Changelog</a>.</p>'
        )
    for p in ch_pages:
        lead, body = clean_claude_doc_md(raw_pages[p.slug], p.title, for_kb=False)
        body = _rewrite_internal_doc_links_md(body, in_book_slugs)
        lead_html = (
            f'<div class="doc-lead">{md.renderInline(_rewrite_internal_doc_links_md(lead, in_book_slugs))}</div>'
            if lead
            else ""
        )
        sections_html.append(
            f'<section class="doc-section">'
            f'<h1 class="doc-title">{html.escape(p.title)}</h1>'
            f'{lead_html}'
            f'{md.render(body)}'
            f'</section>'
        )
    joined = "\n".join(sections_html)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{html.escape(ch.record_title())}</title>
<style>{css}</style>
</head>
<body>
  {joined}
</body>
</html>
"""


def build_claude_code_pdf(
    chapters: list[ClaudeChapter],
    raw_pages: dict[str, str],
    out_pdf: Path = BOOKSHELF_DIR / PDF_FILENAME,
    published: str = DEFAULT_PUBLISHED,
    workers: int = 4,
) -> dict[str, Any]:
    """Render all Claude Code documentation chapters (1 HTML per chapter = 11 Chrome calls) to a single offline PDF."""
    from research_kb.book_sklearn import _find_browser, _make_local_server, _render_html_to_pdf

    browser = _find_browser()
    print_dir = CACHE_DIR / "print_build"
    pdf_parts_dir = print_dir / "pdfs"
    if print_dir.exists():
        shutil.rmtree(print_dir)
    pdf_parts_dir.mkdir(parents=True, exist_ok=True)

    valid_by_ch: list[tuple[ClaudeChapter, list[DocPage]]] = []
    in_book_slugs: set[str] = set()
    for ch in chapters:
        ch_pages = [p for p in ch.pages if p.slug in raw_pages and not _is_html_document(raw_pages[p.slug])]
        if ch_pages:
            valid_by_ch.append((ch, ch_pages))
            in_book_slugs.update(p.slug for p in ch_pages)

    total_docs = len(in_book_slugs)
    css = _build_chapter_css()
    md = _make_md_renderer()

    cover_html = print_dir / "cover.html"
    cover_html.write_text(_make_cover_html(len(valid_by_ch), total_docs, published), encoding="utf-8")

    # (label, html_name, out_part_pdf, chapter_obj_or_None, ch_pages)
    render_jobs: list[tuple[str, str, Path, ClaudeChapter | None, list[DocPage]]] = [
        ("cover", "cover.html", pdf_parts_dir / "000_cover.pdf", None, [])
    ]
    for ch, ch_pages in valid_by_ch:
        hname = f"ch{ch.number:02d}.html"
        out_part = pdf_parts_dir / f"ch{ch.number:02d}.pdf"
        ch_html = _render_chapter_html(md, ch, ch_pages, raw_pages, in_book_slugs, css)
        (print_dir / hname).write_text(ch_html, encoding="utf-8")
        render_jobs.append((ch.title, hname, out_part, ch, ch_pages))

    print(f"Rendering {len(render_jobs)} batched PDF parts ({total_docs} docs) with {Path(browser).name} ({workers} workers) ...", flush=True)
    srv = _make_local_server(print_dir, print_dir)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        done = 0
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {
                ex.submit(_render_html_to_pdf, browser, f"http://127.0.0.1:{port}/__print__/{hname}", out_p, 180): lbl
                for lbl, hname, out_p, _, _ in render_jobs
            }
            for fut in as_completed(futs):
                lbl = futs[fut]
                fut.result()
                done += 1
                print(f"  rendered {done}/{len(render_jobs)}: {lbl}", flush=True)
    finally:
        srv.shutdown()
        srv.server_close()

    # Merge PDFs and record exact 0-based page range per chapter
    merged = pymupdf.open()
    ch_ranges: list[tuple[ClaudeChapter, list[DocPage], int, int]] = []
    for _, _, out_p, ch, ch_pages in render_jobs:
        start_0 = len(merged)
        with pymupdf.open(str(out_p)) as src:
            merged.insert_pdf(src)
        end_0 = len(merged)
        if ch is not None:
            ch_ranges.append((ch, ch_pages, start_0, end_0))

    # Build 2-level TOC and map each doc slug -> monotonic 0-based start page within its chapter
    slug_to_page: dict[str, int] = {}
    toc_entries: list[list[Any]] = []
    for ch, ch_pages, start_0, end_0 in ch_ranges:
        toc_entries.append([1, ch.title, start_0 + 1])
        cursor = start_0
        for p in ch_pages:
            probe = p.title[:55].strip()
            found = cursor
            if probe:
                for cand in range(cursor, end_0):
                    hits = merged[cand].search_for(probe)
                    if hits:
                        # Prefer body page over Ch. cover TOC link on the first page when doc is not first
                        if cand == start_0 and p is not ch_pages[0] and len(hits) == 1 and cand + 1 < end_0:
                            continue
                        found = cand
                        break
            slug_to_page[p.slug] = found
            cursor = found
            toc_entries.append([2, p.title, found + 1])

    # Rewrite internal doc links to offline LINK_GOTO jumps; convert any stray localhost links to code.claude.com
    internal_fixed = 0
    external_fixed = 0
    for pno in range(len(merged)):
        pg = merged[pno]
        for lk in list(pg.get_links()):
            uri = lk.get("uri") or ""
            if not uri:
                continue
            rect = lk.get("from")
            if uri.startswith(_INTERNAL_LINK_PREFIX):
                rest = uri[len(_INTERNAL_LINK_PREFIX) :]
                slug_part, _frag = (rest.split("#", 1) + [""])[:2]
                slug_part = unquote(slug_part).strip("/")
                target_pno = slug_to_page.get(slug_part)
                pg.delete_link(lk)
                if target_pno is not None:
                    pg.insert_link({
                        "kind": pymupdf.LINK_GOTO,
                        "from": rect,
                        "page": target_pno,
                        "to": pymupdf.Point(0, 0),
                    })
                    internal_fixed += 1
                else:
                    clean_path = slug_part.replace("__", "/")
                    pg.insert_link({
                        "kind": pymupdf.LINK_URI,
                        "from": rect,
                        "uri": f"https://code.claude.com/docs/en/{clean_path}",
                    })
                    external_fixed += 1
            elif uri.startswith(("http://127.0.0.1:", "http://localhost:")):
                parsed = urlparse(uri)
                path_clean = unquote(parsed.path).lstrip("/")
                if path_clean.startswith("__print__/"):
                    path_clean = path_clean[len("__print__/") :]
                pg.delete_link(lk)
                pg.insert_link({
                    "kind": pymupdf.LINK_URI,
                    "from": rect,
                    "uri": f"https://code.claude.com/docs/en/{path_clean}",
                })
                external_fixed += 1

    # Subtle page numbers (skip cover)
    for pno in range(1, len(merged)):
        pg = merged[pno]
        rect = pg.rect
        pg.insert_textbox(
            pymupdf.Rect(0, rect.height - 32, rect.width, rect.height - 14),
            str(pno + 1),
            fontsize=8.2,
            fontname="helv",
            color=(0.48, 0.48, 0.52),
            align=pymupdf.TEXT_ALIGN_CENTER,
        )

    merged.set_toc(toc_entries)
    merged.set_metadata({
        "title": BOOK_TITLE,
        "author": "Anthropic",
        "subject": f"Official Claude Code Documentation ({total_docs} pages, snapshot {published})",
        "creationDate": f"D:{published.replace('-', '')}000000Z",
    })

    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    tmp_pdf = out_pdf.with_suffix(".pdf.tmp")
    merged.save(str(tmp_pdf), deflate=True, garbage=3)
    page_count = len(merged)
    merged.close()
    tmp_pdf.replace(out_pdf)

    size_mb = out_pdf.stat().st_size / (1024 * 1024)
    print(
        f"Saved PDF: {out_pdf} ({page_count} pages, {size_mb:.1f} MB, {len(toc_entries)} TOC entries, "
        f"{internal_fixed} internal GOTO links, {external_fixed} fallback external)",
        flush=True,
    )
    return {
        "pdf_path": str(out_pdf),
        "pages": page_count,
        "size_mb": round(size_mb, 2),
        "toc_entries": len(toc_entries),
        "internal_links": internal_fixed,
    }


def import_claude_code_book(
    published: str = DEFAULT_PUBLISHED,
    build_pdf: bool = True,
    ingest_kb: bool = True,
    workers: int = 6,
    refresh: bool = False,
) -> dict[str, Any]:
    """Download Claude Code docs, ingest 10 chapters into research-kb, and build bookshelf/claude-code-docs.pdf."""
    chapters = fetch_and_parse_llms_txt(refresh=refresh)
    raw_pages = fetch_all_pages(chapters, workers=workers, refresh=refresh)

    ingested_ids: list[str] = []
    if ingest_kb:
        from research_kb.config import load_topic_definitions
        from research_kb.pipeline import _write_paper_artifacts
        from research_kb.store import ResearchStore
        from research_kb.topics import rebuild_index_and_topics

        papers = build_claude_code_papers(chapters, raw_pages, published=published)
        store = ResearchStore()
        for paper in papers:
            _, _, card_text = _write_paper_artifacts(paper, force_card=False)
            store.upsert_paper(paper, card_text, compute_embeddings=True)
            ingested_ids.append(paper.meta.paper_id)
            print(f"OK [{paper.meta.paper_id}] {paper.meta.title} (~{paper.meta.est_tokens:,} tok)", flush=True)
        store.rebuild_citations()
        rebuild_index_and_topics(store.list_papers(limit=100000), topic_defs=load_topic_definitions())

    pdf_info: dict[str, Any] = {}
    if build_pdf:
        pdf_info = build_claude_code_pdf(
            chapters,
            raw_pages,
            out_pdf=BOOKSHELF_DIR / PDF_FILENAME,
            published=published,
            workers=min(workers, 4),
        )
    return {"chapters": len(chapters), "docs": len(raw_pages), "ingested_ids": ingested_ids, "pdf": pdf_info}
