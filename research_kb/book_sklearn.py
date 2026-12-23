"""Import the official scikit-learn User Guide from its offline Sphinx HTML archive.

Builds two outputs from the single authoritative HTML source (zero lossy LaTeX/PDF round-trips):
1. 15 clean Markdown chapters in research-kb (source_type='book', extraction_method='book_markdown',
   tag='scikit-learn') with intact MathJax LaTeX, uniform pipe tables, Python code blocks,
   references, and local PNG figures for get_paper_figure().
2. A publication-grade book PDF in bookshelf/scikit-learn-<version>-user-guide.pdf with an
   official-logo cover, headless-Chrome MathJax rendering, subtle page numbers, and exact
   embedded PDF TOC bookmarks matching the 15 indexed chapters 1-to-1.
"""

from __future__ import annotations

import json
import posixpath
import re
import shutil
import subprocess
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
import pymupdf
from bs4 import BeautifulSoup, NavigableString, Tag

from research_kb.config import HTTP_USER_AGENT, ROOT_DIR
from research_kb.figures import FIGURES_DIR
from research_kb.models import CleanedPaper, PaperMeta

DEFAULT_VERSION = "1.10.0"
DEFAULT_PUBLISHED = "2026-12-09"
DOCS_ZIP_URL = "https://scikit-learn.org/{minor}/_downloads/scikit-learn-docs.zip"
BOOKSHELF_DIR = ROOT_DIR / "bookshelf"
CACHE_ROOT = ROOT_DIR / ".cache"

_HEADING_NUM_RE = re.compile(r"^\d+(?:\.\d+)*\.?\s+")
_SKIP_CLASSES = {
    "headerlink",
    "copybtn",
    "prev-next-area",
    "sphx-glr-download",
    "sphx-glr-download-link-note",
    "sphx-glr-signature",
    "sphx-glr-footer",
    "bd-header-article",
    "bd-footer-article",
    "toctree-wrapper",
}
_SKIP_TAGS = {"nav", "footer", "script", "style", "button", "noscript", "form"}
_CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


def _minor_version(version: str) -> str:
    parts = (version or DEFAULT_VERSION).strip().split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else parts[0]


def _book_title(version: str) -> str:
    return f"Scikit-Learn {_minor_version(version)} User Guide"


def _slugify(text: str, max_len: int = 44) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:max_len].strip("-") or "chapter"


@dataclass
class SklearnChapter:
    number: int
    title: str
    slug: str
    intro_href: str
    subpages: list[tuple[str, str]] = field(default_factory=list)

    @property
    def paper_id(self) -> str:
        return f"sklearn-{self.number:02d}-{self.slug}"

    def record_title(self, book_title: str) -> str:
        return f"{book_title}, Ch. {self.number}: {self.title}"


# ── Download & Extraction ──


