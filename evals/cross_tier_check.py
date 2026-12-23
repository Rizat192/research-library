"""Deterministic HTML vs. LaTeX numeric cross-check for arXiv papers (zero LLM tokens).

Compares extracted Markdown table numbers and decimal/percentage claims between arXiv's
LaTeXML HTML render and its raw LaTeX source tarball to catch silent column drops,
sign flips, or missing result tables before citing numbers in research or a thesis.

Usage:
    python evals/cross_tier_check.py --limit 10
    python evals/cross_tier_check.py --tag time-series --limit 15 --out logs/cross_tier_report.json
    python evals/cross_tier_check.py --paper-id 2612.07395
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research_kb.cleaner import (  # noqa: E402
    clean_arxiv_html,
    clean_latex_source,
    score_cleaned_markdown,
)
from research_kb.config import DB_PATH, HTTP_USER_AGENT  # noqa: E402
from research_kb.fetcher import _extract_tex_and_bbl_from_tar  # noqa: E402

CACHE_DIR = ROOT / ".cache" / "cross_check"
_TABLE_SEP_RE = re.compile(r"^\s*\|[\s\-:|]+\|\s*$")
# Meaningful numeric tokens: decimals (12.34, .85, -0.42), percentages (79.5%), or >=2-digit values with decimals/signs
_DECIMAL_OR_PCT_RE = re.compile(r"(?<![A-Za-z0-9_])([+-]?(?:\d+\.\d+|\.\d+)(?:%|×|x)?|[+-]?\d+%(?![A-Za-z0-9]))")
_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")


def _normalize_num(tok: str) -> str:
    s = tok.strip().lower().replace("×", "x")
    suffix = ""
    if s.endswith(("%", "x")):
        suffix = s[-1]
        s = s[:-1]
    if s.startswith("+"):
        s = s[1:]
    if s.startswith("."):
        s = "0" + s
    if s.startswith("-."):
        s = "-0" + s[1:]
    try:
        val = float(s)
        # Canonicalize trailing zeros: 12.30 -> 12.3, -0.0 -> 0
        if val == 0.0:
            val = 0.0
        canon = f"{val:.6g}"
    except ValueError:
        canon = s
    return canon + suffix


def extract_table_and_body_numbers(md: str) -> tuple[collections.Counter[str], collections.Counter[str], int]:
    """Return (table_numbers, body_decimal_numbers, table_count) from cleaned Markdown."""
    table_nums: collections.Counter[str] = collections.Counter()
    body_nums: collections.Counter[str] = collections.Counter()
    lines = md.splitlines()
    table_count = 0
    in_table = False
    in_code = False

    for ln in lines:
        s = ln.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if s.startswith("|") and s.endswith("|"):
            if not in_table:
                in_table = True
                table_count += 1
            if _TABLE_SEP_RE.match(s):
                continue
            for m in _DECIMAL_OR_PCT_RE.finditer(s):
                tok = _normalize_num(m.group(1))
                if not _YEAR_RE.match(tok):
                    table_nums[tok] += 1
        else:
            in_table = False
            for m in _DECIMAL_OR_PCT_RE.finditer(s):
                tok = _normalize_num(m.group(1))
                if not _YEAR_RE.match(tok):
                    body_nums[tok] += 1
    return table_nums, body_nums, table_count


def multiset_overlap(a: collections.Counter[str], b: collections.Counter[str]) -> tuple[float, list[str], list[str]]:
    """Return (weighted_jaccard, top_only_in_a, top_only_in_b)."""
    union = a | b
    total_union = sum(union.values())
    if total_union == 0:
        return 1.0, [], []
    inter = a & b
    score = sum(inter.values()) / total_union
    only_a = [k for k, _ in (a - b).most_common(8)]
    only_b = [k for k, _ in (b - a).most_common(8)]
    return round(score, 4), only_a, only_b


def _fetch_cached(url: str, cache_path: Path, client: httpx.Client, refresh: bool, delay: float) -> bytes | None:
    if not refresh and cache_path.exists():
        raw = cache_path.read_bytes()
        return raw if raw else None
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    if delay > 0:
        time.sleep(delay)
    try:
        resp = client.get(url)
        if resp.status_code == 200 and resp.content:
            cache_path.write_bytes(resp.content)
            return resp.content
        cache_path.write_bytes(b"")  # negative cache
        return None
    except httpx.HTTPError:
        return None


def compare_paper_tiers(
    paper_id: str,
    client: httpx.Client,
    refresh: bool = False,
    delay: float = 0.6,
) -> dict[str, Any]:
    """Compare HTML vs LaTeX cleaned outputs for one arXiv paper."""
    pdir = CACHE_DIR / paper_id
    html_bytes = _fetch_cached(f"https://arxiv.org/html/{paper_id}", pdir / "html.bin", client, refresh, delay)
    src_bytes = _fetch_cached(f"https://arxiv.org/e-print/{paper_id}", pdir / "src.bin", client, refresh, delay)

    if not html_bytes or not src_bytes:
        return {
            "paper_id": paper_id,
            "status": "skipped",
            "reason": f"missing_tier(html={bool(html_bytes)}, latex={bool(src_bytes)})",
        }

    html_md, html_refs, _, ltx_errs = clean_arxiv_html(html_bytes.decode("utf-8", errors="replace"))
    html_score, html_issues = score_cleaned_markdown(html_md, html_refs, ltx_error_count=ltx_errs)

    tex_pair = _extract_tex_and_bbl_from_tar(src_bytes)
    if not tex_pair:
        return {"paper_id": paper_id, "status": "skipped", "reason": "unreadable_latex_archive"}
    tex_md, tex_refs, _ = clean_latex_source(tex_pair[0], tex_pair[1])
    tex_score, tex_issues = score_cleaned_markdown(tex_md, tex_refs)

    h_tbl, h_body, h_tcnt = extract_table_and_body_numbers(html_md)
    l_tbl, l_body, l_tcnt = extract_table_and_body_numbers(tex_md)

    tbl_jaccard, tbl_html_only, tbl_latex_only = multiset_overlap(h_tbl, l_tbl)
    body_jaccard, body_html_only, body_latex_only = multiset_overlap(h_body, l_body)

    flagged = (
        (max(h_tcnt, l_tcnt) > 0 and min(h_tcnt, l_tcnt) == 0)
        or (sum((h_tbl | l_tbl).values()) >= 10 and tbl_jaccard < 0.65)
        or (sum((h_body | l_body).values()) >= 10 and body_jaccard < 0.65)
    )
    return {
        "paper_id": paper_id,
        "status": "flagged" if flagged else "ok",
        "html_score": html_score,
        "latex_score": tex_score,
        "html_tables": h_tcnt,
        "latex_tables": l_tcnt,
        "table_num_overlap": tbl_jaccard,
        "body_num_overlap": body_jaccard,
        "table_html_only": tbl_html_only,
        "table_latex_only": tbl_latex_only,
        "body_html_only": body_html_only[:5],
        "body_latex_only": body_latex_only[:5],
        "html_issues": html_issues,
        "latex_issues": tex_issues,
    }


def _select_arxiv_ids(paper_id: str | None, tag: str | None, limit: int) -> list[str]:
    if paper_id:
        return [paper_id.strip()]
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "select paper_id, tags_json from papers where source_type='arxiv' order by published desc"
        ).fetchall()
    finally:
        conn.close()
    ids = []
    for pid, tj in rows:
        if tag:
            tags = json.loads(tj or "[]")
            if tag not in tags:
                continue
        ids.append(pid)
        if limit > 0 and len(ids) >= limit:
            break
    return ids


def main() -> None:
    ap = argparse.ArgumentParser(description="Cross-check extracted numbers between arXiv HTML and LaTeX tiers.")
    ap.add_argument("--paper-id", default=None, help="Check a single arXiv paper ID")
    ap.add_argument("--tag", default=None, help="Filter arXiv papers by tag (e.g. time-series)")
    ap.add_argument("--limit", type=int, default=10, help="Max papers to check (0 = all)")
    ap.add_argument("--delay", type=float, default=0.5, help="Delay between network fetches in seconds")
    ap.add_argument("--refresh", action="store_true", help="Ignore cached downloads under .cache/cross_check/")
    ap.add_argument("--out", default="", help="Optional path to save JSON report")
    ap.add_argument("--merge", action="store_true", help="Merge into existing --out JSON report by paper_id")
    args = ap.parse_args()

    ids = _select_arxiv_ids(args.paper_id, args.tag, args.limit)
    results: list[dict[str, Any]] = []
    headers = {"User-Agent": HTTP_USER_AGENT}
    with httpx.Client(headers=headers, follow_redirects=True, timeout=45) as client:
        for pid in ids:
            res = compare_paper_tiers(pid, client, refresh=args.refresh, delay=args.delay)
            results.append(res)
            if res["status"] == "skipped":
                print(f"  SKIP  {pid:<14} {res['reason']}")
            else:
                tag_str = "FLAG" if res["status"] == "flagged" else " OK "
                print(
                    f"  {tag_str}  {pid:<14} gate(H={res['html_score']:>3}, L={res['latex_score']:>3}) "
                    f"tables(H={res['html_tables']:>2}, L={res['latex_tables']:>2}) "
                    f"num_overlap(tbl={res['table_num_overlap']:.2f}, body={res['body_num_overlap']:.2f})"
                )

    checked = [r for r in results if r["status"] != "skipped"]
    flagged = [r for r in checked if r["status"] == "flagged"]
    print(f"\nChecked: {len(checked)}/{len(ids)} | OK: {len(checked) - len(flagged)} | Flagged: {len(flagged)}")
    if flagged:
        print("Flagged discrepancies:")
        for r in flagged:
            print(
                f"  - {r['paper_id']}: tbl_overlap={r['table_num_overlap']:.2f} "
                f"html_only={r['table_html_only'][:5]} latex_only={r['table_latex_only'][:5]}"
            )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = results
        if args.merge and out_path.exists():
            try:
                existing = json.loads(out_path.read_text(encoding="utf-8"))
                if isinstance(existing, list):
                    merged = {str(r["paper_id"]): r for r in existing if isinstance(r, dict) and "paper_id" in r}
                    for r in results:
                        merged[str(r["paper_id"])] = r
                    payload = sorted(merged.values(), key=lambda x: str(x["paper_id"]), reverse=True)
            except (json.JSONDecodeError, OSError):
                payload = results
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved report ({len(payload)} total) -> {out_path}")


if __name__ == "__main__":
    main()
