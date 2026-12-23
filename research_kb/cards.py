"""Strict, compact (~600-800 token) uniform Paper Card generator, parser, and enriched-card slimmer.

Key v2 design guarantees:
- ZERO `authors:` lists or email/affiliation noise in cards (authors stay indexed in SQLite only).
- Compact top-level Section Map (~6-10 rows: main `##` sections + 1 summary row for Appendices).
  Full subsection outlines live in MCP `get_paper_outline(paper_id)`.
- Enriched cards (`card_quality: enriched`) are NEVER overwritten on rebuild; `sync_enriched_card`
  refreshes frontmatter + Section Map while preserving 100% of Claude's distilled prose.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import yaml

from research_kb.models import CleanedPaper, PaperSection, estimate_tokens

SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\(])")
METRIC_RE = re.compile(
    r"(?:\b\d+(?:\.\d+)?\s*(?:%|x|×|ms|fps|tflop|gb|mb|k|m|b)\b|\b(?:outperform|surpass|improv|reduc|achiev|state-of-the-art|sota|miou|giou|f1|accuracy|recall|throughput|latency|speedup)\w*\b)",
    re.IGNORECASE,
)
THESIS_CUE_RE = re.compile(
    r"\b(?:we propose|we introduce|we present|we develop|we show|we prove|we establish|in this paper|our method|our framework|this work)\b",
    re.IGNORECASE,
)
LEAD_CLAUSE_RE = re.compile(
    r"^(?:(?:To|Based on|Building on)\b[^,]{0,160},\s*(?=we\b)|(?:However|Therefore|Thus|Hence|To this end),\s*)",
    re.IGNORECASE,
)
NOT_METHOD_RE = re.compile(r"\b(introduction|background|motivation|related work|abstract|experiment\w*|evaluation|results?)\b", re.IGNORECASE)
DISPLAY_MATH_RE =re.compile(r"\$\$\s*\n?(.*?)\n?\s*\$\$", re.DOTALL)


def _split_sentences(text: str) -> list[str]:
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        return []
    return [s.strip() for s in SENTENCE_SPLIT_RE.split(clean) if len(s.strip()) > 20]


def _pick_one_line_thesis(paper: CleanedPaper) -> str:
    if paper.meta.seed_summary:
        return paper.meta.seed_summary.strip()
    sentences = _split_sentences(paper.meta.abstract)
    for s in sentences:
        if THESIS_CUE_RE.search(s):
            # "To address this gap, we introduce X" points at a sentence the card does not show
            s = LEAD_CLAUSE_RE.sub("", s)
            return (s[:1].upper() + s[1:])[:280]
    if sentences:
        return sentences[0][:280]
    return f"Paper on {paper.meta.title}."


def _find_sections_matching(sections: list[PaperSection], pattern: str) -> list[PaperSection]:
    rx = re.compile(pattern, re.IGNORECASE)
    return [s for s in sections if rx.search(s.heading)]


def _extract_section_excerpt(sections: list[PaperSection], max_chars: int = 750) -> str:
    chunks: list[str] = []
    total = 0
    for sec in sections:
        lines = [
            ln.strip()
            for ln in sec.content.split("\n")
            if ln.strip() and not ln.strip().startswith(("#", "|", ">", "```"))
        ]
        para = re.sub(r"\s+", " ", " ".join(lines)).strip()
        if not para:
            continue
        remaining = max_chars - total
        if remaining <= 80:
            break
        if len(para) <= remaining:
            piece = para
        else:
            piece = para[:remaining].rsplit(" ", 1)[0] + "..."
        chunks.append(piece)
        total += len(piece)
    return "\n\n".join(chunks)


def _extract_result_highlights(paper: CleanedPaper, limit: int = 4) -> list[str]:
    candidates: list[str] = []
    candidates.extend(_split_sentences(paper.meta.abstract))
    for sec in _find_sections_matching(paper.sections, r"\b(result|experiment|evaluation|benchmark|conclusion)\b"):
        if not sec.is_appendix:
            candidates.extend(_split_sentences(sec.content)[:12])

    numeric_picked: list[str] = []
    other_picked: list[str] = []
    seen: set[str] = set()
    for sent in candidates:
        if len(sent) > 340 or sent.startswith(("#", ">", "|")):
            continue
        if METRIC_RE.search(sent):
            key = sent[:60].lower()
            if key not in seen:
                seen.add(key)
                if re.search(r"\d", sent):
                    numeric_picked.append(sent)
                else:
                    other_picked.append(sent)
    return (numeric_picked + other_picked)[:limit]


def _extract_key_equations(paper: CleanedPaper, limit: int = 3) -> list[str]:
    eqs: list[str] = []
    for sec in paper.sections:
        if sec.is_appendix:
            continue
        for m in DISPLAY_MATH_RE.findall(sec.content):
            eq = re.sub(r"\s+", " ", m).strip()
            if 12 <= len(eq) <= 240 and eq not in eqs:
                eqs.append(eq)
                if len(eqs) >= limit:
                    return eqs
    return eqs


def build_compact_section_map(sections: list[PaperSection]) -> str:
    """Build an ultra-compact Section Map (main `##` sections + 1 rolled-up Appendices row).

    Keeps every Paper Card lean (~120 tokens for the map instead of 3,000+ tokens).
    Agents wanting subsection detail call MCP `get_paper_outline(paper_id)`.
    """
    if not sections:
        return "_No parsed sections available._"

    # Compute rolled-up token totals for each top-level `##` main section (including its `###` children)
    main_top: list[dict[str, Any]] = []
    appendix_secs: list[PaperSection] = []

    for sec in sections:
        if sec.is_appendix:
            appendix_secs.append(sec)
            continue
        if sec.level == 2 or not main_top:
            main_top.append(
                {
                    "order": sec.order,
                    "heading": sec.heading,
                    "line_start": sec.line_start,
                    "line_end": sec.line_end,
                    "tokens": sec.est_tokens,
                    "sub_count": 0,
                }
            )
        else:
            main_top[-1]["line_end"] = sec.line_end
            main_top[-1]["tokens"] += sec.est_tokens
            main_top[-1]["sub_count"] += 1

    lines = [
        "| # | Section | ~Tokens | Subsections |",
        "| --- | --- | --- | --- |",
    ]
    for item in main_top[:14]:
        heading = item["heading"].replace("|", "\\|")
        sub = f"{item['sub_count']} sub" if item["sub_count"] else "—"
        lines.append(f"| {item['order']} | {heading} | {item['tokens']:,} | {sub} |")

    if len(main_top) > 14:
        rem = main_top[14:]
        lines.append(
            f"| {rem[0]['order']}.. | _+{len(rem)} more main sections (call `get_paper_outline`)_ | "
            f"{sum(x['tokens'] for x in rem):,} | — |"
        )

    if appendix_secs:
        app_top = [s for s in appendix_secs if s.level == 2]
        app_tokens = sum(s.est_tokens for s in appendix_secs)
        first_ord = appendix_secs[0].order
        last_ord = appendix_secs[-1].order
        n_top = len(app_top) or len(appendix_secs)
        lines.append(
            f"| {first_ord}–{last_ord} | **Appendices** ({n_top} sections — call `get_paper_outline`) | {app_tokens:,} | {len(appendix_secs)} total |"
        )

    return "\n".join(lines)


def _card_frontmatter(paper: CleanedPaper, card_quality: str | None = None) -> dict[str, Any]:
    meta = paper.meta
    fm_data: dict[str, Any] = {
        "id": meta.paper_id,
        "title": meta.title,
        "published": meta.published,
        "venue": meta.venue,
        "tags": sorted(set(meta.tags)),
        "code_urls": meta.code_urls,
        "url": meta.url,
        "est_paper_tokens": meta.est_tokens,
        "extraction_method": meta.extraction_method,
        "card_quality": card_quality or meta.card_quality,
    }
    return {k: v for k, v in fm_data.items() if v not in ("", [], None)}


def generate_paper_card(paper: CleanedPaper, existing_notes: str = "") -> str:
    """Generate a strict, compact (~600-850 token) uniform Paper Card Markdown document."""
    meta = paper.meta
    thesis = _pick_one_line_thesis(paper)
    results = _extract_result_highlights(paper)
    equations = _extract_key_equations(paper)

    method_secs = _find_sections_matching(
        paper.sections, r"\b(method\w*|approach|framework|architecture|model|algorithm|formulation|design|overview)\b"
    )
    method_secs = [s for s in method_secs if not s.is_appendix and not NOT_METHOD_RE.search(s.heading)]
    method_excerpt = _extract_section_excerpt(method_secs[:2], max_chars=650)

    lim_secs = _find_sections_matching(paper.sections, r"\b(limitation|caveat|discussion|future work)\b")
    lim_excerpt = _extract_section_excerpt([s for s in lim_secs if not s.is_appendix][:1], max_chars=420)

    fm_yaml = yaml.safe_dump(_card_frontmatter(paper), sort_keys=False, allow_unicode=True).strip()

    # Keep Problem concise (first 2-3 sentences of abstract, max ~550 chars) instead of dumping whole raw abstract
    abs_sents = _split_sentences(meta.abstract)
    problem_summary = " ".join(abs_sents[:3])[:550]
    if len(" ".join(abs_sents[:3])) > 550:
        problem_summary = problem_summary.rsplit(" ", 1)[0] + "..."

    sections_md: list[str] = [
        f"---\n{fm_yaml}\n---",
        f"# {meta.title}",
        f"## One-Line Thesis\n\n{thesis}",
    ]

    if problem_summary:
        sections_md.append(f"## Problem\n\n{problem_summary}")

    method_parts: list[str] = []
    if method_excerpt:
        method_parts.append(method_excerpt)
    elif paper.sections:
        # The section after the introduction usually names the system ("2 Search-Engine Bench")
        non_abs = [s for s in paper.sections if not NOT_METHOD_RE.search(s.heading) and not s.is_appendix][:2]
        fallback = _extract_section_excerpt(non_abs, max_chars=550)
        if fallback:
            method_parts.append(fallback)
    if equations:
        eq_block = "\n\n".join(f"$$\n{eq}\n$$" for eq in equations)
        method_parts.append(f"**Key Equations:**\n\n{eq_block}")
    if method_parts:
        sections_md.append("## Method & Core Mechanics\n\n" + "\n\n".join(method_parts))

    if results:
        sections_md.append("## Key Results & Benchmarks\n\n" + "\n".join(f"- {r}" for r in results))

    if lim_excerpt:
        sections_md.append(f"## Limitations\n\n{lim_excerpt}")

    impl_lines: list[str] = []
    for cu in meta.code_urls[:4]:
        impl_lines.append(f"- Code: {cu}")
    impl_lines.append(
        f"- Source: `papers/{meta.paper_id}.md` (~{meta.est_tokens:,} tok, `{meta.extraction_method}`, {len(paper.references)} refs in `refs/{meta.paper_id}.json`)"
    )
    sections_md.append("## Implementation & Resources\n\n" + "\n".join(impl_lines))

    sections_md.append("## Section Map\n\n" + build_compact_section_map(paper.sections))

    if existing_notes.strip():
        sections_md.append(f"## Personal Notes\n\n{existing_notes.strip()}")

    return "\n\n".join(sections_md).strip() + "\n"


def sync_enriched_card(existing_card_text: str, paper: CleanedPaper) -> str:
    """Slim and sync an existing `card_quality: enriched` card without losing ANY distilled synthesis.

    - Strips `authors:` from frontmatter and syncs `est_paper_tokens` / `extraction_method` / `tags`.
    - Replaces bloated 100-row Section Maps with the new compact top-level Section Map.
    - Drops a redundant verbatim raw Abstract copy if the card already has One-Line Thesis + Method + Results.
    - Preserves 100% of Claude's enriched Thesis, Method, Results, Limitations, Implementation, and Personal Notes.
    """
    existing_fm, body = _split_frontmatter(existing_card_text)

    # Merge tags cleanly
    merged_tags = sorted(set(paper.meta.tags) | {str(t) for t in (existing_fm.get("tags") or [])})
    paper.meta.tags = merged_tags
    fm = _card_frontmatter(paper, card_quality="enriched")
    fm_yaml = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()

    # Replace `## Section Map` block with fresh compact Section Map
    compact_map = "## Section Map\n\n" + build_compact_section_map(paper.sections)
    if re.search(r"(?:^|\n)## Section Map\b", body):
        body = re.sub(
            r"(?:^|\n)## Section Map\n+.*?(?=\n## |\Z)",
            "\n\n" + compact_map,
            body,
            count=1,
            flags=re.DOTALL,
        )
    else:
        body = body.rstrip() + "\n\n" + compact_map

    # If `## Abstract & Problem` is just a verbatim copy of raw arXiv abstract AND card has Method + Results, slim it!
    abs_m = re.search(r"(?:^|\n)## Abstract & Problem\n+(.*?)(?=\n## |\Z)", body, flags=re.DOTALL)
    if abs_m and "## Method" in body and "## Key Results" in body:
        card_abs = re.sub(r"\s+", " ", abs_m.group(1)).strip()
        raw_abs = re.sub(r"\s+", " ", paper.meta.abstract).strip()
        if len(card_abs) > 550 and raw_abs:
            sim = SequenceMatcher(None, card_abs[:400].lower(), raw_abs[:400].lower()).ratio()
            if sim > 0.78:
                # Replace verbose verbatim abstract with concise first 2 problem sentences
                sents = _split_sentences(card_abs)
                concise = " ".join(sents[:2])[:420]
                if len(" ".join(sents[:2])) > 420:
                    concise = concise.rsplit(" ", 1)[0] + "..."
                body = body[: abs_m.start()] + f"\n\n## Problem\n\n{concise}" + body[abs_m.end() :]

    # Update stale token/source line in Implementation & Resources if present
    body = re.sub(
        r"- Full cleaned paper: `papers/[^`]+` \([^\n]+\)",
        f"- Source: `papers/{paper.meta.paper_id}.md` (~{paper.meta.est_tokens:,} tok, `{paper.meta.extraction_method}`)",
        body,
    )
    body = re.sub(
        r"- Extracted references: `refs/[^`]+` \([^\n]+\)",
        f"- References: `refs/{paper.meta.paper_id}.json` ({len(paper.references)} entries)",
        body,
    )

    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return f"---\n{fm_yaml}\n---\n\n{body}\n"


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            fm = yaml.safe_load(text[4:end]) or {}
            return fm, text[end + 5 :].strip()
    return {}, text.strip()


def read_card_metadata(card_path: Path) -> tuple[dict[str, Any], str]:
    if not card_path.exists():
        return {}, ""
    return _split_frontmatter(card_path.read_text(encoding="utf-8"))


def extract_personal_notes(card_text: str) -> str:
    m = re.search(r"(?:^|\n)## Personal Notes\n+(.*?)(?=\n## |\Z)", card_text, flags=re.DOTALL)
    return m.group(1).strip() if m else ""


def extract_one_line_thesis_from_card(card_text: str) -> str:
    m = re.search(r"(?:^|\n)## One-Line Thesis\n+(.*?)(?=\n## |\Z)", card_text, flags=re.DOTALL)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip()
    return ""


def card_token_count(card_text: str) -> int:
    return estimate_tokens(card_text)
