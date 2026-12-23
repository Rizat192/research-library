---
name: research-library
description: Navigate, synthesize, compare, implement from, and enrich papers in the local Research Knowledge Base (research-kb MCP + paper-analyst subagent) at scale without context bloat.
---

# Research Library Workflow

Use this skill when working with the local `research-kb` MCP server.

## Default Rule: Use `paper-analyst` as Your Context Firewall
- For quick single-paper card lookups, call `search_papers` / `get_paper_card` directly.
- For **reading multiple sections, extracting equations/hyperparameters across papers, comparing 3+ methods, enriching cards, or scanning a topic/library**, delegate to the **`paper-analyst`** subagent (`.claude/agents/paper-analyst.md`). It reads the heavy sections in an isolated context window and returns a crisp 400–800 token brief.

## 1. Implement a Technique or Solve a Project Problem
1. Delegate to `paper-analyst` with your exact project requirement / codebase constraint.
2. Have `paper-analyst` run `search_papers`, triage via `compare_papers`, and pull exact Method + Appendix Hyperparameters via `get_paper_outline` → `get_paper_section`.
3. Apply the verified equations, hyperparameters, and limitations directly in code—never guess numbers from memory.

## 2. Compare Methods & Generate Research Ideas
1. Delegate to `paper-analyst` (Mode B) with a topic tag or seed paper ID.
2. Receive a verified trade-off matrix (Core Mechanism, Assumptions, Cost, Empirical Gains, Failure Modes) plus concrete hybrid ideas.

## 3. Enrich New Paper Cards (`card_quality: enriched`)
1. Delegate each new paper (or batch of 3–5) to `paper-analyst` (Mode C).
2. `paper-analyst` writes a strictly compact (~550–800 token) card (no `authors:`, no verbatim abstract copy, auto-synced compact Section Map) via `update_paper_card`.

## 4. Whole-Library Audit (Parallel Map-Reduce)
1. Call `library_overview()` to get paper counts and tags.
2. Partition into slices of 10–15 papers (using `list_papers(..., limit=15, offset=...)`) and launch parallel `paper-analyst` subagents (Mode D).
3. Synthesize only the returned shortlist in the main session.
