# Research Knowledge Base — Agent Protocol

This workspace is a 100% local, scalable Research Knowledge Base wired to Claude Code via the `research-kb` MCP server and the `paper-analyst` subagent.

If `mac/` was used to install this copy (there is a `.uv/` folder), the person is not technical: read `FOR_CLAUDE.md` before answering.

## Core Rule: Progressive Disclosure + Context Firewall

**Never** read raw files in `papers/*.md` directly, and never load dozens of full sections into the main session.

1. **Quick lookups (1–2 papers) via MCP:**
   - `library_overview()` or `list_papers(tag=..., limit=25, offset=0)` or `search_papers(query, mode="hybrid")`
   - `get_paper_card(paper_id)` (~1000 tokens, no author bloat, compact top-level Section Map)
   - `get_paper_outline(paper_id)` → `get_paper_section(paper_id, section_query)` for exact equations/tables/hyperparameters.
2. **Deep reads, multi-paper comparison, card enrichment, or whole-library sweeps → Delegate to `paper-analyst` subagent:**
   - `.claude/agents/paper-analyst.md` runs in an isolated context window using only `research-kb` MCP tools and returns a tight 400–800 token verified technical brief.
   - For scanning 50+ papers against a codebase/idea, spawn parallel `paper-analyst` subagents over topic/ID slices (Map-Reduce).

## Scaling Rules (50 → 10,000+ Papers)

- `INDEX.md` is a fixed-size dashboard (~1.5 KB), never a full dump of all papers.
- No topic hubs: tags are only what you pass explicitly (`ingest_paper(..., tags=[...])`, `save_paper_note`); filter with `list_papers(tag=...)`. Find papers with `search_papers`.
- `refs/<id>.json` holds extracted bibliographies cleanly out of context.
- Add new papers anytime via `ingest_paper(url_or_id, tags=[...])` or `cli.py ingest ...` (quality-gated 3-tier extraction: arXiv HTML → LaTeX → PDF). Local contracts, manuals and scans go the same way (`kind="document"` if guessed wrong); `extraction_method: ocr` means numbers must be checked against the original; `[?]` after a number marks one that two recognisers read differently and no person has checked: say so when you quote it. A person corrects such places on the dashboard page `/documents`; the corrections live in `documents/<id>/review.json` and survive re-ingest.
- Find new papers to add (journals, conferences, arXiv) with `discover_papers(query, since=...)` (OpenAlex: venue, citations, open PDF, already-in-library flag). Optional env `OPENALEX_API_KEY` raises the free daily quota.
- Persist project notes & custom tags via `save_paper_note(paper_id, note="...", add_tags=[...])`.
