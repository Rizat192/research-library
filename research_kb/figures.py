"""Figure snapshots: crop each "Figure N" from the paper PDF into a PNG so agents can look at diagrams on demand.

Text extraction keeps only captions; raster images and vector graphics (TikZ/SVG plots, architecture diagrams)
are lost in every tier. Cropping from the PDF covers both kinds uniformly and needs no LLM.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
import pymupdf

from research_kb.config import HTTP_USER_AGENT, ROOT_DIR

FIGURES_DIR = ROOT_DIR / "figures"
# "Figure 3:", "FIGURE 3.", "Fig. 3.", "Figure 3 |", or a bold label with no punctuation: "Figure 3 World models..."
FIGURE_CAPTION_RE = re.compile(r"^(?:(?i:Figure|Fig\.))\s*(\d+)(?:\s*[:.|]|\s+(?=[A-Z[(]))")
ANY_CAPTION_RE = re.compile(r"^(?:(?i:Figure|Fig\.|Table))\s*[\dIVX]+(?:\s*[:.|]|\s+(?=[A-Z[(]))")
RENDER_DPI = 150

log = logging.getLogger(__name__)


def _graphics_rects(page: pymupdf.Page) -> list[pymupdf.Rect]:
    rects = [pymupdf.Rect(r) for img in page.get_images(full=True) for r in page.get_image_rects(img[0])]
    rects += [pymupdf.Rect(d["rect"]) for d in page.get_drawings() if d["rect"].width > 2 or d["rect"].height > 2]
    return rects


def _caption_text(text: str) -> str:
    """Block text without a leading line of panel labels ("a      b") printed above a caption."""
    return re.sub(r"^(?:[\s(]*[a-h][).]?)+[ \t]*\n", "", text.strip()).strip()


def save_figures(paper_id: str, pdf_bytes: bytes) -> list[dict[str, Any]]:
    """Crop every figure (graphics between the previous caption and its own caption) to figures/<id>/figN.png."""
    out_dir = FIGURES_DIR / paper_id
    out_dir.mkdir(parents=True, exist_ok=True)
    index: dict[str, dict[str, Any]] = {}
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        for page in doc:
            blocks = sorted(page.get_text("blocks"), key=lambda b: b[1])
            captions = [b for b in blocks if ANY_CAPTION_RE.match(_caption_text(b[4]))]
            graphics = None
            for i, cap in enumerate(captions):
                m = FIGURE_CAPTION_RE.match(_caption_text(cap[4]))
                # A list of figures may name "Figure 9:" before the real caption: only a crop that found graphics is final
                if not m or (m.group(1) in index and not index[m.group(1)]["full_page_fallback"]):
                    continue
                if graphics is None:
                    graphics = _graphics_rects(page)
                cap_rect = pymupdf.Rect(cap[:4])

                def same_column(r: pymupdf.Rect) -> bool:  # two-column pages: ignore the other column
                    return r.x1 > cap_rect.x0 and r.x0 < cap_rect.x1

                upper = max((c[3] for c in captions[:i] if same_column(pymupdf.Rect(c[:4]))), default=page.rect.y0)
                lower = min((c[1] for c in captions[i + 1 :] if same_column(pymupdf.Rect(c[:4]))), default=page.rect.y1)
                # Body text (a wide paragraph) between a graphic and the caption means the graphic is not this figure's
                prose_above = [
                    pymupdf.Rect(t[:4]) for t in blocks
                    if t[3] <= cap_rect.y0 + 2 and t[2] - t[0] > page.rect.width * 0.5 and len(t[4]) > 150 and not t[4].lstrip().startswith("(")
                ]
                prose_below = [
                    pymupdf.Rect(t[:4]) for t in blocks
                    if t[1] >= cap_rect.y1 - 2 and t[2] - t[0] > page.rect.width * 0.5 and len(t[4]) > 150 and not t[4].lstrip().startswith("(")
                ]
                # 1. Graphics above caption (allow minor bottom-margin whitespace overlap up to ~22% of graphic height)
                parts = [
                    r for r in graphics
                    if r.y0 < cap_rect.y0 - 4
                    and r.y1 <= cap_rect.y0 + max(18.0, min(36.0, r.height * 0.22))
                    and r.y0 >= upper - 2
                    and same_column(r)
                    and not any(t.y0 >= r.y1 - 2 and not t.intersects(r) for t in prose_above)
                ]
                # 2. Side caption: graphics next to the caption, overlapping it vertically
                if not parts:
                    parts = [r for r in graphics if r.y0 < cap_rect.y1 and r.y1 > cap_rect.y0 and not r.intersects(cap_rect)]
                # 3. Caption above figure: graphics directly below caption before the next caption or wide prose block
                if not parts:
                    below_limit = min([lower] + [t.y0 for t in prose_below if same_column(t)])
                    parts = [
                        r for r in graphics
                        if r.y0 >= cap_rect.y1 - 8
                        and r.y1 <= below_limit + 4
                        and same_column(r)
                    ]
                    if parts:
                        # Include any boxed/prompt text blocks nested between the graphic rules
                        box_y0 = min(r.y0 for r in parts)
                        box_y1 = max(r.y1 for r in parts)
                        for b in blocks:
                            br = pymupdf.Rect(b[:4])
                            if br.y0 >= box_y0 - 4 and br.y1 <= box_y1 + 4 and same_column(br):
                                parts.append(br)
                # 4. Text/code listing figures (YAML, prompts) with zero raster/vector graphics
                if not parts:
                    prose_floor = max([upper] + [t.y1 for t in prose_above if same_column(t)])
                    text_parts = [
                        pymupdf.Rect(b[:4]) for b in blocks
                        if b[3] <= cap_rect.y0 + 2
                        and b[1] >= prose_floor - 2
                        and b[1] > page.rect.height * 0.04
                        and same_column(pymupdf.Rect(b[:4]))
                        and not ANY_CAPTION_RE.match(_caption_text(b[4]))
                        and not (b[2] - b[0] > page.rect.width * 0.5 and len(b[4]) > 150)
                    ]
                    if text_parts:
                        parts = text_parts
                clip = pymupdf.Rect(cap_rect)
                for r in parts:
                    clip |= r
                fallback = not parts
                if fallback and m.group(1) in index:
                    continue
                if fallback:  # graphics not located: keep the whole page rather than nothing
                    clip = page.rect
                clip = (clip + (-6, -6, 6, 6)) & page.rect
                name = f"fig{m.group(1)}.png"
                page.get_pixmap(clip=clip, dpi=RENDER_DPI).save(out_dir / name)
                index[m.group(1)] = {
                    "figure": int(m.group(1)),
                    "page": page.number + 1,
                    "caption": re.sub(r"\s+", " ", _caption_text(cap[4]))[:300],
                    "file": name,
                    "full_page_fallback": fallback,
                }
    finally:
        doc.close()
    figures = sorted(index.values(), key=lambda f: f["figure"])
    (out_dir / "index.json").write_text(json.dumps(figures, ensure_ascii=False, indent=1), encoding="utf-8")
    return figures


def fetch_and_save_figures(paper_id: str, pdf_url: str) -> list[dict[str, Any]]:
    """Download the PDF and save figure snapshots; a failed download only means no figures, never a failed ingest."""
    try:
        resp = httpx.get(pdf_url, headers={"User-Agent": HTTP_USER_AGENT}, follow_redirects=True, timeout=60)
        if resp.status_code != 200 or resp.content[:4] != b"%PDF":
            log.warning("figures: no PDF for %s (HTTP %s)", paper_id, resp.status_code)
            return []
        return save_figures(paper_id, resp.content)
    except (httpx.HTTPError, RuntimeError) as exc:
        log.warning("figures: failed for %s: %s", paper_id, exc)
        return []


def load_figure_index(paper_id: str) -> list[dict[str, Any]]:
    path = FIGURES_DIR / paper_id / "index.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def figure_path(paper_id: str, figure: int) -> Path | None:
    for f in load_figure_index(paper_id):
        if f["figure"] == figure:
            return FIGURES_DIR / paper_id / f["file"]
    return None


FIGURE_LINE_RE = re.compile(r"^(?:>\s*)?\*\*(?:Figure|Fig\.)\s*(\d+)(?:\s*[:.|]|\*\*|\s+(?=[A-Z[(]))")
FIGURE_MARKER = "> *[image: get_paper_figure({pid!r}, {n})]*"


def _caption_key(line: str) -> str:
    """Normalized caption body (after 'Figure N:') for matching when HTML/PDF numbering diverges."""
    cleaned = re.sub(r"^[>\s*]+", "", line)
    cleaned = re.sub(r"^(?:(?i:Figure|Fig\.))\s*\d+\s*[:.|*]?\s*", "", cleaned)
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()
    return cleaned[:64]


def _next_non_marker_is_table(lines: list[str], idx: int) -> bool:
    for nxt in lines[idx + 1 : idx + 5]:
        s = nxt.strip()
        if not s or s.startswith("> *[image: get_paper_figure("):
            continue
        return s.startswith("|")
    return False


def annotate_figure_refs(paper_id: str, body_md: str) -> str:
    """Add an image marker under each figure caption that has a saved snapshot (idempotent)."""
    saved = load_figure_index(paper_id)
    if not saved:
        return body_md
    available = {f["figure"] for f in saved}
    by_caption = {k: f["figure"] for f in saved if len(k := _caption_key(f.get("caption", ""))) >= 18}
    lines = body_md.split("\n")
    out: list[str] = []
    for i, line in enumerate(lines):
        if line.startswith("> *[image: get_paper_figure("):
            continue  # re-added below from the current index
        out.append(line)
        m = FIGURE_LINE_RE.match(line)
        if not m or _next_non_marker_is_table(lines, i):
            continue
        n = int(m.group(1))
        ckey = _caption_key(line)
        target = None
        if len(ckey) >= 18:
            # Prefer exact/prefix caption match (handles LaTeXML vs PDF numbering shifts)
            for saved_key, saved_num in by_caption.items():
                if saved_num in available and (ckey.startswith(saved_key[:32]) or saved_key.startswith(ckey[:32])):
                    target = saved_num
                    break
        if target is None and n in available:
            target = n
        if target is not None:
            out.append(FIGURE_MARKER.format(pid=paper_id, n=target))
            available.discard(target)  # mark only the first caption of each figure
    return "\n".join(out)
