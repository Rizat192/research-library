"""Ordinary documents (contracts, orders, manuals) and scans: every line is kept, pages without text are read by OCR.

Papers go through cleaner.clean_pdf_bytes, which looks for an abstract and a bibliography and drops the title page.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from research_kb.config import CACHE_DIR, HTTP_USER_AGENT

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp"}
OCR_LANGUAGES = ("rus", "kaz", "eng")
OCR_GOOD = 0.7  # below this share of normal words a page is treated as badly read
OCR_SIDE = 2900  # long side of a page in pixels for recognition
OCR_SMALL = 1800  # a page with fewer pixels on its long side (about 150 dpi) loses small print and tables
TESSDATA_DIR = CACHE_DIR / "tessdata"
TESSDATA_URL = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/{}.traineddata"

_PAPER_RE = re.compile(
    r"^\W*(?:\d+\.?\s*)?(abstract|references|bibliography|аннотация|список (?:использованной )?литературы|"
    r"список использованных источников|әдебиеттер(?: тізімі)?|аңдатпа)\b\s*(?:$|[:.—–-])",
    re.IGNORECASE | re.MULTILINE,
)
_NUMBERED_RE = re.compile(r"^(?:\d{1,2}\.){1,2}\d{0,2}\s+\S|^[IVX]{1,5}\.\s+\S")
_NAMED_RE = re.compile(
    r"^(?:статья|глава|раздел|приложение|бап|тарау|бөлім|қосымша|article|chapter|section|appendix|annex)\s+(?:№\s*)?[\dIVXА-ЯA-Z]{1,4}\b",
    re.IGNORECASE,
)


@dataclass
class DocumentText:
    markdown: str
    pages: int
    ocr_pages: list[int]
    empty_pages: list[int]
    unsure_pages: list[int]
    to_check: int = 0  # places in scans that no person has looked at yet


def open_document(data: bytes):
    """A PDF, or a picture of a page turned into a one-page PDF."""
    import pymupdf

    if data[:1024].lstrip().startswith(b"%PDF"):
        return pymupdf.open(stream=data, filetype="pdf")
    with pymupdf.open(stream=data) as img:
        return pymupdf.open(stream=img.convert_to_pdf(), filetype="pdf")


def _letters(text: str) -> int:
    return sum(ch.isalnum() for ch in text)


def looks_like_paper(data: bytes) -> bool:
    """A text PDF with an abstract or a bibliography."""
    doc = open_document(data)
    try:
        return any(_PAPER_RE.search(page.get_text()) for page in doc)
    finally:
        doc.close()


def ensure_tessdata() -> Path:
    """Tesseract language files (about 13 MB, once). The engine itself comes with PyMuPDF."""
    import httpx

    TESSDATA_DIR.mkdir(parents=True, exist_ok=True)
    for lang in OCR_LANGUAGES:
        target = TESSDATA_DIR / f"{lang}.traineddata"
        if target.exists():
            continue
        resp = httpx.get(TESSDATA_URL.format(lang), headers={"User-Agent": HTTP_USER_AGENT}, follow_redirects=True, timeout=120)
        resp.raise_for_status()
        part = target.with_suffix(".part")
        part.write_bytes(resp.content)
        part.replace(target)
    return TESSDATA_DIR


def _tessdata_arg() -> str:
    """Tesseract on Windows cannot open a path with non-ASCII letters: use a relative or a short (8.3) one there."""
    full = str(ensure_tessdata())
    if full.isascii() or os.name != "nt":
        return full
    import ctypes

    short = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(full, short, 1024)
    try:
        relative = os.path.relpath(full)
    except ValueError:  # another drive
        relative = full
    for candidate in (short.value, relative):
        if candidate and candidate.isascii():
            return candidate
    raise RuntimeError(f"OCR cannot open language files in {full}: move the library to a folder with a Latin-letter path.")


def _plausible(text: str) -> float:
    """Share of characters in normal words and numbers; noise and sideways pages give mixed scripts, cases and signs."""
    good = 0
    for tok in text.split():
        word = tok.strip(".,;:!?()«»\"'„“”%№-–—")
        parts = word.split("-")
        same_script = word.isascii() or not re.search(r"[A-Za-z]", word)
        if re.fullmatch(r"\d[\d.,/:-]*", word) or (
            len(word) >= 3 and same_script and all(p.isalpha() and (p[1:].islower() or p.isupper()) for p in parts if p)
        ):
            good += len(tok)
    total = sum(len(t) for t in text.split())
    return good / total if total else 0.0


def _dark_runs(dark, n: int):
    """Pixels inside horizontal dark runs of at least n pixels."""
    import numpy as np

    h, w = dark.shape
    padded = np.zeros((h, w + 2), np.int8)
    padded[:, 1:-1] = dark
    step = np.diff(padded, axis=1)
    rows, start = np.nonzero(step == 1)
    end = np.nonzero(step == -1)[1]
    keep = end - start >= n
    marks = np.zeros((h, w + 1), np.int32)
    marks[rows[keep], start[keep]] += 1
    marks[rows[keep], end[keep]] -= 1
    return marks.cumsum(axis=1)[:, :w] > 0


def _without_lines(img):
    """Table borders and underlines painted over: Tesseract takes them for letters and loses the cells."""
    import numpy as np
    from PIL import Image

    def thin(mask, k=12):  # a filled area is not a line
        above, below = np.zeros_like(mask), np.zeros_like(mask)
        above[k:], below[:-k] = mask[:-k], mask[k:]
        return mask & ~above & ~below

    a = np.array(img)
    dark, side = a < 190, max(a.shape)
    # shorter horizontal runs are blurred feet of letters: without them д reads as л and щ as пт
    lines = thin(_dark_runs(dark, int(side * 0.08))) | thin(_dark_runs(dark.T, int(side * 0.03))).T
    grown = lines.copy()
    grown[1:] |= lines[:-1]
    grown[:-1] |= lines[1:]
    grown[:, 1:] |= lines[:, :-1]
    grown[:, :-1] |= lines[:, 1:]
    a[grown] = np.median(a)
    return Image.fromarray(a)


def _zoom(page) -> tuple[float, int]:
    """Scale for recognition and the page size in pixels: the size in points says nothing in photos and many scans."""
    pixels = max((max(i[2], i[3]) for i in page.get_images()), default=OCR_SIDE)
    return min(max(pixels, OCR_SIDE), 1.5 * OCR_SIDE) / max(page.rect.width, page.rect.height), pixels


def page_picture(page, angle: int = 0):
    """The page as it was recognised: same size in pixels, turned upright."""
    import pymupdf
    from PIL import Image

    zoom = _zoom(page)[0]
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples).rotate(angle, expand=True)


def _tesseract(img) -> tuple[list[list], int]:
    """(words with their boxes in pixels, angle that makes the page upright).

    A page that reads as noise is cleaned and tried in all four directions.
    """
    import io

    import pymupdf
    from PIL import ImageFilter

    def read(picture, angle=0):
        buf = io.BytesIO()
        turned = picture.rotate(angle, expand=True)
        turned.save(buf, "PNG")
        doc = pymupdf.open()
        fresh = doc.new_page(width=turned.width * 0.24, height=turned.height * 0.24)  # 300 dpi
        fresh.insert_image(fresh.rect, stream=buf.getvalue())
        tp = fresh.get_textpage_ocr(language="+".join(OCR_LANGUAGES), dpi=300, full=True, tessdata=_tessdata_arg())
        words = [[*(v / 0.24 for v in w[:4]), w[4]] for w in fresh.get_text("words", textpage=tp)]
        return words, angle, _plausible(tp.extractText())

    plain = _without_lines(img)
    best = read(plain)
    if best[2] >= OCR_GOOD:
        return best[:2]
    # paper to white, ink to black
    clean = img.filter(ImageFilter.GaussianBlur(2)).point(lambda v: min(255, max(0, round((v - 90) * 255 / 95))))
    for angle in (0, 90, 270, 180):
        result = read(clean, angle)
        if result[2] > best[2]:
            best = result
        if best[2] >= OCR_GOOD:
            break
    if best[1]:
        # cleaning eats thin signs: a page that was only turned reads better as it is
        turned = read(plain, best[1])
        if turned[2] >= OCR_GOOD:
            return turned[:2]
    return best[:2]


def _scan_page(page) -> dict:
    """A page picture read twice, by two unrelated programs, and compared word by word."""
    import numpy as np

    from research_kb.ocr_cyrillic import read_lines
    from research_kb.scan_check import compare_page, is_poor_reading

    img = page_picture(page)
    words, angle = _tesseract(img.convert("L"))
    img = img.rotate(angle, expand=True)
    lines = compare_page(read_lines(np.array(img)[:, :, ::-1].copy()), words)
    unsure = _zoom(page)[1] < OCR_SMALL or is_poor_reading(lines)
    return {"kind": "scan", "angle": angle, "w": img.width, "h": img.height, "unsure": bool(lines and unsure), "lines": lines}


def _rows(lines: list[list[dict]]) -> list[list[list[dict]]]:
    """Lines standing side by side, from left to right, are one row: cells of a table, two signatures."""
    rows: list[list[list[dict]]] = []
    for ln in sorted(lines, key=lambda ln: (ln[0]["box"][1] + ln[0]["box"][3]) / 2):
        top, bottom = ln[0]["box"][1], ln[0]["box"][3]
        if rows:
            first = rows[-1][0][0]["box"]
            if abs((top + bottom) / 2 - (first[1] + first[3]) / 2) < 0.5 * min(bottom - top, first[3] - first[1]):
                rows[-1].append(ln)
                continue
        rows.append([ln])
    return [sorted(row, key=lambda ln: ln[0]["box"][0]) for row in rows]


def _columns(lines: list[list[dict]], width: int) -> list[list[list[dict]]]:
    """Groups of lines in reading order: where the page has two columns of text, the left one goes first."""
    span = [(ln[0]["box"][0], ln[-1]["box"][2]) for ln in lines]
    order = sorted(range(len(lines)), key=lambda i: lines[i][0]["box"][1])
    best: tuple[int, list[int], float] = (0, [], 0.0)
    for gutter in range(int(width * 0.4), int(width * 0.6), max(1, width // 100)):
        run: list[int] = []
        for i in [*order, None]:
            if i is not None and not span[i][0] < gutter < span[i][1]:
                run.append(i)
                continue
            sides = [[j for j in run if span[j][1] <= gutter], [j for j in run if span[j][0] >= gutter]]
            wide = all(len(s) >= 4 and sorted(span[j][1] - span[j][0] for j in s)[len(s) // 2] > 0.25 * width for s in sides)
            if wide and len(run) > best[0]:
                best = (len(run), run, gutter)
            run = []
    if not best[0]:
        return [lines] if lines else []
    run, gutter = best[1], best[2]
    at = [order.index(i) for i in run]
    above, below = order[: min(at)], order[max(at) + 1 :]
    groups = [above, [i for i in run if span[i][1] <= gutter], [i for i in run if span[i][0] >= gutter], below]
    return [[lines[i] for i in g] for g in groups if g]


def _scan_parts(page: dict) -> list[tuple[float, float, str]]:
    lines = [[w for w in ln if w["text"]] for ln in page["lines"]]
    out: list[tuple[float, float, str]] = []
    for group in _columns([ln for ln in lines if ln], page["w"]):
        right = max(ln[-1]["box"][2] for ln in group)
        para: list[str] = []
        last = None  # box of the previous line of the paragraph
        for row in _rows(group):
            # an unchecked number says so where it stands: a reader sees one passage, not the whole document
            text = " | ".join(" ".join(w["text"] + ("[?]" if "why" in w and re.search(r"\d", w["text"]) else "") for w in ln) for ln in row)
            x0, y0, x1, y1 = row[0][0]["box"][0], row[0][0]["box"][1], row[-1][-1]["box"][2], row[0][0]["box"][3]
            # a numbered line that reaches the right edge is the start of a clause, not a heading
            heading = _is_heading(text, 0, 0) and (text.isupper() or x1 < right - 0.1 * page["w"])
            starts_new = len(row) > 1 or heading or re.match(r"^(?:\d{1,2}[.)]|[-–•—])", text)
            follows = last and y0 - last[3] < 0.9 * (y1 - y0) and last[2] > right - 0.15 * page["w"]
            if para and (starts_new or not follows):
                out.append((0.0, 0.0, _join(para)))
                para = []
            para.append(text)
            last = None if len(row) > 1 or heading else (x0, y0, x1, y1)
        if para:
            out.append((0.0, 0.0, _join(para)))
    return out


def _is_heading(text: str, size: float, body_size: float) -> bool:
    if not 4 <= len(text) <= 100 or _letters(text) < 4 or text[-1] in ".;,":
        return False
    letters = [c for c in text if c.isalpha()]
    return bool(
        _NUMBERED_RE.match(text)
        or _NAMED_RE.match(text)
        or (len(letters) >= 4 and all(c.isupper() for c in letters))
        or (body_size and size >= 1.2 * body_size)
    )


def _page_parts(page) -> list[tuple[float, float, str]]:
    """(y, font size, text) of lines and tables from top to bottom; a paragraph's lines are joined."""
    tables = []
    for t in page.find_tables().tables:
        if t.row_count >= 2 and t.col_count >= 2:
            tables.append((t.bbox, t.to_markdown().strip()))
    parts = [(box[1], 0.0, md) for box, md in tables]
    for block in page.get_text("dict", sort=True)["blocks"]:
        para: list[str] = []
        top = size = 0.0
        for line in block.get("lines", []):
            x0, y0, x1, y1 = line["bbox"]
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            if any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b, _ in tables):
                continue
            text = re.sub(r"\s+", " ", "".join(s["text"] for s in line["spans"])).strip()
            if not text:
                continue
            line_size = max(s["size"] for s in line["spans"])
            starts_new = _is_heading(text, line_size, 0) or re.match(r"^(?:\d{1,2}[.)]|[-–•—])", text)
            if para and (starts_new or _is_heading(para[-1], size, 0)):
                parts.append((top, size, _join(para)))
                para = []
            if not para:
                top, size = y0, line_size
            para.append(text)
        if para:
            parts.append((top, size, _join(para)))
    return sorted(parts, key=lambda p: p[0])


