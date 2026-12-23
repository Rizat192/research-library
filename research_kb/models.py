"""Core data models for papers, sections, cards, and search hits."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


def estimate_tokens(text: str) -> int:
    """Fast, accurate token count heuristic (~3.8 chars/token for technical prose + math)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 3.8))


@dataclass
class PaperSection:
    heading: str
    level: int
    order: int
    content: str
    line_start: int = 0
    line_end: int = 0
    is_appendix: bool = False

    @property
    def est_tokens(self) -> int:
        return estimate_tokens(self.content)

    @property
    def slug(self) -> str:
        import re

        s = re.sub(r"[^a-z0-9]+", "-", self.heading.lower()).strip("-")
        return s or f"section-{self.order}"


@dataclass
class PaperMeta:
    paper_id: str
    title: str
    authors: list[str] = field(default_factory=list)  # Stored in SQLite for search; omitted from Markdown frontmatter
    published: str = ""
    updated: str = ""
    venue: str = ""
    abstract: str = ""
    url: str = ""
    pdf_url: str = ""
    source_type: str = "arxiv"  # arxiv | openreview | huggingface | local_pdf
    extraction_method: str = ""  # arxiv_html | arxiv_latex | pdf | metadata_only
    arxiv_categories: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    code_urls: list[str] = field(default_factory=list)
    seed_summary: str = ""
    card_quality: str = "auto"  # auto | enriched
    est_tokens: int = 0
    word_count: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_frontmatter(self) -> dict[str, Any]:
        """Minimal, token-efficient frontmatter for papers/<id>.md (no author/email bloat)."""
        data: dict[str, Any] = {
            "id": self.paper_id,
            "title": self.title,
            "published": self.published,
            "venue": self.venue,
            "tags": sorted(set(self.tags)),
            "code_urls": self.code_urls,
            "url": self.url,
            "extraction_method": self.extraction_method,
            "card_quality": self.card_quality,
            "est_tokens": self.est_tokens,
        }
        return {k: v for k, v in data.items() if v not in ("", [], None)}


@dataclass
class CleanedPaper:
    meta: PaperMeta
    body_markdown: str
    sections: list[PaperSection] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    full_markdown: str = ""


@dataclass
class SearchHit:
    paper_id: str
    title: str
    score: float
    match_type: str  # hybrid | bm25 | semantic
    section_heading: str
    snippet: str
    tags: list[str] = field(default_factory=list)
    published: str = ""
    venue: str = ""
    est_tokens: int = 0
