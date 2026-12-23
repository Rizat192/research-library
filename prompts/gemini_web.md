Convert this scientific paper PDF into clean Markdown for a research library. Copy wording, numbers and references exactly as printed.

1. Start with a YAML block between --- lines holding: title, authors (list of full names), published (YYYY-MM-DD, the publication date), venue (journal or conference, volume, pages), doi (bare, or empty).
2. Then "## Abstract" with the abstract (keywords line included, if any).
3. Sections as "## Heading", subsections as "### Heading", sub-subsections as "#### Heading", with the paper's own numbering and wording. Drop the title, author block, running headers and footers, page numbers, license and received/accepted lines.
4. Paragraphs exactly as printed, joined across line and page breaks, with line-break hyphens removed. Keep the authors' text as is, typos and errors included: do not correct, summarize, reorder or add anything.
5. Display formulas as LaTeX on their own lines: "$$", the formula with "\\tag{N}" for its printed number, "$$". Inline symbols with sub- or superscripts as $...$ LaTeX (p\_m becomes $p\_m$, m3/s becomes m³/s). Transcribe each formula exactly as printed, even where it looks wrong.
6. Tables as Markdown pipe tables, one table even when split across pages, preceded by a line "> **Table N.** caption".
7. Each figure as a single line "> **Figure N.** caption" where it appears. Nothing else for figures.
8. Lists as Markdown lists.
9. End with "## References": one reference per line, "\[N] text", URLs and DOIs unbroken.

Write captions exactly in these forms, bold markers included: "> **Figure 1.** caption", "> **Table 1.** caption". Output the the Markdown. Return it as one .md file to download. separately from markdown write most relevant tags in the following format: --tag something-cool --tag thing --tag something. no more than 4 tags. dont make download link. just paste markdown file as a code-block in the chat