def _join(lines: list[str]) -> str:
    out = lines[0]
    for ln in lines[1:]:
        # a word broken at the end of the line
        out = out[:-1] + ln if re.search(r"[^\W\d_]-$", out) and ln[:1].islower() else f"{out} {ln}"
    return out


def read_pages(data: bytes, done: list[dict] | None = None):
    """Yields every page as plain data that can be stored; pages in `done` are not read again."""
    doc = open_document(data)
    try:
        for no, page in enumerate(doc, 1):
            if done and no <= len(done):
                yield done[no - 1]
            elif _letters(page.get_text()) < 20 and (page.get_images() or page.get_drawings()):
                yield {"no": no, **_scan_page(page)}
            else:
                yield {"no": no, "kind": "text", "parts": _page_parts(page)}
    finally:
        doc.close()


def read_document(data: bytes) -> DocumentText:
    return build_document(list(read_pages(data)))


def is_poor(page: dict) -> bool:
    """A bad scan that nobody has gone through yet."""
    words = [w for ln in page.get("lines", []) for w in ln]
    return bool(page.get("unsure")) and (any("why" in w for w in words) or not any(w.get("checked") for w in words))


def build_document(stored: list[dict]) -> DocumentText:
    """The text of stored pages, with everything a person has corrected in them."""
    pages = [(p["no"], p["kind"] == "scan", _scan_parts(p) if p["kind"] == "scan" else p["parts"]) for p in stored]
    ocr_pages = [no for no, scanned, _ in pages if scanned]
    empty = [no for no, _, parts in pages if not _letters("".join(p[2] for p in parts))]
    unsure = [p["no"] for p in stored if is_poor(p)]
    sizes = [p[1] for _, scanned, parts in pages if not scanned for p in parts if p[1] for _ in range(len(p[2]) // 20 + 1)]
    body_size = sorted(sizes)[len(sizes) // 2] if sizes else 0.0

    out: list[str] = []
    for no, scanned, parts in pages:
        if not parts:
            continue
        heads = [not t.startswith("|") and _is_heading(t, s, 0 if scanned else body_size) for _, s, t in parts]
        if not heads[0] and (no == 1 or not any(heads)):
            out.append(f"## Page {no}")
        elif len(pages) > 1:
            out.append(f"[page {no}]")
        out.extend(f"## {t}" if h else re.sub(r"^#", r"\\#", t) for h, (_, _, t) in zip(heads, parts))
    if out and out[0].startswith("[page"):  # the text before the first heading is not indexed
        out[0], out[1] = out[1], out[0]
    left = sum("why" in w for p in stored if p["kind"] == "scan" for ln in p["lines"] for w in ln)
    return DocumentText("\n\n".join(out), len(pages), ocr_pages, empty, unsure, left)


def ocr_note(d: DocumentText) -> str:
    """What the reader must know about a recognised text; empty when nothing was recognised."""
    if not d.ocr_pages:
        return ""
    where = "All pages" if len(d.ocr_pages) == d.pages else "Pages " + ", ".join(map(str, d.ocr_pages))
    note = f"{where} read from a scan by OCR, twice, by different programs."
    if d.to_check:
        note += f" {d.to_check} places are not checked by a person yet; doubtful numbers are marked [?], check them against the original."
    else:
        note += " Every doubtful place was checked by a person or both readings agree."
    if d.unsure_pages:
        note += f" Poor scan, text may be missing or wrong: pages {', '.join(map(str, d.unsure_pages))}."
    if d.empty_pages:
        note += f" No text found on pages {', '.join(map(str, d.empty_pages))}."
    return note
