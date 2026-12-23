"""Extraction quality audit: scan papers/*.md for known defect signatures (no LLM, no network).

Usage: python evals/extraction_audit.py [--details]
Reports per-paper defects, the gate score each paper gets, and whether known real defects are caught.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research_kb.cleaner import EXPL3_VOMIT_RE, detect_markdown_defects, score_cleaned_markdown  # noqa: E402
from research_kb.figures import FIGURE_LINE_RE, _caption_key, _next_non_marker_is_table, load_figure_index  # noqa: E402

ENDING_RE = re.compile(r"conclu|summary|discussion|limitation", re.IGNORECASE)

# Checked on arxiv.org/html (2026-12-19): these papers have no conclusion section at all.
NO_CONCLUSION_IN_SOURCE = {"2512.13607", "2605.13684"}
# Real defects reported by subagents while reading papers (2026-12-18); the audit must catch these.
KNOWN_DEFECTS: dict[str, str] = {}
# Defects fixed by the quality-gated re-ingest (2026-12-19); they must stay fixed.
KNOWN_FIXED = {
    "2609.25657": "expl3_macro_vomit",
    "2612.04701": "missing_refs",
    "2610.25011": "table_shape",  # rowspan headers, fixed 2026-12-19
    "2610.06926": "caption_without_table",  # span.ltx_tabular tables, fixed 2026-12-19
    "2610.14224": "leaked_macros",  # LaTeX macros (\logo, \makecell), fixed 2026-12-19
    "2612.00511": "leaked_macros",  # \colorsquare inside \textbf, fixed 2026-12-19
    "2609.25657": "table_shape",  # \shortstack line breaks split rows, fixed 2026-12-19
}


def _body(text: str) -> str:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5 :]
    return text


def audit_paper(pid: str, text: str, refs_count: int) -> dict[str, int]:
    """Gate's own content detectors plus corpus-level checks the gate cannot see (refs file, ending section)."""
    body = _body(text)
    flags = detect_markdown_defects(body)
    expl3 = len(EXPL3_VOMIT_RE.findall(body))
    if expl3:
        flags["expl3_macro_vomit"] = expl3
    book = re.search(r"^extraction_method: (book_markdown|document|ocr)$", text.split("\n---\n", 1)[0], re.M)  # chapters need no bibliography or conclusion
    if refs_count == 0 and not book:
        flags["missing_refs"] = 1
    if pid not in NO_CONCLUSION_IN_SOURCE and not book and not any(ENDING_RE.search(ln) for ln in body.split("\n") if ln.startswith("## ")):
        flags["no_ending_section"] = 1
    body_lines = body.split("\n")
    saved = load_figure_index(pid)
    saved_nums = {f["figure"] for f in saved}
    saved_keys = [k for f in saved if len(k := _caption_key(f.get("caption", ""))) >= 18]
    missing_figs: set[int] = set()
    for idx, ln in enumerate(body_lines):
        m = FIGURE_LINE_RE.match(ln)
        if not m or _next_non_marker_is_table(body_lines, idx):
            continue
        fnum = int(m.group(1))
        ckey = _caption_key(ln)
        if fnum in saved_nums:
            continue
        if len(ckey) >= 18 and any(ckey.startswith(sk[:32]) or sk.startswith(ckey[:32]) for sk in saved_keys):
            continue
        missing_figs.add(fnum)
    if missing_figs:
        flags["figure_missing"] = len(missing_figs)
    if full := sum(bool(f.get("full_page_fallback")) for f in saved):
        flags["figure_full_page"] = full
    return flags


def main() -> None:
    details = "--details" in sys.argv
    db = sqlite3.connect(ROOT / "index" / "research.db")
    results = []
    for path in sorted((ROOT / "papers").glob("*.md")):
        pid = path.stem
        text = path.read_text(encoding="utf-8")
        ref_path = ROOT / "refs" / f"{pid}.json"
        refs = json.loads(ref_path.read_text(encoding="utf-8")).get("references", []) if ref_path.exists() else []
        flags = audit_paper(pid, text, len(refs))
        first_main = db.execute(
            "select is_appendix from sections where paper_id=? and level=2 and lower(heading)!='abstract' order by sec_order limit 1",
            (pid,),
        ).fetchone()
        if first_main and first_main[0]:
            flags["appendix_misflag"] = 1
        gate, _ = score_cleaned_markdown(_body(text), refs)
        results.append((pid, gate, flags))

    totals: dict[str, int] = {}
    for _, _, flags in results:
        for k in flags:
            totals[k] = totals.get(k, 0) + 1

    clean = sum(1 for _, _, f in results if not f)
    passed_with_defects = [(p, g, f) for p, g, f in results if g >= 88 and set(f) - {"no_ending_section"}]
    print(f"papers: {len(results)} | clean: {clean} | with defects: {len(results) - clean}")
    print("defect counts (papers):", json.dumps(dict(sorted(totals.items(), key=lambda x: -x[1]))))
    print(f"gate blind spots (gate>=88 but real defect): {len(passed_with_defects)}")

    by_id = {p: f for p, _, f in results}
    caught = {pid: KNOWN_DEFECTS[pid] in by_id.get(pid, {}) for pid in KNOWN_DEFECTS}
    print(f"known defects caught: {sum(caught.values())}/{len(caught)}", {p: ("ok" if c else "MISSED") for p, c in caught.items()})
    regressed = [pid for pid, k in KNOWN_FIXED.items() if k in by_id.get(pid, {})]
    print(f"fixed defects still fixed: {len(KNOWN_FIXED) - len(regressed)}/{len(KNOWN_FIXED)}", regressed or "")

    if details:
        for pid, gate, flags in results:
            if flags:
                print(f"  {pid} gate={gate} {flags}")


if __name__ == "__main__":
    main()