def download_and_extract_docs(version: str = DEFAULT_VERSION, cache_root: Path = CACHE_ROOT) -> Path:
    """Download the official offline HTML docs ZIP and extract it; returns the folder containing user_guide.html."""
    minor = _minor_version(version)
    work_dir = cache_root / f"sklearn-{minor}"
    zip_path = work_dir / "scikit-learn-docs.zip"
    html_dir = work_dir / "html"
    work_dir.mkdir(parents=True, exist_ok=True)

    # Check if already extracted
    existing = _find_docs_root(html_dir)
    if existing is not None:
        return existing

    if not zip_path.is_file() or zip_path.stat().st_size < 1_000_000:
        url = DOCS_ZIP_URL.format(minor=minor)
        tmp_zip = zip_path.with_suffix(".zip.part")
        print(f"Downloading {url} ...", flush=True)
        headers = {"User-Agent": HTTP_USER_AGENT}
        with httpx.stream("GET", url, headers=headers, follow_redirects=True, timeout=120) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or 0)
            written = 0
            last_pct = -1
            with tmp_zip.open("wb") as fp:
                for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    fp.write(chunk)
                    written += len(chunk)
                    if total > 0:
                        pct = int(written * 100 / total)
                        if pct >= last_pct + 20:
                            last_pct = pct
                            print(f"  {pct}% ({written / 1e6:.1f} / {total / 1e6:.1f} MB)", flush=True)
        if written < 1_000_000:
            tmp_zip.unlink(missing_ok=True)
            raise RuntimeError(f"Downloaded archive is unexpectedly small ({written} bytes)")
        tmp_zip.replace(zip_path)
        print(f"Downloaded {zip_path.name} ({zip_path.stat().st_size / 1e6:.1f} MB)", flush=True)

    if html_dir.exists():
        shutil.rmtree(html_dir)
    html_dir.mkdir(parents=True, exist_ok=True)
    print(f"Extracting {zip_path.name} ...", flush=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        root_res = html_dir.resolve()
        for info in zf.infolist():
            target = (root_res / info.filename).resolve()
            if not target.is_relative_to(root_res):
                continue
            zf.extract(info, root_res)

    docs_root = _find_docs_root(html_dir)
    if docs_root is None:
        raise FileNotFoundError(f"user_guide.html not found after extracting {zip_path}")
    return docs_root


def _find_docs_root(html_dir: Path) -> Path | None:
    if not html_dir.is_dir():
        return None
    if (html_dir / "user_guide.html").is_file():
        return html_dir
    for child in html_dir.iterdir():
        if child.is_dir() and (child / "user_guide.html").is_file():
            return child
    return None


# ── User Guide TOC Parsing ──


def _strip_leading_num(text: str) -> str:
    return _HEADING_NUM_RE.sub("", re.sub(r"\s+", " ", (text or "")).strip()).strip()


def _base_href(href: str) -> str:
    return (href or "").split("#", 1)[0].strip()


def parse_user_guide_toc(docs_dir: Path) -> list[SklearnChapter]:
    """Parse the 15 ordered chapters and their unique subpage HTML files from user_guide.html."""
    ug_path = docs_dir / "user_guide.html"
    soup = BeautifulSoup(ug_path.read_text(encoding="utf-8", errors="replace"), "lxml")
    article = soup.select_one("article.bd-article") or soup.select_one("main") or soup
    top_lis = article.select("div.toctree-wrapper > ul > li")
    if not top_lis:
        raise RuntimeError("Could not locate top-level toctree items in user_guide.html")

    chapters: list[SklearnChapter] = []
    for idx, li in enumerate(top_lis, start=1):
        a = li.find("a", recursive=False)
        if not a or not a.get("href"):
            continue
        raw_title = a.get_text(" ", strip=True)
        clean_title = _strip_leading_num(raw_title)
        intro_href = _base_href(a["href"])
        if not intro_href or not intro_href.endswith(".html"):
            continue

        seen_files: set[str] = {intro_href}
        subpages: list[tuple[str, str]] = []
        for sub_a in li.select(":scope > ul > li > a"):
            href = _base_href(sub_a.get("href") or "")
            if not href or not href.endswith(".html") or href in seen_files:
                continue
            seen_files.add(href)
            sub_title = re.sub(r"\s+", " ", sub_a.get_text(" ", strip=True)).strip()
            subpages.append((sub_title, href))

        chapters.append(
            SklearnChapter(
                number=idx,
                title=clean_title,
                slug=_slugify(clean_title),
                intro_href=intro_href,
                subpages=subpages,
            )
        )
    return chapters


# ── Sphinx HTML -> Clean Research-KB Markdown ──


def _unwrap_display_math(raw: str) -> str:
    s = (raw or "").strip()
    if s.startswith(r"\[") and s.endswith(r"\]"):
        s = s[2:-2].strip()
    elif s.startswith("$$") and s.endswith("$$") and len(s) > 4:
        s = s[2:-2].strip()
    return s


def _unwrap_inline_math(raw: str) -> str:
    s = (raw or "").strip()
    if s.startswith(r"\(") and s.endswith(r"\)"):
        s = s[2:-2].strip()
    elif s.startswith("$") and s.endswith("$") and len(s) > 2:
        s = s[1:-1].strip()
    return re.sub(r"\s+", " ", s)


def _inline_md(node: Tag | NavigableString) -> str:
    if isinstance(node, NavigableString):
        return str(node).replace("\xa0", " ")
    if not isinstance(node, Tag):
        return ""
    classes = set(node.get("class") or [])
    if node.name in _SKIP_TAGS or classes & _SKIP_CLASSES:
        return ""
    if node.name == "span" and "math" in classes:
        tex = _unwrap_inline_math(node.get_text())
        return f"${tex}$" if tex else ""
    if node.name == "code":
        txt = node.get_text().replace("\xa0", " ").strip()
        if not txt:
            return ""
        if "`" in txt:
            return f"`` {txt} ``"
        return f"`{txt}`"
    if node.name == "br":
        return " "
    if node.name in ("strong", "b"):
        inner = "".join(_inline_md(c) for c in node.children).strip()
        return f"**{inner}**" if inner else ""
    if node.name in ("em", "i"):
        inner = "".join(_inline_md(c) for c in node.children).strip()
        return f"*{inner}*" if inner else ""
    if node.name == "a":
        inner = "".join(_inline_md(c) for c in node.children).strip()
        href = (node.get("href") or "").strip()
        if not inner:
            return ""
        if href.startswith(("http://", "https://")) and not inner.startswith("http"):
            return f"[{inner}]({href})"
        return inner
    if node.name == "sup":
        inner = "".join(_inline_md(c) for c in node.children).strip()
        return f"^{inner}" if inner else ""
    if node.name == "sub":
        inner = "".join(_inline_md(c) for c in node.children).strip()
        return f"_{inner}" if inner else ""
    return "".join(_inline_md(c) for c in node.children)


def _clean_inline_ws(text: str) -> str:
    s = re.sub(r"[ \t\r\n]+", " ", (text or "").replace("\xa0", " ")).strip()
    s = re.sub(r"\s+([.,;:!?])", r"\1", s)
    return s


def _html_table_to_md(table: Tag) -> str:
    """Convert an HTML table into a uniform-width Markdown pipe table (handles rowspan & colspan)."""
    rows_tags = table.find_all("tr")
    if not rows_tags:
        return ""
    grid: list[list[str]] = []
    span_map: dict[tuple[int, int], str] = {}
    max_cols = 0

    for r_idx, tr in enumerate(rows_tags):
        row: list[str] = []
        c_idx = 0
        cells = tr.find_all(["th", "td"], recursive=False)
        for cell in cells:
            while (r_idx, c_idx) in span_map:
                row.append(span_map.pop((r_idx, c_idx)))
                c_idx += 1
            raw_txt = _clean_inline_ws("".join(_inline_md(ch) for ch in cell.children))
            raw_txt = raw_txt.replace("|", r"\|")
            try:
                colspan = max(1, int(cell.get("colspan") or 1))
            except ValueError:
                colspan = 1
            try:
                rowspan = max(1, int(cell.get("rowspan") or 1))
            except ValueError:
                rowspan = 1
            for cs in range(colspan):
                val = raw_txt if cs == 0 else ""
                row.append(val)
                for rs in range(1, rowspan):
                    span_map[(r_idx + rs, c_idx + cs)] = raw_txt if cs == 0 else ""
            c_idx += colspan
        while (r_idx, c_idx) in span_map:
            row.append(span_map.pop((r_idx, c_idx)))
            c_idx += 1
        if any(cell_txt.strip() for cell_txt in row):
            grid.append(row)
            max_cols = max(max_cols, len(row))

    if not grid or max_cols == 0:
        return ""
    norm = [r + [""] * (max_cols - len(r)) for r in grid]
    header = norm[0]
    if not any(header):
        header = [f"Col {i + 1}" for i in range(max_cols)]
        body_rows = norm
    else:
        body_rows = norm[1:]
    if not body_rows:
        return ""
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in range(max_cols)) + " |",
    ]
    for r in body_rows:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def _extract_code_block(node: Tag) -> str:
    classes = " ".join(node.get("class") or [])
    if node.parent and isinstance(node.parent, Tag):
        classes += " " + " ".join(node.parent.get("class") or [])
    pre = node.find("pre") if node.name != "pre" else node
    if not pre:
        return ""
    code = pre.get_text().replace("\xa0", " ").rstrip("\n")
    if not code.strip():
        return ""
    lang = "text"
    if any(k in classes for k in ("highlight-python", "highlight-pycon", "highlight-default", "highlight-pytb")):
        lang = "python"
    elif any(k in classes for k in ("highlight-bash", "highlight-console", "highlight-sh", "highlight-shell")):
        lang = "bash"
    elif "highlight-json" in classes:
        lang = "json"
    elif "highlight-yaml" in classes:
        lang = "yaml"
    return f"```{lang}\n{code}\n```"


