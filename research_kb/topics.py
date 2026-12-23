"""Flexible multi-label auto-tagger + O(1)-scalable INDEX.md dashboard & curated Topic Hubs.

Scalability guarantees (50 -> 10,000+ papers):
- INDEX.md is a FIXED-SIZE dashboard (~1.5-2 KB), NEVER an O(N) table of all papers.
- topics/<slug>.md is generated ONLY for curated primary hubs in config/topics.yaml,
  capped at the 25 most recent papers per hub (preventing hundreds of giant auto-files).
- Every free-form tag remains 100% indexed and browsable via SQLite + MCP `list_papers(tag=...)`.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from research_kb.cards import extract_one_line_thesis_from_card
from research_kb.config import (
    INDEX_MD_PATH,
    TOPICS_DIR,
    TopicDefinition,
    load_topic_definitions,
)
from research_kb.models import PaperMeta

MAX_RECENT_IN_INDEX = 12
MAX_ROWS_PER_TOPIC_HUB = 25


def normalize_tag(tag: str) -> str:
    s = re.sub(r"[^a-z0-9\-]+", "-", tag.strip().lower()).strip("-")
    return re.sub(r"-{2,}", "-", s)


def auto_tag_paper(
    meta: PaperMeta,
    seed_tags: list[str] | None = None,
    topic_defs: dict[str, TopicDefinition] | None = None,
) -> list[str]:
    """Assign flexible multi-label tags using seed tags + arXiv categories + keyword scoring."""
    defs = topic_defs if topic_defs is not None else load_topic_definitions()
    tags: set[str] = set()

    for t in meta.tags:
        nt = normalize_tag(t)
        if nt:
            tags.add(nt)
    for t in (seed_tags or []):
        nt = normalize_tag(t)
        if nt:
            tags.add(nt)

    haystack = f"{meta.title}\n{meta.abstract}\n{meta.venue}".lower()
    cats = set(meta.arxiv_categories)

    scored: list[tuple[int, str]] = []
    for slug, tdef in defs.items():
        score = 0
        for cat in tdef.arxiv_categories:
            if cat in cats:
                score += 2
        for kw in tdef.keywords:
            if kw in haystack:
                score += 3 if " " in kw else 2
        if score >= 3:
            scored.append((score, slug))

    scored.sort(reverse=True)
    existing_hubs = tags & set(defs.keys())
    if not existing_hubs:
        for _score, slug in scored[:2]:
            tags.add(slug)
    else:
        for score, slug in scored[:1]:
            if score >= 6:
                tags.add(slug)

    return sorted(tags)


def rebuild_index_and_topics(
    papers_records: list[dict[str, Any]],
    index_path: Path = INDEX_MD_PATH,
    topics_dir: Path = TOPICS_DIR,
    topic_defs: dict[str, TopicDefinition] | None = None,
) -> dict[str, Any]:
    """Regenerate fixed-size dashboard INDEX.md and capped curated topics/<slug>.md hubs."""
    defs = topic_defs if topic_defs is not None else load_topic_definitions()
    if defs:
        topics_dir.mkdir(parents=True, exist_ok=True)

    by_tag: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in papers_records:
        for t in rec.get("tags") or ["uncategorized"]:
            by_tag[t].append(rec)

    for tag_list in by_tag.values():
        tag_list.sort(key=lambda r: (r.get("published") or "", r.get("paper_id") or ""), reverse=True)

    # Generate static topic hubs ONLY for curated primary hubs in config/topics.yaml
    # (Prevents file explosion at 1,000+ papers; all other tags live dynamically in SQLite/MCP!)
    hub_slugs = [slug for slug in defs if by_tag.get(slug)]
    active_files = {f"{s}.md" for s in hub_slugs}
    for old_file in topics_dir.glob("*.md"):
        if old_file.name not in active_files:
            old_file.unlink()

    for slug in hub_slugs:
        tdef = defs[slug]
        items = by_tag[slug]
        shown = items[:MAX_ROWS_PER_TOPIC_HUB]

        lines = [
            f"# {tdef.name}",
            "",
            tdef.description,
            "",
            f"**Total Papers:** {len(items)} (showing latest {len(shown)}) | **Tag:** `{slug}`",
            "",
            "| ID | Date | Title | ~Tok | Code | One-Line Thesis |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for r in shown:
            pid = r["paper_id"]
            date = r.get("published") or "—"
            ptitle = r["title"].replace("|", "\\|")
            toks = f"{int(r.get('est_tokens') or 0) // 1000}k" if int(r.get("est_tokens") or 0) >= 1000 else str(r.get("est_tokens") or 0)
            code_urls = r.get("code_urls") or []
            code_str = f"[code]({code_urls[0]})" if code_urls else "—"
            thesis = (r.get("thesis") or extract_one_line_thesis_from_card(r.get("card_text") or "") or "").replace("|", "\\|")
            if len(thesis) > 125:
                thesis = thesis[:122].rsplit(" ", 1)[0] + "..."
            lines.append(f"| [`{pid}`](../cards/{pid}.md) | {date} | {ptitle} | {toks} | {code_str} | {thesis} |")

        if len(items) > len(shown):
            lines.append("")
            lines.append(
                f"> *Showing latest {len(shown)} of {len(items)} papers. Call MCP `list_papers(tag=\"{slug}\", limit=50, offset={len(shown)})` or `search_papers(query, tag=\"{slug}\")` to browse the rest.*"
            )
        lines.append("")
        (topics_dir / f"{slug}.md").write_text("\n".join(lines), encoding="utf-8")

    # Build fixed-size O(1) Dashboard INDEX.md (~1.5-2 KB even at 10,000 papers!)
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    total_tokens = sum(int(r.get("est_tokens") or 0) for r in papers_records)
    enriched_count = sum(1 for r in papers_records if r.get("card_quality") == "enriched")

    idx_lines = [
        "# Research Knowledge Base — Dashboard",
        "",
        f"> **Papers:** {len(papers_records)} | **Enriched Cards:** {enriched_count}/{len(papers_records)} | **Indexed Text:** ~{total_tokens:,} tok | **Updated:** {now_str}",
        ">",
        "> **For Claude Code:** Never read `papers/*.md` directly. Use `paper-analyst` subagent or MCP `search_papers` → `get_paper_card` → `get_paper_outline` → `get_paper_section`.",
    ]
    if hub_slugs:
        idx_lines += ["", "## Primary Topic Hubs", "", "| Hub | Tag | Papers | Scope |", "| --- | --- | --- | --- |"]
    for slug in hub_slugs:
        tdef = defs[slug]
        idx_lines.append(f"| [{tdef.name}](topics/{slug}.md) | `{slug}` | {len(by_tag[slug])} | {tdef.description} |")

    # Top emergent tags (all searchable via MCP list_papers(tag=...))
    other_tags = sorted(
        ((t, len(v)) for t, v in by_tag.items() if t not in defs and t != "uncategorized"),
        key=lambda kv: (-kv[1], kv[0]),
    )[:20]
    if other_tags:
        idx_lines.append("")
        idx_lines.append("## Active Sub-Tags (Query via MCP `list_papers(tag=...)`)")
        idx_lines.append("")
        idx_lines.append(", ".join(f"`{t}` ({c})" for t, c in other_tags))

    # Latest N papers only (bounded O(1) size!)
    newest = sorted(papers_records, key=lambda r: (r.get("published") or "", r.get("paper_id") or ""), reverse=True)[
        :MAX_RECENT_IN_INDEX
    ]
    idx_lines.append("")
    idx_lines.append(f"## Latest {len(newest)} Papers")
    idx_lines.append("")
    idx_lines.append("| ID | Date | Title | Tags |")
    idx_lines.append("| --- | --- | --- | --- |")
    for r in newest:
        pid = r["paper_id"]
        date = r.get("published") or "—"
        title = r["title"].replace("|", "\\|")
        tags_str = ", ".join(f"`{t}`" for t in (r.get("tags") or [])[:3])
        idx_lines.append(f"| [`{pid}`](cards/{pid}.md) | {date} | {title} | {tags_str} |")
    idx_lines.append("")

    index_path.write_text("\n".join(idx_lines), encoding="utf-8")

    return {
        "total_papers": len(papers_records),
        "primary_hubs": hub_slugs,
        "all_tags": {k: len(v) for k, v in sorted(by_tag.items())},
    }
