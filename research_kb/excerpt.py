"""Return only the passages of a long section that answer the reader's questions."""

from __future__ import annotations

import math
import re

from .models import estimate_tokens

GAP = "[...]"
MAX_PER_PHRASE = 3
HEADING = re.compile(r"\s*(#{1,6} .+|\*\*[^*\n]+\*\*:?)\s*")
UNDER_HEADING = 350  # tokens of text that come along with a matching heading


def split_blocks(text: str) -> list[tuple[str, str]]:
    """Split into (table header, block). Code fences and $$ formulas stay whole; tables and lists split by row."""
    chunks: list[list[str]] = [[]]
    fence = ""
    for line in text.split("\n"):
        s = line.strip()
        if fence:
            chunks[-1].append(line)
            if s.startswith(fence):
                fence = ""
        elif s.startswith("```") or s == "$$":
            fence = s[:3]
            if chunks[-1] and not chunks[-1][-1].rstrip().endswith(":"):
                chunks.append([])
            chunks[-1].append(line)
        elif not s:
            # an introduction ("... as follows:") keeps the code or formula that comes next
            if chunks[-1] and not chunks[-1][-1].rstrip().endswith(":"):
                chunks.append([])
        else:
            chunks[-1].append(line)
    blocks: list[tuple[str, str]] = []
    for lines in chunks:
        if not lines:
            continue
        body = "\n".join(lines)
        rows = [i for i, x in enumerate(lines) if x.lstrip().startswith("|")]
        if "```" in body or "$$" in body:
            blocks.append(("", body))
        elif len(rows) > 2 and re.fullmatch(r"[\s|:-]+", lines[rows[1]]):
            head = "\n".join(lines[: rows[1] + 1])
            blocks += [(head, x) for x in lines[rows[1] + 1:]]
        elif len(lines) > 1 and len(body) > 1200:
            blocks += [("", x) for x in lines]
        else:
            blocks.append(("", body))
    return blocks


def _terms(text: str) -> set[str]:
    return set(re.findall(r"\w{2,}", text.lower()))


def excerpt(text: str, find: str, max_tokens: int) -> tuple[str, list[str]]:
    """Best passages for each phrase of `find` (separated by ';'), in document order, and the phrases not found."""
    blocks = split_blocks(text)
    words = [_terms(b) for _, b in blocks]
    df: dict[str, int] = {}
    for w in words:
        for t in w:
            df[t] = df.get(t, 0) + 1
    ranked: list[list[int]] = []
    missing: list[str] = []
    for phrase in [p.strip() for p in find.split(";") if p.strip()]:
        need = _terms(phrase)
        weight = {t: math.log(1 + len(blocks) / df[t]) if t in df else math.log(1 + len(blocks)) for t in need}
        total = sum(weight.values()) or 1.0
        low = phrase.lower()
        scores = [
            sum(weight[t] for t in need & w) / total
            + (low in b.lower())
            + 0.5 * (low in b[: len(phrase) + 8].lower())  # the row, item or heading that defines it
            for w, (_, b) in zip(words, blocks)
        ]
        best = max(scores, default=0.0)
        if best < 0.4:
            missing.append(phrase)
            continue
        order = sorted((i for i, s in enumerate(scores) if s >= 0.6 * best), key=lambda i: (-scores[i], i))
        ranked.append(order[:MAX_PER_PHRASE])
    chosen: set[int] = set()
    used = 0
    for rank in range(MAX_PER_PHRASE):  # every phrase gets its best passage before any gets a second one
        for order in ranked:
            if rank < len(order) and order[rank] not in chosen:
                cost = estimate_tokens(blocks[order[rank]][1])
                if chosen and used + cost > max_tokens:
                    continue
                chosen.add(order[rank])
                used += cost
                if HEADING.fullmatch(blocks[order[rank]][1]):  # a heading answers nothing: take the text under it
                    extra = 0
                    for j in range(order[rank] + 1, len(blocks)):
                        cost = estimate_tokens(blocks[j][1])
                        if HEADING.fullmatch(blocks[j][1]) or (extra and extra + cost > UNDER_HEADING) or used + cost > max_tokens:
                            break
                        chosen.add(j)
                        extra += cost
                        used += cost
    for i in list(chosen):  # name the subsection each passage comes from
        above = next((j for j in range(i, -1, -1) if HEADING.fullmatch(blocks[j][1])), None)
        if above is not None:
            chosen.add(above)
    out: list[str] = []
    last, head = -1, ""
    for i in sorted(chosen):
        h, body = blocks[i]
        if i != last + 1:
            out.append(GAP)
        if h and h != head:
            out.append(h)
        limit = int(max_tokens * 3.8)
        out.append(body if len(body) <= limit else body[:limit] + " " + GAP)
        last, head = i, h
    if chosen and last != len(blocks) - 1:
        out.append(GAP)
    return "\n".join(out), missing
