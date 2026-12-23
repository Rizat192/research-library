"""Compare Gemini variants (model, thinking level, page resolution) on one PDF.

Each variant's Markdown goes to logs/gemini/bench/<pdf>/, its call to logs/gemini_calls.jsonl, and the table to stdout.
With --gold <paper_id> (a hand-checked paper in the library) formulas are scored against it; without it, against the
formulas most variants agree on. Variants are run in order; a failed one (quota, unknown model) is reported and skipped.

  python evals/gemini_bench.py paper.pdf --gold doi-10.37943-23kfou5095 --key-env GEMINI_API_KEY \\
      --variants gemini-helium:medium gemini-helium:medium:low gemini-3.8-flash:medium
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from research_kb.gemini_pdf import PRICES, check_against_pdf, gemini_markdown, pdf_text, split_markdown  # noqa: E402


def formulas(md: str) -> list[str]:
    """Display formulas without spacing and bracket-sizing commands, which do not change the formula."""
    return [re.sub(r"\\[,;!]|\\left|\\right|\s+", "", f) for f in re.findall(r"\$\$(.*?)\$\$", md, re.S)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("--variants", nargs="+", required=True, help="model:thinking[:resolution]")
    ap.add_argument("--gold", help="paper_id of a hand-checked library paper with the same formulas")
    ap.add_argument("--key-env", default="GEMINI_API_KEY")
    args = ap.parse_args()
    pdf = Path(args.pdf)
    out = ROOT / "logs" / "gemini" / "bench" / re.sub(r"[^a-z0-9]+", "-", pdf.stem.lower())[:60]
    out.mkdir(parents=True, exist_ok=True)
    text = pdf_text(pdf)
    rows, results = [], {}
    for v in args.variants:
        model, thinking, *res = v.split(":")
        resolution = res[0] if res else None
        start = time.time()
        try:
            md, usage = gemini_markdown(pdf, model=model, thinking=thinking, resolution=resolution, key_env=args.key_env)
        except Exception as exc:  # quota or unknown model: report and go on
            rows.append(f"| {v} | error: {str(exc)[:80]} |")
            continue
        (out / f"{v.replace(':', '_')}.md").write_text(md, encoding="utf-8")
        results[v] = (md, usage, round(time.time() - start))
    if args.gold:
        ref = formulas((ROOT / "papers" / f"{args.gold}.md").read_text(encoding="utf-8"))
    else:  # majority vote per formula position
        cols = [formulas(md) for md, _, _ in results.values()]
        ref = [Counter(c[i] for c in cols if len(c) > i).most_common(1)[0][0] for i in range(max(map(len, cols), default=0))]
    header = "| variant | check | coverage | formulas exact | tables | figures | refs | in / out / think tokens | sec | USD paid |\n|---|---|---|---|---|---|---|---|---|---|"
    for v, (md, usage, sec) in results.items():
        c = check_against_pdf(md, text)
        _, _, _, refs = split_markdown(md)
        f = formulas(md)
        exact = sum(a == b for a, b in zip(f, ref))
        p_in, p_out = PRICES.get(v.split(":")[0], (0, 0))
        usd = (usage["input"] * p_in + (usage["output"] + usage["thinking"]) * p_out) / 1e6
        flags = "ok" if c.ok else "FAIL " + ",".join(x for x, bad in [("numbers", c.invented_numbers), ("words", len(c.invented_words) > 3), ("math", c.math_errors), ("coverage", c.coverage < 0.97)] if bad)
        rows.append(
            f"| {v} | {flags} | {c.coverage:.3f} | {exact}/{len(ref)} | {md.count('> **Table')} | {md.count('> **Figure')} | {len(refs)} | "
            f"{usage['input']} / {usage['output']} / {usage['thinking']} | {sec} | {usd:.3f} |"
        )
    print(header + "\n" + "\n".join(rows))


if __name__ == "__main__":
    main()
