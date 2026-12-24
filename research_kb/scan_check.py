"""Two readings of one page compared word by word. Words read differently, or breaking a rule, wait for a person."""

from __future__ import annotations

import re
from datetime import date
from difflib import SequenceMatcher

from research_kb.ocr_cyrillic import Line

SURE = 0.90  # a number with a digit below this score is checked even when both readings agree
CERTAIN = 0.99  # a word without digits read this surely needs no check: the other reading is nearly always the wrong one
POOR_SHARE = 0.2  # where the readings part on more words than this, one program has failed on the whole page
_LOOKALIKE = str.maketrans("AaBEeKkMHOoPpCcTXxyY", "АаВЕеКкМНОоРрСсТХхуУ")
_SAME = str.maketrans({"ё": "е", "Ё": "Е", "–": "-", "—": "-", "−": "-", "«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "’": "'", "‘": "'"})


def _plain(text: str) -> str:
    """Differences nobody needs to look at: kinds of dashes and quotes, е and ё, Latin letters that look Cyrillic."""
    return text.translate(_SAME).translate(_LOOKALIKE).replace("№", "N")


def _one_alphabet(word: str) -> str:
    """A Latin letter inside a Cyrillic word is a misreading of its Cyrillic twin."""
    return word.translate(_LOOKALIKE) if re.search(r"[А-Яа-яЁёӘ-ӿ]", word) else word


def _words(line: Line) -> list[dict]:
    out, cur = [], []
    for ch in [*line.chars, None]:
        if ch is not None and ch.text != " ":
            cur.append(ch)
            continue
        if cur:
            step = (cur[-1].x - cur[0].x) / max(1, len(cur) - 1) if len(cur) > 1 else (line.box[3] - line.box[1]) * 0.5
            half = (line.box[3] - line.box[1]) / 2
            y = sum(c.y for c in cur) / len(cur)
            out.append(
                {
                    "text": _one_alphabet("".join(c.text for c in cur)),
                    "box": [cur[0].x - step / 2, y - half, cur[-1].x + step / 2, y + half],
                    "score": min(c.score for c in cur),
                }
            )
            cur = []
    return out


def _compare(words: list[dict], other: list[list]) -> list[dict]:
    """Sets `alt`: what Tesseract read in the same place, or None when both agree. Then its spaces are used: it sees them better."""
    ours = "".join(_plain(w["text"]) for w in words)
    theirs = "".join(_plain(t[4]) for t in other)
    original = [("" if i or not n else " ") + c for n, t in enumerate(other) for i, c in enumerate(t[4])]
    where = [0] * (len(ours) + 1)  # index in `theirs` for every index in `ours`
    same = [False] * len(ours)
    for op, a, b, c, d in SequenceMatcher(None, ours, theirs, autojunk=False).get_opcodes():
        for i in range(a, b):
            where[i] = c + min(i - a, d - c)
            same[i] = op == "equal"
        where[b] = d
    starts, at = set(), 0  # where the words of Tesseract begin
    for t in other:
        starts.add(at)
        at += len(t[4])
    out: list[dict] = []
    pos = last = 0
    for w in words:
        end = pos + len(w["text"])
        a, b = where[pos], where[end]
        w["alt"] = None if all(same[pos:end]) and b - a == end - pos else "".join(original[a:b]).strip()
        pos = end
        text, box = w["text"], w["box"]
        if w["alt"] is not None:
            out.append(w)
            continue
        if out and out[-1]["alt"] is None and a == last and a not in starts and text[0].isdigit() and out[-1]["text"][-1].isdigit():
            out[-1].update(text=out[-1]["text"] + text, box=[*out[-1]["box"][:2], *box[2:]], score=min(out[-1]["score"], w["score"]))
            last = b
            continue
        last = b
        cuts = [k - a for k in range(a + 1, b) if k in starts and not (text[k - a - 1].isdigit() and text[k - a].isdigit())]
        step = (box[2] - box[0]) / max(1, len(text))
        for i, j in zip([0, *cuts], [*cuts, len(text)]):
            out.append({**w, "text": text[i:j], "box": [box[0] + i * step, box[1], box[0] + j * step, box[3]]})
    return out


def _must_check(w: dict) -> str:
    alt = w["alt"]
    if alt is None:
        return "Число прочитано неуверенно" if w["score"] < SURE and re.search(r"\d", w["text"]) else ""
    if not alt:
        return "Прочитано только один раз"
    mine, theirs = _plain(w["text"]).lower(), _plain(alt).lower()
    fuller = " " in theirs or (mine in theirs and mine != theirs)  # letters or a space may be lost
    if w["score"] >= CERTAIN and not fuller and not re.search(r"\d", mine + theirs):
        return ""
    return "Два чтения разошлись"


def _check_digit(digits: list[int], weights: list[int]) -> int:
    return sum(d * w for d, w in zip(digits, weights)) % 11


def _bad_number(word: str, before: str) -> str:
    """Numbers with built-in control digits, and dates that do not exist."""
    m = re.fullmatch(r"\D*(\d{1,2})\.(\d{1,2})\.(\d{4})\D*", word)
    if m:
        try:
            date(int(m[3]), int(m[2]), int(m[1]))
        except ValueError:
            return "Такой даты нет"
    digits = [int(c) for c in re.sub(r"\D", "", word)] if re.fullmatch(r"\W*\d{10,12}\W*", word) else []
    if not digits:
        return ""
    if re.search(r"\bинн\W*$", before, re.I):
        w = [3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8]
        if len(digits) == 10:
            ok = _check_digit(digits, w[2:]) % 10 == digits[9]
        else:
            ok = len(digits) == 12 and _check_digit(digits, w[1:]) % 10 == digits[10] and _check_digit(digits, w) % 10 == digits[11]
        return "" if ok else "Контрольная цифра ИНН не сходится"
    if re.search(r"\b(?:иин|бин|жсн|бсн)\W*$", before, re.I):
        c = -1
        if len(digits) == 12:
            c = _check_digit(digits, list(range(1, 12)))
            if c == 10:
                c = _check_digit(digits, [3, 4, 5, 6, 7, 8, 9, 10, 11, 1, 2])
        return "" if c == digits[-1] else "Контрольная цифра ИИН/БИН не сходится"
    return ""


def is_poor_reading(lines: list[list[dict]]) -> bool:
    words = [w for ln in lines for w in ln]
    return sum(w["alt"] is not None for w in words) > max(5, POOR_SHARE * len(words))


def compare_page(lines: list[Line], tesseract: list[list]) -> list[list[dict]]:
    """Lines of words: text, box, and `why` with `alt` for the words a person must look at."""
    left = list(tesseract)
    out: list[list[dict]] = []
    for line in lines:
        words = _words(line)
        if not words:
            continue
        x0, y0, x1, y1 = line.box
        pad = (y1 - y0) * 0.5
        mine = [t for t in left if x0 - pad <= (t[0] + t[2]) / 2 <= x1 + pad and y0 <= (t[1] + t[3]) / 2 <= y1]
        left = [t for t in left if t not in mine]
        words = _compare(words, sorted(mine, key=lambda t: t[0]))
        for w in words:
            if why := _must_check(w):
                w["why"] = why
        out.append(words)
    # words that only Tesseract saw: a whole line may be missing
    for t in left:
        if len(re.findall(r"[^\W_]", t[4])) >= 3 or re.search(r"\d\d", t[4]):
            out.append([{"text": _one_alphabet(t[4]), "box": list(t[:4]), "score": 0.0, "alt": "", "why": "Прочитано только один раз"}])
    if is_poor_reading(out):
        # hundreds of marks would say nothing: the page gets a warning as a whole, the marks show the unsure words
        for w in (w for ln in out for w in ln if "why" in w and w["score"] >= CERTAIN):
            del w["why"]
    before = ""
    for words in out:
        for w in words:
            if bad := _bad_number(w["text"], before):
                w["why"] = bad
            before = f"{before} {w['text']}"[-40:]
    return out