def _resolve_doc_image(src: str, page_dir: Path, docs_dir: Path) -> Path | None:
    src = (src or "").strip().split("?", 1)[0].split("#", 1)[0]
    if not src or src.startswith(("http://", "https://", "data:")):
        return None
    if "_static/" in src and any(k in src.lower() for k in ("logo", "icon", "badge", "favicon")):
        return None
    cand = (page_dir / src).resolve()
    docs_res = docs_dir.resolve()
    if not cand.is_relative_to(docs_res) or not cand.is_file():
        return None
    if cand.suffix.lower() not in (".png", ".jpg", ".jpeg", ".svg", ".webp"):
        return None
    # Skip tiny decorative UI icons if raster
    if cand.stat().st_size < 1200 and cand.suffix.lower() != ".svg":
        return None
    return cand


def _extract_refs_from_topic(topic: Tag, refs_out: list[str]) -> bool:
    """If an aside.topic/div.admonition is a References block, harvest its entries and return True."""
    title_el = topic.select_one(":scope > p.topic-title, :scope > p.admonition-title")
    if not title_el:
        return False
    title_txt = title_el.get_text(" ", strip=True).lower()
    if "reference" not in title_txt:
        return False
    existing = set(refs_out)
    items = topic.select("li")
    if items:
        for li in items:
            txt = _clean_inline_ws(li.get_text(" ", strip=True))
            if txt and len(txt) >= 10 and txt not in existing:
                refs_out.append(txt)
                existing.add(txt)
    else:
        for p in topic.find_all("p"):
            if p is title_el:
                continue
            txt = _clean_inline_ws(p.get_text(" ", strip=True))
            if txt and len(txt) >= 10 and txt not in existing:
                refs_out.append(txt)
                existing.add(txt)
    return True


def html_page_to_markdown(
    html_text: str,
    page_dir: Path,
    docs_dir: Path,
    paper_id: str,
    figures_out: list[tuple[Path, str, str]],
    refs_out: list[str],
    heading_shift: int = 0,
) -> str:
    """Convert one scikit-learn Sphinx HTML page into clean Markdown."""
    soup = BeautifulSoup(html_text, "lxml")
    article = soup.select_one("article.bd-article") or soup.select_one("main")
    if not article:
        return ""

    # Drop Sphinx UI chrome up front
    for el in list(article.find_all(_SKIP_TAGS)):
        el.decompose()
    for el in list(article.find_all(class_=lambda c: bool(c and set(c if isinstance(c, list) else [c]) & _SKIP_CLASSES))):
        el.decompose()

    blocks: list[str] = []

    def emit_image(img: Tag, caption: str = "") -> None:
        img_path = _resolve_doc_image(img.get("src") or "", page_dir, docs_dir)
        if img_path is None:
            return
        cap = _clean_inline_ws(caption or img.get("alt") or "")
        n = len(figures_out) + 1
        figures_out.append((img_path, str(n), cap))
        head = f"*Fig. {n}: {cap}*" if cap else f"*Figure {n}*"
        blocks.append(f"{head}\n> *[image {n}: get_paper_figure('{paper_id}', {n})]*")

    def walk_container(parent: Tag) -> None:
        for child in parent.children:
            if not isinstance(child, Tag):
                continue
            classes = set(child.get("class") or [])
            if child.name in _SKIP_TAGS or classes & _SKIP_CLASSES:
                continue

            if child.name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                raw_lvl = int(child.name[1])
                if heading_shift == 0 and raw_lvl == 1:
                    continue  # chapter intro H1 becomes the record title
                lvl = min(4, max(2, raw_lvl + heading_shift))
                htxt = _clean_inline_ws("".join(_inline_md(c) for c in child.children)).rstrip("#").strip()
                if htxt:
                    blocks.append(f"{'#' * lvl} {htxt}")
                continue

            if child.name == "div" and "math" in classes:
                tex = _unwrap_display_math(child.get_text())
                if tex:
                    blocks.append(f"$$\n{tex}\n$$")
                continue

            if child.name in ("aside", "div") and ({"topic", "admonition", "note", "warning", "dropdown"} & classes):
                if _extract_refs_from_topic(child, refs_out):
                    continue
                title_el = child.select_one(":scope > p.topic-title, :scope > p.admonition-title")
                if title_el:
                    t = _clean_inline_ws(title_el.get_text(" ", strip=True))
                    if t:
                        blocks.append(f"> **{t}**")
                    title_el.decompose()
                # Process remaining content inline-cleanly
                sub_start = len(blocks)
                walk_container(child)
                # Keep note/warning callout content readable
                if "admonition" in classes or "note" in classes or "warning" in classes:
                    for idx in range(sub_start, len(blocks)):
                        blk = blocks[idx]
                        if not blk.startswith(("```", "$$", "|", "> ", "#", "*Fig")):
                            blocks[idx] = "\n".join(f"> {ln}" for ln in blk.splitlines())
                continue

            if child.name == "div" and "highlight" in classes:
                cb = _extract_code_block(child)
                if cb:
                    blocks.append(cb)
                continue

            if child.name == "pre":
                cb = _extract_code_block(child)
                if cb:
                    blocks.append(cb)
                continue

            if child.name == "table":
                md_tbl = _html_table_to_md(child)
                if md_tbl:
                    blocks.append(md_tbl)
                continue

            if child.name == "figure":
                cap_el = child.find("figcaption")
                cap_txt = _clean_inline_ws("".join(_inline_md(c) for c in cap_el.children)) if cap_el else ""
                imgs = child.find_all("img")
                if imgs:
                    for i_idx, im in enumerate(imgs):
                        emit_image(im, cap_txt if i_idx == 0 else "")
                elif cap_txt:
                    blocks.append(f"*{cap_txt}*")
                continue

            if child.name == "img":
                emit_image(child)
                continue

            if child.name == "p":
                imgs = child.find_all("img")
                txt = _clean_inline_ws("".join(_inline_md(c) for c in child.children))
                if txt:
                    blocks.append(txt)
                for im in imgs:
                    emit_image(im)
                continue

            if child.name in ("ul", "ol"):
                ordered = child.name == "ol"
                lines: list[str] = []
                for li_idx, li in enumerate(child.find_all("li", recursive=False), start=1):
                    # Extract direct text + nested lists compactly
                    item_parts: list[str] = []
                    nested_lines: list[str] = []
                    extra_blocks: list[str] = []
                    for lc in li.children:
                        if isinstance(lc, Tag) and lc.name in ("ul", "ol"):
                            for sub_li in lc.find_all("li", recursive=False):
                                stxt = _clean_inline_ws("".join(_inline_md(x) for x in sub_li.children))
                                if stxt:
                                    nested_lines.append(f"  - {stxt}")
                        elif isinstance(lc, Tag) and lc.name == "div" and "highlight" in (lc.get("class") or []):
                            cb = _extract_code_block(lc)
                            if cb:
                                extra_blocks.append(cb)
                        elif isinstance(lc, Tag) and lc.name == "div" and "math" in (lc.get("class") or []):
                            tex = _unwrap_display_math(lc.get_text())
                            if tex:
                                extra_blocks.append(f"$$\n{tex}\n$$")
                        elif isinstance(lc, Tag) and lc.name == "table":
                            mt = _html_table_to_md(lc)
                            if mt:
                                extra_blocks.append(mt)
                        else:
                            item_parts.append(_inline_md(lc))
                    line_txt = _clean_inline_ws(" ".join(item_parts))
                    if line_txt:
                        prefix = f"{li_idx}." if ordered else "-"
                        lines.append(f"{prefix} {line_txt}")
                    lines.extend(nested_lines)
                    if extra_blocks:
                        if lines:
                            blocks.append("\n".join(lines))
                            lines = []
                        blocks.extend(extra_blocks)
                if lines:
                    blocks.append("\n".join(lines))
                continue

            if child.name == "dl":
                for dt_or_dd in child.children:
                    if not isinstance(dt_or_dd, Tag):
                        continue
                    if dt_or_dd.name == "dt":
                        t = _clean_inline_ws("".join(_inline_md(c) for c in dt_or_dd.children))
                        if t:
                            blocks.append(f"**{t}**")
                    elif dt_or_dd.name == "dd":
                        walk_container(dt_or_dd)
                continue

            if child.name == "blockquote":
                sub_start = len(blocks)
                walk_container(child)
                for idx in range(sub_start, len(blocks)):
                    blocks[idx] = "\n".join(f"> {ln}" for ln in blocks[idx].splitlines())
                continue

            if child.name in ("section", "div", "article", "main", "details", "summary"):
                walk_container(child)
                continue

    walk_container(article)
    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(b.strip() for b in blocks if b.strip())).strip()


