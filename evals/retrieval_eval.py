"""Retrieval eval: Recall@1/@5, MRR@10, and latency of search_papers (local, no LLM).

Usage:
    python evals/retrieval_eval.py [queries.yaml] [--misses] [--rerank] [--rerank-model MODEL]
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research_kb.config import DEFAULT_RERANKER_MODEL  # noqa: E402
from research_kb.embeddings import LocalReranker  # noqa: E402
from research_kb.store import ResearchStore  # noqa: E402

TOP_K = 10


def main() -> None:
    args = sys.argv[1:]
    show_misses = "--misses" in args
    with_rerank = "--rerank" in args
    rerank_model = DEFAULT_RERANKER_MODEL
    if "--rerank-model" in args:
        idx = args.index("--rerank-model")
        if idx + 1 < len(args):
            rerank_model = args[idx + 1]

    skip_vals = {rerank_model} if "--rerank-model" in args else set()
    paths = [a for a in args if not a.startswith("--") and a not in skip_vals] or [str(ROOT / "evals" / "retrieval_queries.yaml")]
    queries = yaml.load(Path(paths[0]).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    store = ResearchStore(reranker=LocalReranker(model_name=rerank_model))

    # Warm up embedder (and reranker if enabled) so latency measures per-query runtime, not first-load model init
    _ = store.search(queries[0]["q"], mode="hybrid", top_k=TOP_K, rerank=with_rerank)

    runs: list[tuple[str, str, bool]] = [
        ("hybrid", "hybrid", False),
        ("bm25", "bm25", False),
        ("semantic", "semantic", False),
    ]
    if with_rerank:
        runs.append(("hybrid+ce", "hybrid", True))

    for label, mode, use_rerank in runs:
        r1 = r5 = mrr = 0.0
        misses = []
        t0 = time.perf_counter()
        for item in queries:
            relevant = set(item["relevant"])
            ranked = [h.paper_id for h in store.search(item["q"], mode=mode, top_k=TOP_K, rerank=use_rerank)]
            hits_at = [i for i, pid in enumerate(ranked) if pid in relevant]
            r1 += len(relevant & set(ranked[:1])) / min(len(relevant), 1)
            r5 += len(relevant & set(ranked[:5])) / len(relevant)
            mrr += 1.0 / (hits_at[0] + 1) if hits_at else 0.0
            if not relevant <= set(ranked[:5]):
                misses.append((item["q"], sorted(relevant), ranked[:3]))
        avg_ms = (time.perf_counter() - t0) * 1000.0 / max(len(queries), 1)
        n = len(queries)
        print(f"{label:10s} n={n}  Recall@1={r1 / n:.2f}  Recall@5={r5 / n:.2f}  MRR@10={mrr / n:.2f}  avg={avg_ms:.0f}ms")
        if show_misses and label in ("hybrid", "hybrid+ce"):
            for q, rel, got in misses:
                print(f"   MISS [{label}] {q[:65]!r} want={rel} got={got}")


if __name__ == "__main__":
    main()
