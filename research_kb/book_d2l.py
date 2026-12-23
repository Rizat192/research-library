"""Import "Dive into Deep Learning" from its Markdown source (github.com/smolix/d2l-neu) as one record per chapter.

Source order comes from _quarto.yml. Dropped: slide decks, HTML comments, unwritten (plan-only) pages and every
framework but PyTorch. `:numref:`/`:eqref:`/`:label:` become the numbers the book prints; `:cite:` becomes
"author, year" with the full entries in refs/<id>.json. SVG figures become PNGs for get_paper_figure.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf
import yaml

from research_kb.figures import FIGURES_DIR
from research_kb.models import CleanedPaper, PaperMeta

BOOK = "Dive into Deep Learning"
SITE = "https://d2l.ai"
FRAMEWORK = "pytorch"
STUB_CHARS = 300  # a page whose prose (outside comments, code, labels, headings) is shorter is an unwritten plan

SLIDES_RE = re.compile(r"(?ms)^<!--\s*slides\s*-->\s*\n.*\Z")
FENCE_RE = re.compile(r"^```(.*?)\n(.*?)^```[ \t]*$", re.S | re.M)
LABEL_LINE_RE = re.compile(r"^:label:`([^`]+)`[ \t]*$", re.M)
FIGURE_RE = re.compile(r"^!\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\(([^)]+)\)[ \t]*(?:\n:width:`[^`]*`)?(?:\n:label:`([^`]+)`)?", re.M)
TABLE_CAPTION_RE = re.compile(r"^:(?!label:|width:|height:|begin_tab:|end_tab:|eqlabel:|numref:|eqref:|cite)([^\n`]+)\n:label:`([^`]+)`", re.M)
HEADING_RE = re.compile(r"^(#{1,4}) +(.+?)\s*$")
NO_AUTO_BEGIN, NO_AUTO_END = "@@no-auto-eq@@", "@@/no-auto-eq@@"


@dataclass
class Page:
    path: str  # chapter_x/y.md
    text: str  # cleaned source, directives still in place
    number: str | None  # "2.7", "2" for a chapter intro, None for front matter
    title: str = ""
    eq_labels: dict[str, str] = field(default_factory=dict)


@dataclass
class Chapter:
    folder: str
    number: str | None
    title: str
    intro: Page | None
    pages: list[Page] = field(default_factory=list)

    @property
    def paper_id(self) -> str:
        return "d2l-" + self.folder.removeprefix("chapter_")


# ── Cleaning ──


def _clean_code(info: str, body: str) -> str:
    if "toc" in info:
        return ""
    if "python" not in info:
        return f"```{info.strip('{}. ')}\n{body}```"
    lines = body.split("\n")
    tab = re.match(r"^(?:%%tab|#@tab)\s+(.+)$", lines[0]) if lines else None
    if tab:
        fws = {f.strip() for f in tab.group(1).split(",")}
        if FRAMEWORK not in fws and "all" not in fws:
            return ""
        lines = lines[1:]
    lines = [re.sub(r"\s*#@save\s*$", "", ln) for ln in lines if ln.strip() != "#@save"]
    code = "\n".join(lines).strip()
    if not code or "d2lbook.tab" in code or code.startswith("tab.interact_select"):
        return ""
    if all(ln.startswith(("import ", "from ")) for ln in code.split("\n") if ln.strip()):
        return ""  # the import cell every page repeats
    return f"```python\n{code}\n```"


def clean_source(text: str) -> str:
    text = SLIDES_RE.sub("", text)
    if (i := text.find("\n::: {.slide")) != -1:
        text = text[:i]
    text = text.replace("<!-- d2l:no-auto-eq -->", NO_AUTO_BEGIN).replace("<!-- /d2l:no-auto-eq -->", NO_AUTO_END)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(
        r"^:begin_tab:`([^`]+)`[ \t]*\n(.*?)\n?^:end_tab:[ \t]*$",
        lambda m: m.group(2) if FRAMEWORK in m.group(1) or "all" in m.group(1) else "",
        text,
        flags=re.S | re.M,
    )
    text = FENCE_RE.sub(lambda m: _clean_code(m.group(1), m.group(2)), text)
    # "staging" marks unpublished drafts: drop what only staging shows, keep what only it hides
    text = re.sub(r'^::: *\{\.content-visible when-profile="staging"\}.*?^:::[ \t]*$', "", text, flags=re.S | re.M)
    text = re.sub(r'\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\{\.content-visible when-profile="staging"\}', "", text)
    text = re.sub(r'\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\{\.content-hidden when-profile="staging"\}', r"\1", text)
    text = re.sub(r"^:(width|height):`[^`]*`[ \t]*\n", "", text, flags=re.M)
    text = re.sub(r"^(:::.*|:maxdepth:`[^`]*`)[ \t]*$", "", text, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def _eq_key(latex: str) -> str:
    return re.sub(r"\\tag\{[^}]*\}|\s+", "", latex)


def site_equation_tags(paths: list[str]) -> dict[str, dict[str, list[str]]]:
    """Equation numbers as printed on d2l.ai, per page: normalized LaTeX -> tags in page order."""
    import html

    import httpx

    from research_kb.config import HTTP_USER_AGENT

    def one(path: str) -> tuple[str, dict[str, list[str]]]:
        r = httpx.get(f"{SITE}/{path.replace('.md', '.html')}", timeout=90, headers={"User-Agent": HTTP_USER_AGENT})
        tags: dict[str, list[str]] = {}
        if r.status_code == 200:
            for m in re.finditer(r"\\\[(.*?)\\\]", html.unescape(r.text), flags=re.S):
                if t := re.search(r"\\tag\{([\d.]+)\}", m.group(1)):
                    tags.setdefault(_eq_key(m.group(1)), []).append(t.group(1))
        return path, tags

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as ex:
        return dict(ex.map(one, paths))


def tag_equations(text: str, num: str | None, site_tags: dict[str, list[str]] | None = None) -> tuple[str, dict[str, str]]:
    """Add `\\tag{2.7.1}` to display equations and return label -> number.

    With site_tags an equation gets the number d2l.ai prints for the same LaTeX, or none. Without, the count follows
    d2l's own rule (every `$$...$$`, multi-line `$$...`, labeled ones; not between no-auto markers), which differs
    from the site for about 4% of equations."""
    lines, out, labels, k, i, skip, in_code = text.split("\n"), [], {}, 0, 0, False, False
    while i < len(lines):
        line, s = lines[i], lines[i].strip()
        if s.startswith("```"):
            in_code = not in_code
        if s in (NO_AUTO_BEGIN, NO_AUTO_END):
            skip, i = s == NO_AUTO_BEGIN, i + 1
            continue
        if in_code or not s.startswith("$$"):
            out.append(line)
            i += 1
            continue
        eq, i = [line], i + 1
        auto = s.count("$$") >= 2 and len(s) > 4 or not s.endswith("$$")
        if not (s.count("$$") >= 2 and len(s) > 4):  # multi-line: up to a line ending in $$
            while i < len(lines):
                eq.append(lines[i])
                i += 1
                if eq[-1].strip().endswith("$$") or re.search(r"\$\$\s*:eqlabel:", eq[-1]):
                    break
        label = re.search(r":eqlabel:`([^`]+)`", eq[-1])
        if label:
            eq[-1] = eq[-1][: label.start()].rstrip()
        elif i < len(lines) and (label := re.match(r"^\s*:eqlabel:`([^`]+)`\s*$", lines[i])):
            i += 1
        tag = None
        if site_tags is not None:
            found = site_tags.get(_eq_key("\n".join(eq).replace("$$", "")))
            tag = found.pop(0) if found else None
        elif num and (label or (auto and not skip)):
            k += 1
            tag = f"{num}.{k}"
        if tag:
            if eq[-1].strip() == "$$" and len(eq) > 1:  # keep a bare closing "$$" line bare
                eq[-2] = f"{eq[-2]} \\tag{{{tag}}}"
            else:
                j = eq[-1].rfind("$$")
                eq[-1] = f"{eq[-1][:j]} \\tag{{{tag}}}{eq[-1][j:]}"
            if label:
                labels[label.group(1)] = tag
        out.extend(eq)
    return "\n".join(out), labels


def _outside_code(text: str) -> str:
    return FENCE_RE.sub("", text)


def is_stub(text: str) -> bool:
    prose = _outside_code(text)
    prose = re.sub(r"^(#.*|:label:.*)$", "", prose, flags=re.M)
    return len(prose.strip()) < STUB_CHARS


# ── Table of contents and numbering ──


def load_chapters(repo: Path, site_tags: dict[str, dict[str, list[str]]] | None = None) -> list[Chapter]:
    """Chapters in _quarto.yml order; front matter (the first part) is unnumbered, as on d2l.ai."""
    cfg = yaml.safe_load((repo / "_quarto.yml").read_text(encoding="utf-8"))
    chapters: list[Chapter] = []
    n = 0
    for pi, part in enumerate(x for x in cfg["book"]["chapters"] if isinstance(x, dict)):
        for f in part.get("chapters", []):
            path = f.replace(".qmd", ".md")
            folder, name = path.split("/")
            src = repo / path
            if not src.exists():
                continue
            text = clean_source(src.read_text(encoding="utf-8"))
            if not chapters or chapters[-1].folder != folder:
                numbered = pi > 0 and name == "index.md"
                if numbered:
                    n += 1
                chapters.append(Chapter(folder, str(n) if numbered else None, _page_title(text), None))
            ch = chapters[-1]
            if name == "index.md":
                page = ch.intro = Page(path, text, ch.number, ch.title)
            elif not is_stub(text):
                num = f"{ch.number}.{len(ch.pages) + 1}" if ch.number else None
                page = Page(path, text, num, _page_title(text))
                ch.pages.append(page)
            else:
                continue
            tags = site_tags.get(path) if site_tags is not None else None
            page.text, page.eq_labels = tag_equations(page.text, page.number, tags if site_tags is None or tags is not None else {})
    return [c for c in chapters if c.pages or (c.intro and not is_stub(c.intro.text))]


def _page_title(text: str) -> str:
    m = re.search(r"^# +(.+?)\s*$", _outside_code(text), flags=re.M)
    return m.group(1) if m else ""


@dataclass
class Target:
    kind: str  # section | chapter | figure | equation | table | exercise
    number: str | None
    title: str = ""


def build_labels(chapters: list[Chapter]) -> dict[str, Target]:
    labels: dict[str, Target] = {}
    for ch in chapters:
        for page in ([ch.intro] if ch.intro else []) + ch.pages:
            num = page.number
            text = _outside_code(page.text)
            counters = [0, 0, 0]
            for m in re.finditer(r"^(#{1,3}) +(.+?)\s*\n:label:`([^`]+)`|^(#{2,3}) +(.+?)\s*$", text, flags=re.M):
                level = len(m.group(1) or m.group(4))
                title = m.group(2) or m.group(5)
                if level >= 2:
                    counters[level - 1] += 1
                    if level == 2:
                        counters[2] = 0
                if not m.group(3):
                    continue
                if level == 1:
                    kind = "chapter" if page is ch.intro else "section"
                    labels[m.group(3)] = Target(kind, num, title)
                else:
                    sub = ".".join(str(c) for c in counters[1:level])
                    labels[m.group(3)] = Target("section", f"{num}.{sub}" if num else None, title)
            for lab, n in page.eq_labels.items():
                labels[lab] = Target("equation", n)
            k = 0
            for m in FIGURE_RE.finditer(text):  # d2l.ai numbers every captioned figure
                if m.group(1).strip():
                    k += 1
                    if m.group(3):
                        labels[m.group(3)] = Target("figure", f"{num}.{k}" if num else None)
            k = 0
            for m in TABLE_CAPTION_RE.finditer(text):
                k += 1
                labels[m.group(2)] = Target("table", f"{num}.{k}" if num else None)
            ex = re.search(r"^## Exercises\s*$(.*?)(?=^## |\Z)", text, flags=re.M | re.S)
            if ex:
                item = 0
                for line in ex.group(1).split("\n"):
                    if re.match(r"^\d+\.\s", line):
                        item += 1
                    for lab in re.findall(r":exlabel:`([^`]+)`", line):
                        labels[lab] = Target("exercise", str(item))
    return labels


def render_ref(label: str, labels: dict[str, Target]) -> str:
    t = labels.get(label)
    if t is None:
        return label  # unknown target: keep the label, never a wrong digit
    if t.number is None and t.kind in ("figure", "table"):
        return t.kind.capitalize()  # unnumbered front matter, printed so on d2l.ai too
    if t.number is None and t.kind not in ("section", "chapter"):
        return label
    if t.kind in ("section", "chapter"):
        word = "Chapter" if t.kind == "chapter" else "Section"
        return f"{word} {t.number} ({t.title})" if t.number else f"{t.title}"
    if t.kind == "equation":
        return f"({t.number})"
    if t.kind == "exercise":
        return t.number
    return f"{t.kind.capitalize()} {t.number}"


# ── Bibliography ──


def parse_bib(text: str) -> dict[str, dict[str, str]]:
    entries: dict[str, dict[str, str]] = {}
    for m in re.finditer(r"@\w+\s*\{\s*([^,\s]+)\s*,", text):
        i, depth, fields_start = m.end(), 1, m.end()
        while i < len(text) and depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        body = text[fields_start : i - 1]
        fields: dict[str, str] = {}
        for fm in re.finditer(r"(\w+)\s*=\s*", body):
            j = fm.end()
            if j < len(body) and body[j] == "{":
                d, k = 0, j
                while k < len(body):
                    d += {"{": 1, "}": -1}.get(body[k], 0)
                    k += 1
                    if d == 0:
                        break
                val = body[j + 1 : k - 1]
            else:
                val = re.match(r'"([^"]*)"|([^,\n]*)', body[j:]).group(0).strip('" ')
            fields.setdefault(fm.group(1).lower(), re.sub(r"[{}]|\s+", lambda x: " " if x.group(0).isspace() else "", val).strip())
        entries[m.group(1)] = fields
    return entries


def _last_names(entry: dict[str, str]) -> list[str]:
    names = []
    for a in re.split(r"\s+and\s+", entry.get("author", "")):
        a = a.strip()
        if a:
            names.append(a.split(",")[0].strip() if "," in a else a.split()[-1])
    return names


def short_cite(entry: dict[str, str]) -> str:
    names = [_unlatex(n) for n in _last_names(entry)]
    who = names[0] if len(names) == 1 else " and ".join(names) if len(names) == 2 else f"{names[0]} et al." if names else "?"
    return f"{who}, {entry.get('year', 'n.d.')}"


ACCENTS = {"'": "\u0301", "`": "\u0300", '"': "\u0308", "^": "\u0302", "~": "\u0303", "c": "\u0327"}


def _unlatex(s: str) -> str:
    import unicodedata

    s = re.sub(r"\\([`'\"^~c])\s*\{?\\?([A-Za-z])\}?", lambda m: unicodedata.normalize("NFC", m.group(2) + ACCENTS[m.group(1)]), s)
    return s.replace("\\&", "&").replace("--", "-")


def full_ref(entry: dict[str, str]) -> str:
    venue = entry.get("journal") or entry.get("booktitle") or entry.get("publisher") or entry.get("howpublished", "")
    parts = (f"{entry.get('author', '').replace(' and ', ', ')} ({entry.get('year', 'n.d.')}).", f"{entry.get('title', '')}.", f"{venue}." if venue else "")
    return _unlatex(" ".join(p for p in parts if p.strip(". ")))


# ── Rendering one chapter ──


def render_chapter(ch: Chapter, labels: dict[str, Target], bib: dict[str, dict[str, str]]) -> tuple[str, str, list[str], list[tuple[str, str, str]]]:
    """Return (abstract, body, references, figures as (source path, label number or '', caption))."""
    cited: list[str] = []
    figures: list[tuple[str, str, str]] = []

    def cite(m: re.Match) -> str:
        keys = [k.strip() for k in m.group(2).split(",") if k.strip()]
        for k in keys:
            if k in bib and k not in cited:
                cited.append(k)
        if m.group(1) == "citet":
            return "; ".join(f"{short_cite(bib[k]).replace(', ', ' (')})" if k in bib else k for k in keys)
        return "(" + "; ".join(short_cite(bib[k]) if k in bib else k for k in keys) + ")"

    def figure(m: re.Match, page: Page, seen: list[int]) -> str:
        caption = m.group(1).strip()
        if caption:
            seen[0] += 1
        num = f"{page.number}.{seen[0]}" if caption and page.number else None
        figures.append((str(Path(page.path).parent / m.group(2)), num or "", caption))
        n = len(figures)
        head = f"*Fig. {num}: {caption}*" if num else f"*Figure: {caption}*"
        return f"{head}\n> *[image {num or n}: get_paper_figure('{ch.paper_id}', {n})]*"

    def render(page: Page, shift: int) -> str:
        text = page.text
        seen = [0]
        text = FIGURE_RE.sub(lambda m: figure(m, page, seen), text)
        text = TABLE_CAPTION_RE.sub(lambda m: f"*{render_ref(m.group(2), labels)}: {m.group(1).strip()}*", text)
        text = re.sub(r":eqref:`([^`]+)`", lambda m: render_ref(m.group(1), labels), text)
        text = re.sub(r":(?:num)?ref:`{1,2}([^`]+?)`{1,2}", lambda m: render_ref(m.group(1), labels), text)
        text = re.sub(r":exref:`([^`]+)`", lambda m: render_ref(m.group(1), labels), text)
        text = re.sub(r"[ \t]*:exlabel:`[^`]+`", "", text)
        text = re.sub(r":(citet|citep|cite):`([^`]+)`", cite, text)
        text = LABEL_LINE_RE.sub("", text)
        # Headings: page "# T" -> "## 2.7 T", "## H" -> "### 2.7.k H", "### H" -> "#### 2.7.k.m H"
        out, counters, in_code = [], [0, 0], False
        for line in text.split("\n"):
            if line.startswith("```"):
                in_code = not in_code
            m = None if in_code else HEADING_RE.match(line)
            if m:
                level, title = len(m.group(1)), m.group(2)
                if level == 1:
                    line = f"{'#' * (1 + shift)} {page.number + ' ' if page.number else ''}{title}"
                elif level <= 3:
                    counters[level - 2] += 1
                    if level == 2:
                        counters[1] = 0
                    sub = ".".join(str(c) for c in counters[: level - 1])
                    line = f"{'#' * (level + shift)} {page.number + '.' + sub + ' ' if page.number else ''}{title}"
                else:
                    line = f"{'#' * (level + shift)} {title}"
            out.append(line)
        return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()

    abstract = ""
    if ch.intro:
        intro = render(ch.intro, 1)
        intro = re.sub(r"^#{2} .*\n?", "", intro, count=1)  # chapter title is the record title
        abstract = re.sub(r"^#{3,} +(.+)$", r"**\1**", intro, flags=re.M).strip()
    body = "\n\n".join(render(p, 1) for p in ch.pages)
    return abstract, body, [full_ref(bib[k]) for k in cited], figures


def _render_figure_to_png(path: Path, out_path: Path) -> None:
    """Render a figure asset (SVG/PDF/image) to an opaque white-background PNG."""
    if path.suffix.lower() == ".svg":
        raw_svg = path.read_text(encoding="utf-8", errors="replace")
        # PyMuPDF turns CSS var(...) fills into opaque black; replace with neutral light grey/none safely.
        cleaned_svg = re.sub(r"var\([^,)]+,\s*([^)]+)\)", r"\1", raw_svg)
        cleaned_svg = re.sub(r"fill\s*:\s*var\([^)]+\)", "fill:#f4f4f5", cleaned_svg)
        cleaned_svg = re.sub(r'fill="var\([^)]+\)"', 'fill="#f4f4f5"', cleaned_svg)
        cleaned_svg = re.sub(r"stroke\s*:\s*var\([^)]+\)", "stroke:#171717", cleaned_svg)
        cleaned_svg = re.sub(r'stroke="var\([^)]+\)"', 'stroke="#171717"', cleaned_svg)
        doc = pymupdf.open(stream=cleaned_svg.encode("utf-8"), filetype="svg")
    else:
        doc = pymupdf.open(path)
    try:
        pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(1.5, 1.5), alpha=False)
        pix.save(out_path)
    finally:
        doc.close()


def save_chapter_figures(repo: Path, pid: str, figures: list[tuple[str, str, str]]) -> None:
    out = FIGURES_DIR / pid
    out.mkdir(parents=True, exist_ok=True)
    index = []
    for n, (src, num, caption) in enumerate(figures, 1):
        path = (repo / src).resolve()
        if not path.exists():
            continue
        _render_figure_to_png(path, out / f"fig{n}.png")
        index.append({"figure": n, "label": num, "page": None, "caption": f"Fig. {num}: {caption}" if num else caption, "file": f"fig{n}.png", "full_page_fallback": False})
    (out / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")


def build_book(repo: Path, published: str, use_site: bool = True) -> list[tuple[CleanedPaper, list[tuple[str, str, str]]]]:
    from research_kb.cleaner import assemble_cleaned_paper

    chapters = load_chapters(repo)
    if use_site:  # equation numbers exactly as printed on d2l.ai
        paths = [p.path for c in chapters for p in ([c.intro] if c.intro else []) + c.pages]
        chapters = load_chapters(repo, site_equation_tags(paths))
    labels = build_labels(chapters)
    bib = parse_bib((repo / "d2l.bib").read_text(encoding="utf-8"))
    papers = []
    for ch in chapters:
        abstract, body, refs, figures = render_chapter(ch, labels, bib)
        meta = PaperMeta(
            paper_id=ch.paper_id,
            title=f"{BOOK}, Ch. {ch.number}: {ch.title}" if ch.number else f"{BOOK}: {ch.title}",
            published=published,
            venue=BOOK,
            abstract=abstract,
            url=f"{SITE}/{ch.folder}/index.html",
            source_type="book",
            extraction_method="book_markdown",
            tags=["d2l"],
        )
        papers.append((assemble_cleaned_paper(meta, body, refs), figures))
    return papers


def import_book(repo: Path, published: str) -> list[str]:
    """Write papers/, cards/, refs/, figures/ and the index for every chapter; return the chapter ids."""
    from research_kb.config import load_topic_definitions
    from research_kb.pipeline import _write_paper_artifacts
    from research_kb.store import ResearchStore
    from research_kb.topics import rebuild_index_and_topics

    store = ResearchStore()
    ids = []
    for paper, figures in build_book(repo, published):
        save_chapter_figures(repo, paper.meta.paper_id, figures)
        _, _, card_text = _write_paper_artifacts(paper, force_card=False)
        store.upsert_paper(paper, card_text, compute_embeddings=True)
        ids.append(paper.meta.paper_id)
        print(f"OK [{paper.meta.paper_id}] {paper.meta.title} (~{paper.meta.est_tokens:,} tok, {len(figures)} figures)", flush=True)
    rebuild_index_and_topics(store.list_papers(limit=100000), topic_defs=load_topic_definitions())
    return ids