def save_sklearn_figures(pid: str, figures: list[tuple[Path, str, str]]) -> None:
    """Save chapter figures as opaque white-background PNGs with index.json."""
    from research_kb.book_d2l import _render_figure_to_png

    out = FIGURES_DIR / pid
    out.mkdir(parents=True, exist_ok=True)
    index: list[dict[str, Any]] = []
    for n, (src_path, label, caption) in enumerate(figures, start=1):
        if not src_path.is_file():
            continue
        try:
            _render_figure_to_png(src_path, out / f"fig{n}.png")
        except Exception:
            continue
        index.append({
            "figure": n,
            "label": label,
            "page": None,
            "caption": f"Fig. {label}: {caption}" if label and caption else (caption or f"Figure {label or n}"),
            "file": f"fig{n}.png",
            "full_page_fallback": False,
        })
    (out / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")


def build_sklearn_book(
    docs_dir: Path,
    version: str = DEFAULT_VERSION,
    published: str = DEFAULT_PUBLISHED,
) -> tuple[list[SklearnChapter], list[tuple[CleanedPaper, list[tuple[Path, str, str]]]]]:
    """Parse all 15 User Guide chapters into CleanedPaper objects ready for research-kb."""
    from research_kb.cleaner import assemble_cleaned_paper

    minor = _minor_version(version)
    book_title = _book_title(version)
    chapters = parse_user_guide_toc(docs_dir)
    built: list[tuple[CleanedPaper, list[tuple[Path, str, str]]]] = []

    for ch in chapters:
        figures: list[tuple[Path, str, str]] = []
        refs: list[str] = []

        intro_path = docs_dir / ch.intro_href
        intro_md = ""
        if intro_path.is_file():
            intro_md = html_page_to_markdown(
                intro_path.read_text(encoding="utf-8", errors="replace"),
                intro_path.parent,
                docs_dir,
                ch.paper_id,
                figures,
                refs,
                heading_shift=0,
            )

        body_parts: list[str] = []
        if ch.subpages:
            # Intro text becomes the chapter abstract if compact, else first body section
            if intro_md and len(intro_md) <= 2200:
                abstract = intro_md
            else:
                abstract = f"Official scikit-learn {minor} User Guide — Chapter {ch.number}: {ch.title} ({len(ch.subpages)} sections)."
                if intro_md:
                    body_parts.append(intro_md)
            for _sub_title, rel_href in ch.subpages:
                sp = docs_dir / rel_href
                if not sp.is_file():
                    continue
                md = html_page_to_markdown(
                    sp.read_text(encoding="utf-8", errors="replace"),
                    sp.parent,
                    docs_dir,
                    ch.paper_id,
                    figures,
                    refs,
                    heading_shift=1,
                )
                if md:
                    body_parts.append(md)
        else:
            abstract = f"Official scikit-learn {minor} User Guide — Chapter {ch.number}: {ch.title}."
            if intro_md:
                body_parts.append(intro_md)

        body_md = "\n\n".join(body_parts).strip()
        if not body_md and intro_md:
            body_md = intro_md

        meta = PaperMeta(
            paper_id=ch.paper_id,
            title=ch.record_title(book_title),
            authors=["scikit-learn developers"],
            published=published,
            venue=book_title,
            abstract=abstract,
            url=f"https://scikit-learn.org/{minor}/{ch.intro_href}",
            source_type="book",
            extraction_method="book_markdown",
            tags=["scikit-learn"],
        )
        built.append((assemble_cleaned_paper(meta, body_md, refs), figures))
    return chapters, built


# ── Publication-Grade Book PDF Builder (Headless Chrome + PyMuPDF TOC) ──


def _find_browser() -> str:
    for cand in _CHROME_CANDIDATES:
        if Path(cand).is_file():
            return cand
    for name in ("google-chrome", "chromium", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    raise FileNotFoundError("Chrome or Edge not found — required to render HTML pages to PDF.")


def _make_cover_html(docs_dir: Path, version: str, published: str, chapter_count: int) -> str:
    logo_path = docs_dir / "_static" / "scikit-learn-logo-without-subtitle.svg"
    logo_svg = logo_path.read_text(encoding="utf-8", errors="replace") if logo_path.is_file() else ""
    minor = _minor_version(version)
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
    background: #0b1220;
    color: #f8fafc;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }}
  .page {{
    position: relative;
    width: 7.5in;
    height: 10in;
    padding: 0.9in 0.85in 0.8in;
    background:
      radial-gradient(circle at 82% 18%, rgba(52, 153, 205, 0.30) 0%, rgba(52, 153, 205, 0.0) 48%),
      radial-gradient(circle at 18% 82%, rgba(247, 147, 30, 0.24) 0%, rgba(247, 147, 30, 0.0) 52%),
      linear-gradient(155deg, #0b1220 0%, #111c33 54%, #09101c 100%);
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }}
  .grid-art {{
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
  .edition-pill {{
    font-family: Consolas, ui-monospace, monospace;
    font-size: 9.5pt;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: #cbd5e1;
    border: 1px solid rgba(148, 163, 184, 0.35);
    background: rgba(15, 23, 42, 0.55);
    padding: 6px 12px;
    border-radius: 999px;
  }}
  .logo-box {{
    position: relative;
    z-index: 2;
    background: #ffffff;
    border-radius: 14px;
    padding: 16px 24px;
    display: inline-flex;
    align-items: center;
    box-shadow: 0 18px 40px rgba(0, 0, 0, 0.45);
    width: fit-content;
  }}
  .logo-box svg {{
    height: 64px;
    width: auto;
    display: block;
  }}
  .hero {{
    position: relative;
    z-index: 2;
    margin-top: 0.55in;
  }}
  .kicker {{
    font-family: Consolas, ui-monospace, monospace;
    font-size: 11pt;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    color: #f7931e;
    font-weight: 700;
    margin-bottom: 18px;
  }}
  h1 {{
    font-size: 46pt;
    line-height: 1.04;
    font-weight: 700;
    letter-spacing: -0.03em;
    color: #ffffff;
    margin-bottom: 20px;
  }}
  .subtitle {{
    font-size: 16pt;
    line-height: 1.45;
    color: #cbd5e1;
    max-width: 5.2in;
    font-weight: 400;
  }}
  .accent-rule {{
    margin-top: 32px;
    width: 110px;
    height: 4px;
    border-radius: 2px;
    background: linear-gradient(90deg, #f7931e 0%, #3499cd 100%);
  }}
  .footer {{
    position: relative;
    z-index: 2;
    border-top: 1px solid rgba(148, 163, 184, 0.25);
    padding-top: 22px;
    display: flex;
    align-items: flex-end;
    justify-content: space-between;
  }}
  .authors {{
    font-size: 12pt;
    font-weight: 600;
    color: #f1f5f9;
  }}
  .meta-line {{
    font-size: 9.5pt;
    color: #94a3b8;
    margin-top: 4px;
    font-family: Consolas, ui-monospace, monospace;
  }}
  .right-meta {{
    text-align: right;
    font-family: Consolas, ui-monospace, monospace;
    font-size: 9.5pt;
    color: #94a3b8;
    line-height: 1.5;
  }}
  .right-meta strong {{
    color: #3499cd;
    font-weight: 700;
  }}
</style>
</head>
<body>
  <div class="page">
    <svg class="grid-art" viewBox="0 0 750 1000" fill="none" xmlns="http://www.w3.org/2000/svg">
      <g stroke="rgba(148,163,184,0.08)" stroke-width="1">
        <path d="M0 180 H750 M0 320 H750 M0 460 H750 M0 600 H750 M0 740 H750 M0 880 H750"/>
        <path d="M125 0 V1000 M250 0 V1000 M375 0 V1000 M500 0 V1000 M625 0 V1000"/>
      </g>
      <circle cx="600" cy="210" r="140" stroke="rgba(52,153,205,0.22)" stroke-width="1.5"/>
      <circle cx="600" cy="210" r="88" stroke="rgba(52,153,205,0.16)" stroke-width="1"/>
      <path d="M-20 790 C 160 660, 320 840, 520 690 C 640 600, 700 630, 780 540" stroke="rgba(247,147,30,0.42)" stroke-width="2.5"/>
      <path d="M-20 830 C 180 700, 340 880, 540 730 C 660 640, 710 660, 780 580" stroke="rgba(52,153,205,0.34)" stroke-width="2"/>
      <circle cx="230" cy="740" r="5" fill="#f7931e"/>
      <circle cx="485" cy="712" r="5" fill="#3499cd"/>
      <circle cx="600" cy="210" r="6" fill="#3499cd"/>
    </svg>

    <div>
      <div class="top-bar">
        <div class="logo-box">{logo_svg}</div>
        <span class="edition-pill">v{version}</span>
      </div>

      <div class="hero">
        <div class="kicker">Official Documentation</div>
        <h1>Scikit-Learn<br>User Guide</h1>
        <p class="subtitle">Machine Learning in Python — Supervised &amp; Unsupervised Learning, Model Selection, Inspection, Pipelines, and Computing.</p>
        <div class="accent-rule"></div>
      </div>
    </div>

    <div class="footer">
      <div>
        <div class="authors">scikit-learn developers</div>
        <div class="meta-line">scikit-learn.org/{minor}/user_guide.html</div>
      </div>
      <div class="right-meta">
        <div><strong>{chapter_count} Chapters</strong></div>
        <div>Release {version} · {pub_label}</div>
      </div>
    </div>
  </div>
</body>
</html>
"""


_PRINT_CSS = """
<style id="rkb-print-style">
  @page {
    size: 7.5in 10in;
    margin: 0.62in 0.56in 0.68in 0.56in;
  }
  html, body {
    background: #ffffff !important;
    color: #111827 !important;
    font-size: 9.8pt !important;
    line-height: 1.48 !important;
    margin: 0 !important;
    padding: 0 !important;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }
  .bd-header, .bd-sidebar-primary, .bd-sidebar-secondary, .bd-footer,
  .bd-header-article, .bd-footer-article, .prev-next-area, .skip-link,
  #pst-back-to-top, .copybtn, a.headerlink, .sphx-glr-download,
  .sphx-glr-signature, .sphx-glr-footer, nav, footer, .pst-async-banner-revealer,
  .bd-search, .dropdown-buttons-trigger {
    display: none !important;
  }
  .bd-page-width, .bd-main, .bd-content, .bd-article-container, article.bd-article {
    max-width: 100% !important;
    width: 100% !important;
    margin: 0 !important;
    padding: 0 !important;
    border: none !important;
    box-shadow: none !important;
    overflow: visible !important;
    height: auto !important;
    min-height: 0 !important;
    box-sizing: border-box !important;
  }
  html, body {
    overflow: visible !important;
    height: auto !important;
    min-height: 0 !important;
    width: 100% !important;
    max-width: 100% !important;
  }
  ::-webkit-scrollbar {
    display: none !important;
    width: 0 !important;
    height: 0 !important;
  }
  article.bd-article p, article.bd-article li, article.bd-article td, article.bd-article th {
    overflow-wrap: break-word !important;
  }
  .sd-dropdown summary { list-style: none !important; }
  details.sd-dropdown { display: block !important; }
  article.bd-article h1 { font-size: 20pt !important; margin: 0 0 12pt !important; color: #0f172a !important; break-after: avoid; }
  article.bd-article h2 { font-size: 14pt !important; margin: 16pt 0 7pt !important; color: #0f172a !important; border-bottom: 1px solid #e2e8f0; padding-bottom: 3pt; break-after: avoid; }
  article.bd-article h3 { font-size: 11.5pt !important; margin: 12pt 0 5pt !important; color: #1e293b !important; break-after: avoid; }
  article.bd-article h4 { font-size: 10pt !important; margin: 10pt 0 4pt !important; break-after: avoid; }
  pre, div.highlight, figure, .admonition, aside.topic, .table-wrapper {
    break-inside: avoid;
    page-break-inside: avoid;
  }
  pre {
    font-size: 7.8pt !important;
    line-height: 1.38 !important;
    white-space: pre-wrap !important;
    word-break: break-word !important;
    background: #f8fafc !important;
    border: 1px solid #e2e8f0 !important;
    border-radius: 6px !important;
    padding: 8pt 10pt !important;
  }
  img, svg, object, embed {
    max-width: 100% !important;
    height: auto !important;
  }
  details.sd-dropdown {
    display: block !important;
    margin: 6pt 0 !important;
    border-left: 2px solid #cbd5e1 !important;
    padding-left: 8pt !important;
  }
  details.sd-dropdown > summary {
    list-style: none !important;
    font-weight: 600 !important;
    margin-bottom: 4pt !important;
  }
  details.sd-dropdown > .sd-summary-content {
    display: block !important;
  }
  table {
    font-size: 8.4pt !important;
    border-collapse: collapse !important;
    width: 100% !important;
  }
  table th, table td {
    padding: 4pt 6pt !important;
    border: 1px solid #cbd5e1 !important;
  }
  a { color: #0369a1 !important; text-decoration: none !important; }
  mjx-container { font-size: 98% !important; }
  mjx-container[display="true"] { margin: 8pt 0 !important; }
</style>
"""


_INTERNAL_LINK_PREFIX = "https://rkb-internal.local/"


def _rewrite_rel_urls(
    soup: BeautifulSoup,
    rel_href: str,
    minor: str = "1.10",
    in_book_hrefs: set[str] | None = None,
) -> None:
    base_dir = posixpath.dirname(rel_href)
    for tag, attr in (("img", "src"), ("link", "href"), ("script", "src")):
        for el in soup.find_all(tag):
            val = (el.get(attr) or "").strip()
            if not val or val.startswith(("/", "#", "http://", "https://", "data:", "mailto:")):
                continue
            joined = posixpath.normpath(posixpath.join(base_dir, val))
            if not joined.startswith("../"):
                el[attr] = "/" + joined.lstrip("/")

    book_set = in_book_hrefs or set()
    for el in soup.find_all("a"):
        val = (el.get("href") or "").strip()
        if not val or val.startswith(("#", "http://", "https://", "mailto:", "javascript:", "data:")):
            continue
        path_part, frag = (val.split("#", 1) + [""])[:2]
        if not path_part:
            continue
        if path_part.startswith("/"):
            joined = posixpath.normpath(path_part.lstrip("/"))
        else:
            joined = posixpath.normpath(posixpath.join(base_dir, path_part)).lstrip("/")
        if joined.startswith("../"):
            continue
        suffix = f"#{frag}" if frag else ""
        if joined in book_set:
            el["href"] = f"{_INTERNAL_LINK_PREFIX}{joined}{suffix}"
        else:
            el["href"] = f"https://scikit-learn.org/{minor}/{joined}{suffix}"


def _extract_anchor_headings(raw_html: str) -> dict[str, str]:
    """Map HTML element id -> short heading/anchor text for resolving internal PDF fragment jumps."""
    soup = BeautifulSoup(raw_html, "lxml")
    article = soup.select_one("article.bd-article") or soup.select_one("main") or soup
    mapping: dict[str, str] = {}
    for el in article.find_all(id=True):
        el_id = str(el.get("id") or "").strip()
        if not el_id:
            continue
        if el.name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            txt = el.get_text(" ", strip=True)
        else:
            hdr = el.find(["h1", "h2", "h3", "h4", "h5", "h6"])
            txt = hdr.get_text(" ", strip=True) if hdr else el.get_text(" ", strip=True)
        txt = re.sub(r"\s+", " ", txt).strip().rstrip("#¶").strip()
        if txt:
            mapping[el_id] = txt[:80]
    return mapping


def _has_meaningful_prose(html_text: str) -> bool:
    soup = BeautifulSoup(html_text, "lxml")
    article = soup.select_one("article.bd-article") or soup.select_one("main")
    if not article:
        return False
    for el in article.select("div.toctree-wrapper, h1, nav, footer, script, style, a.headerlink"):
        el.decompose()
    return len(article.get_text(" ", strip=True)) >= 80


def _make_local_server(docs_dir: Path, print_dir: Path) -> ThreadingHTTPServer:
    docs_res = docs_dir.resolve()
    print_res = print_dir.resolve()

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path_part = unquote(urlparse(self.path).path)
            if path_part.startswith("/__print__/"):
                rel = path_part[len("/__print__/") :].lstrip("/")
                target = (print_res / rel).resolve()
                base = print_res
            else:
                rel = path_part.lstrip("/")
                target = (docs_res / rel).resolve()
                base = docs_res
            if not target.is_relative_to(base) or not target.is_file():
                self.send_response(404)
                self.end_headers()
                return
            ctype, _ = mimetypes.guess_type(str(target))
            if target.suffix.lower() == ".svg":
                ctype = "image/svg+xml"
            elif target.suffix.lower() == ".html":
                ctype = "text/html; charset=utf-8"
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", 0), _Handler)


def _render_html_to_pdf(browser: str, url: str, out_pdf: Path, timeout: int = 90) -> None:
    cmd = [
        browser,
        "--headless=new",
        "--disable-gpu",
        "--disable-extensions",
        "--no-first-run",
        "--no-default-browser-check",
        "--no-pdf-header-footer",
        "--virtual-time-budget=20000",
        f"--print-to-pdf={out_pdf}",
        url,
    ]
    last_err = ""
    for attempt in range(2):
        out_pdf.unlink(missing_ok=True)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if out_pdf.is_file() and out_pdf.stat().st_size > 1000:
                return
            last_err = f"rc={proc.returncode} stderr={proc.stderr[-300:]}"
        except subprocess.TimeoutExpired:
            last_err = f"timeout after {timeout}s"
        if attempt == 0:
            time.sleep(1.0)
    raise RuntimeError(f"Chrome failed to render {url}: {last_err}")


def build_user_guide_pdf(
    docs_dir: Path,
    out_pdf: Path,
    chapters: list[SklearnChapter],
    version: str = DEFAULT_VERSION,
    published: str = DEFAULT_PUBLISHED,
    workers: int = 4,
) -> dict[str, Any]:
    """Render the complete scikit-learn User Guide HTML archive to one clean PDF with cover & bookmarks."""
    browser = _find_browser()
    minor = _minor_version(version)
    book_title = _book_title(version)
    print_dir = CACHE_ROOT / f"sklearn-{minor}" / "print_build"
    pdf_parts_dir = print_dir / "pdfs"
    if print_dir.exists():
        shutil.rmtree(print_dir)
    pdf_parts_dir.mkdir(parents=True, exist_ok=True)

    # 1. Cover page
    cover_html = print_dir / "cover.html"
    cover_html.write_text(_make_cover_html(docs_dir, version, published, len(chapters)), encoding="utf-8")

    # 2. Prepare print-ready HTML for every unique page in exact chapter order
    render_jobs: list[tuple[str, str, Path, str]] = [("cover", "cover.html", pdf_parts_dir / "000_cover.pdf", "")]
    toc_plan: list[tuple[int, str, Path]] = []  # (level, label, pdf_path)

    # First pass: collect in-book HTML hrefs so cross-references become offline PDF GOTO links
    planned_pages: list[tuple[str, str, str, bool, list[tuple[int, str]]]] = []
    # (label, rel_href, raw_html, drop_toctree, toc_entries_for_this_page)
    for ch in chapters:
        ch_has_intro_pdf = False
        intro_path = docs_dir / ch.intro_href
        if intro_path.is_file():
            raw_intro = intro_path.read_text(encoding="utf-8", errors="replace")
            if not ch.subpages or _has_meaningful_prose(raw_intro):
                planned_pages.append((ch.title, ch.intro_href, raw_intro, bool(ch.subpages), [(1, ch.title)]))
                ch_has_intro_pdf = True

        for s_idx, (sub_title, rel_href) in enumerate(ch.subpages):
            sp = docs_dir / rel_href
            if not sp.is_file():
                continue
            raw_sub = sp.read_text(encoding="utf-8", errors="replace")
            tocs: list[tuple[int, str]] = []
            if not ch_has_intro_pdf and s_idx == 0:
                tocs.append((1, ch.title))
            tocs.append((2, sub_title))
            planned_pages.append((sub_title, rel_href, raw_sub, True, tocs))

    in_book_hrefs: set[str] = {posixpath.normpath(rh).lstrip("/") for _, rh, _, _, _ in planned_pages}
    anchor_map: dict[str, dict[str, str]] = {}

    job_idx = 1
    for label, rel_href, raw_html, drop_toctree, tocs in planned_pages:
        norm_href = posixpath.normpath(rel_href).lstrip("/")
        html_name = f"{job_idx:03d}.html"
        out_part = pdf_parts_dir / f"{job_idx:03d}.pdf"
        job_idx += 1
        _write_print_html(
            raw_html,
            rel_href,
            print_dir / html_name,
            drop_toctree=drop_toctree,
            minor=minor,
            in_book_hrefs=in_book_hrefs,
        )
        anchor_map[norm_href] = _extract_anchor_headings(raw_html)
        render_jobs.append((label, html_name, out_part, norm_href))
        for lvl, tlabel in tocs:
            toc_plan.append((lvl, tlabel, out_part))

    print(f"Rendering {len(render_jobs)} pages with {Path(browser).name} ({workers} workers) ...", flush=True)
    srv = _make_local_server(docs_dir, print_dir)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()
    try:
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {
                ex.submit(_render_html_to_pdf, browser, f"http://127.0.0.1:{port}/__print__/{hname}", out_p): lbl
                for lbl, hname, out_p, _ in render_jobs
            }
            for fut in as_completed(futs):
                fut.result()
                done += 1
                if done == 1 or done % 10 == 0 or done == len(render_jobs):
                    print(f"  rendered {done}/{len(render_jobs)}", flush=True)
    finally:
        srv.shutdown()
        srv.server_close()

    # 3. Merge PDFs, record exact 1-based TOC page numbers & page ranges for internal link resolution
    merged = pymupdf.open()
    part_start_page: dict[Path, int] = {}
    href_to_range: dict[str, tuple[int, int]] = {}
    for _, _, out_p, norm_href in render_jobs:
        start_0 = len(merged)
        part_start_page[out_p] = start_0 + 1
        with pymupdf.open(str(out_p)) as src:
            merged.insert_pdf(src)
        if norm_href:
            href_to_range[norm_href] = (start_0, len(merged))

    # 4. Post-merge link rewrite: internal User Guide links -> LINK_GOTO, stray localhost -> scikit-learn.org
    frag_page_cache: dict[tuple[str, str], int] = {}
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
                target_href, frag = (rest.split("#", 1) + [""])[:2]
                target_href = posixpath.normpath(unquote(target_href)).lstrip("/")
                rng = href_to_range.get(target_href)
                if rng is not None:
                    start_0, end_0 = rng
                    target_pno = start_0
                    if frag:
                        ck = (target_href, frag)
                        if ck in frag_page_cache:
                            target_pno = frag_page_cache[ck]
                        else:
                            needle = (anchor_map.get(target_href) or {}).get(frag, "")
                            if needle and (end_0 - start_0) > 1:
                                probe = needle[:60]
                                for cand in range(start_0, end_0):
                                    if merged[cand].search_for(probe):
                                        target_pno = cand
                                        break
                            frag_page_cache[ck] = target_pno
                    pg.delete_link(lk)
                    pg.insert_link({
                        "kind": pymupdf.LINK_GOTO,
                        "from": rect,
                        "page": target_pno,
                        "to": pymupdf.Point(0, 0),
                    })
                    internal_fixed += 1
                else:
                    suffix = f"#{frag}" if frag else ""
                    pg.delete_link(lk)
                    pg.insert_link({
                        "kind": pymupdf.LINK_URI,
                        "from": rect,
                        "uri": f"https://scikit-learn.org/{minor}/{target_href}{suffix}",
                    })
                    external_fixed += 1
            elif uri.startswith(("http://127.0.0.1:", "http://localhost:")):
                parsed = urlparse(uri)
                path_clean = unquote(parsed.path).lstrip("/")
                if path_clean.startswith("__print__/"):
                    path_clean = path_clean[len("__print__/") :]
                suffix = f"#{parsed.fragment}" if parsed.fragment else ""
                pg.delete_link(lk)
                pg.insert_link({
                    "kind": pymupdf.LINK_URI,
                    "from": rect,
                    "uri": f"https://scikit-learn.org/{minor}/{path_clean}{suffix}",
                })
                external_fixed += 1
    print(f"Rewrote links: {internal_fixed} internal GOTO, {external_fixed} fallback external", flush=True)

    # Subtle page numbers on interior pages (skip Page 1 cover)
    for pno in range(1, len(merged)):
        pg = merged[pno]
        rect = pg.rect
        lbl = str(pno + 1)
        pg.insert_textbox(
            pymupdf.Rect(0, rect.height - 34, rect.width, rect.height - 14),
            lbl,
            fontsize=8.5,
            fontname="helv",
            color=(0.45, 0.49, 0.55),
            align=pymupdf.TEXT_ALIGN_CENTER,
        )

    toc_entries: list[list[Any]] = []
    for lvl, title, part_path in toc_plan:
        pg_num = part_start_page.get(part_path)
        if pg_num is not None:
            toc_entries.append([lvl, title, pg_num])

    merged.set_toc(toc_entries)
    merged.set_metadata({
        "title": book_title,
        "author": "scikit-learn developers",
        "subject": f"Machine Learning in Python — Official User Guide (Release {version})",
        "creationDate": f"D:{published.replace('-', '')}000000Z",
    })
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    tmp_pdf = out_pdf.with_suffix(".pdf.tmp")
    merged.save(str(tmp_pdf), deflate=True, garbage=3)
    page_count = len(merged)
    merged.close()
    tmp_pdf.replace(out_pdf)

    size_mb = out_pdf.stat().st_size / (1024 * 1024)
    print(f"Saved PDF: {out_pdf} ({page_count} pages, {size_mb:.1f} MB, {len(toc_entries)} TOC entries)", flush=True)
    return {"pdf_path": str(out_pdf), "pages": page_count, "size_mb": round(size_mb, 2), "toc_entries": len(toc_entries)}


def _write_print_html(
    raw_html: str,
    rel_href: str,
    out_html: Path,
    drop_toctree: bool,
    minor: str = "1.10",
    in_book_hrefs: set[str] | None = None,
) -> None:
    soup = BeautifulSoup(raw_html, "lxml")
    _rewrite_rel_urls(soup, rel_href, minor=minor, in_book_hrefs=in_book_hrefs)
    if drop_toctree:
        for tc in soup.select("div.toctree-wrapper"):
            tc.decompose()
    # Keep MathJax fast & deterministic; disable external analytics/version-switcher/theme-layout JS
    for s in list(soup.find_all("script")):
        src = (s.get("src") or "").lower()
        if any(k in src for k in ("plausible", "google", "analytics", "search", "version", "pydata-sphinx-theme")):
            s.decompose()
    # Unwrap article.bd-article directly into <body> so PyData theme's desktop flex/grid/scrollbar
    # wrappers can never clip text or print a vertical scrollbar.
    article = soup.select_one("article.bd-article") or soup.select_one("main")
    body = soup.find("body")
    if article is not None and body is not None:
        article.extract()
        for det in article.find_all("details"):
            det["open"] = ""
        body.clear()
        body["style"] = "background:#ffffff;margin:0;padding:0;overflow:visible;"
        body.append(article)
    # Constrain standalone SVG/flowchart diagrams that omit responsive sizing
    for svg in soup.find_all("svg"):
        style_val = (svg.get("style") or "").strip()
        if "max-width" not in style_val:
            svg["style"] = (style_val + ";max-width:100%;height:auto;").lstrip(";")
    head = soup.find("head")
    if head:
        head.append(BeautifulSoup(_PRINT_CSS, "lxml").style)
    out_html.write_text(str(soup), encoding="utf-8")


# ── End-to-End Entry Point ──


def import_sklearn_book(
    version: str = DEFAULT_VERSION,
    published: str = DEFAULT_PUBLISHED,
    docs_dir: Path | None = None,
    build_pdf: bool = True,
    ingest_kb: bool = True,
) -> dict[str, Any]:
    """Download/extract official scikit-learn HTML docs, ingest User Guide chapters, and build bookshelf PDF."""
    root_docs = docs_dir if docs_dir else download_and_extract_docs(version=version)
    chapters, built = build_sklearn_book(root_docs, version=version, published=published)

    ingested_ids: list[str] = []
    if ingest_kb:
        from research_kb.config import load_topic_definitions
        from research_kb.pipeline import _write_paper_artifacts
        from research_kb.store import ResearchStore
        from research_kb.topics import rebuild_index_and_topics

        store = ResearchStore()
        for paper, figures in built:
            save_sklearn_figures(paper.meta.paper_id, figures)
            _, _, card_text = _write_paper_artifacts(paper, force_card=False)
            store.upsert_paper(paper, card_text, compute_embeddings=True)
            ingested_ids.append(paper.meta.paper_id)
            print(
                f"OK [{paper.meta.paper_id}] {paper.meta.title} "
                f"(~{paper.meta.est_tokens:,} tok, {len(figures)} figures, {len(paper.references)} refs)",
                flush=True,
            )
        store.rebuild_citations()
        rebuild_index_and_topics(store.list_papers(limit=100000), topic_defs=load_topic_definitions())

    pdf_info: dict[str, Any] = {}
    if build_pdf:
        out_pdf = BOOKSHELF_DIR / f"scikit-learn-{version}-user-guide.pdf"
        pdf_info = build_user_guide_pdf(root_docs, out_pdf, chapters, version=version, published=published)

    return {"version": version, "chapters": len(chapters), "ingested_ids": ingested_ids, "pdf": pdf_info}
