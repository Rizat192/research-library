"""Local SQLite FTS5 (BM25) + Cached 2-Stage Dense Vector Hybrid Retrieval Store.

Scalability upgrades (v2):
- In-memory float32 vector cache inside ResearchStore (auto-invalidated on write) so MCP queries
  never re-read blobs from SQLite on every call.
- 2-stage semantic search when N_papers > 100: score all paper-level vectors first (<1 ms at 10k papers),
  then score sections only within top candidate papers (<5 ms total).
- Paginated `list_papers(..., limit=50, offset=0)` for clean browsing at arbitrary scale.
- Authors remain stored & FTS-indexed in SQLite for search, while staying out of Markdown files.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from research_kb.excerpt import excerpt
from research_kb.cards import extract_one_line_thesis_from_card
from research_kb.config import DB_PATH, DEFAULT_EMBEDDING_MODEL, INDEX_DIR
from research_kb.embeddings import LocalEmbedder, LocalReranker, blob_to_vec, cosine_top_k, vec_to_blob
from research_kb.models import CleanedPaper, SearchHit, estimate_tokens

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS papers (
    paper_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    authors_json TEXT NOT NULL DEFAULT '[]',
    published TEXT NOT NULL DEFAULT '',
    venue TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    pdf_url TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'arxiv',
    extraction_method TEXT NOT NULL DEFAULT '',
    card_quality TEXT NOT NULL DEFAULT 'auto',
    tags_json TEXT NOT NULL DEFAULT '[]',
    arxiv_categories_json TEXT NOT NULL DEFAULT '[]',
    code_urls_json TEXT NOT NULL DEFAULT '[]',
    abstract TEXT NOT NULL DEFAULT '',
    thesis TEXT NOT NULL DEFAULT '',
    card_text TEXT NOT NULL DEFAULT '',
    word_count INTEGER NOT NULL DEFAULT 0,
    est_tokens INTEGER NOT NULL DEFAULT 0,
    ref_count INTEGER NOT NULL DEFAULT 0,
    embedding BLOB,
    indexed_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS sections (
    section_id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id TEXT NOT NULL,
    sec_order INTEGER NOT NULL,
    heading TEXT NOT NULL,
    slug TEXT NOT NULL,
    level INTEGER NOT NULL,
    line_start INTEGER NOT NULL DEFAULT 0,
    line_end INTEGER NOT NULL DEFAULT 0,
    is_appendix INTEGER NOT NULL DEFAULT 0,
    est_tokens INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL,
    embedding BLOB,
    FOREIGN KEY (paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sections_paper ON sections(paper_id, sec_order);

CREATE TABLE IF NOT EXISTS notes (
    note_id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id TEXT NOT NULL,
    note_text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS citations (
    citing_paper_id TEXT NOT NULL,
    cited_paper_id TEXT NOT NULL,
    match_method TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (citing_paper_id, cited_paper_id),
    FOREIGN KEY (citing_paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE,
    FOREIGN KEY (cited_paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_citations_citing ON citations(citing_paper_id);
CREATE INDEX IF NOT EXISTS idx_citations_cited ON citations(cited_paper_id);

CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts USING fts5(
    paper_id UNINDEXED,
    title,
    authors,
    tags,
    venue,
    thesis,
    abstract,
    card_text,
    tokenize='porter unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS sections_fts USING fts5(
    section_id UNINDEXED,
    paper_id UNINDEXED,
    heading,
    content,
    tokenize='porter unicode61'
);
"""


_FTS_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does",
    "for", "from", "how", "in", "into", "is", "it", "its", "not", "of",
    "on", "or", "over", "than", "that", "the", "this", "to", "under",
    "vs", "what", "when", "where", "which", "why", "with",
    "без", "бы", "быть", "в", "во", "где", "для", "до", "если", "же", "за", "и", "из", "или", "их", "к", "как", "какой",
    "когда", "кто", "ли", "мы", "на", "не", "но", "о", "об", "он", "от", "по", "под", "при", "с", "со", "то", "у", "что",
    "это", "және", "мен", "үшін", "бұл", "не", "ма", "ме",
})


def _extract_fts_terms(raw_query: str) -> list[str]:
    tokens = re.findall(r"[^\W_][\w\-]+", _fold(raw_query))
    if not tokens:
        return []
    seen: set[str] = set()
    deduped: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in seen:
            continue
        seen.add(low)
        deduped.append(tok)
    filtered = [t for t in deduped if t.lower() not in _FTS_STOPWORDS]
    chosen = filtered if filtered else deduped
    return [_fts_term(tok) for tok in chosen]


def _fts_term(tok: str) -> str:
    if "-" in tok:
        return f'"{tok}"'
    if len(tok) >= 5 and re.fullmatch(r"[\u0400-\u04ff]+", tok):
        # the index stems English only: Russian and Kazakh words are matched by their beginning
        return tok[: max(4, len(tok) - 2)] + "*"
    return tok


def _sanitize_fts_query(raw_query: str) -> str:
    terms = _extract_fts_terms(raw_query)
    return " OR ".join(terms[:16]) if terms else ""


def _sanitize_fts_and_query(raw_query: str) -> str:
    terms = _extract_fts_terms(raw_query)
    if 1 <= len(terms) <= 8:
        return " AND ".join(terms)
    return ""


def _make_snippet(text: str, query: str, max_chars: int = 320) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    if len(clean) <= max_chars:
        return clean
    terms = [t.lower() for t in re.findall(r"[^\W_]{3,}", query)]
    lower = clean.lower()
    pos = -1
    for t in terms:
        idx = lower.find(t)
        if idx != -1:
            pos = idx
            break
    if pos == -1:
        return clean[:max_chars].rsplit(" ", 1)[0] + "..."
    start = max(0, pos - max_chars // 3)
    end = min(len(clean), start + max_chars)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return f"{prefix}{clean[start:end].strip()}{suffix}"


def _paper_embed_text(title: str, tags: list[str], thesis: str, abstract: str) -> str:
    return f"{title}\nTags: {', '.join(tags)}\n{thesis}\n{abstract[:1500]}"


def _fold(text: str) -> str:
    """The word index holds е for ё: people write both."""
    return text.replace("ё", "е").replace("Ё", "Е")


def _prepare_section_embed_text(title: str, heading: str, content: str) -> str:
    body = re.sub(r"\s+", " ", content).strip()[:1600]
    return f"{title} — {heading}\n{body}"


class ResearchStore:
    """Unified SQLite + FTS5 + Cached 2-Stage Local Vector Store."""

    def __init__(
        self,
        db_path: Path = DB_PATH,
        embedder: LocalEmbedder | None = None,
        reranker: LocalReranker | None = None,
    ) -> None:
        self.db_path = db_path
        INDEX_DIR.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._embedder = embedder
        self._own_embedder = embedder is not None
        self._reranker = reranker
        self._paper_vec_cache: tuple[list[str], np.ndarray] | None = None
        self._section_vec_cache: tuple[list[tuple[str, str, int]], np.ndarray] | None = None
        self._cache_version: int = -1
        self._init_db()

    @property
    def embedder(self) -> LocalEmbedder:
        if self._own_embedder:
            return self._embedder
        name = self.embedding_model
        if self._embedder is None or self._embedder.model_name != name:
            self._embedder = LocalEmbedder(name)
        return self._embedder

    @property
    def embedding_model(self) -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = 'embedding_model'").fetchone()
        return row[0] if row else DEFAULT_EMBEDDING_MODEL

    def switch_embedding_model(self, model_name: str) -> int:
        """Recompute every vector with another model; the change is one transaction, so a failure leaves the old index."""
        embedder = LocalEmbedder(model_name)
        with self._connect() as conn:
            papers = conn.execute("SELECT paper_id, title, tags_json, thesis, abstract FROM papers").fetchall()
            sections = conn.execute(
                "SELECT s.section_id, p.title, s.heading, s.content FROM sections s JOIN papers p USING (paper_id)"
            ).fetchall()
            sections.sort(key=lambda r: min(len(r["content"]), 1600))  # equal lengths in a batch: less padding
            p_vecs = embedder.embed_texts(
                _paper_embed_text(r["title"], json.loads(r["tags_json"]), r["thesis"], r["abstract"]) for r in papers
            )
            s_vecs = embedder.embed_texts(_prepare_section_embed_text(r["title"], r["heading"], r["content"]) for r in sections)
            conn.executemany(
                "UPDATE papers SET embedding = ? WHERE paper_id = ?",
                [(vec_to_blob(v), r["paper_id"]) for v, r in zip(p_vecs, papers)],
            )
            conn.executemany(
                "UPDATE sections SET embedding = ? WHERE section_id = ?",
                [(vec_to_blob(v), r["section_id"]) for v, r in zip(s_vecs, sections)],
            )
            conn.execute("INSERT OR REPLACE INTO settings VALUES ('embedding_model', ?)", (model_name,))
        self._invalidate_vector_cache()
        return len(sections)

    @property
    def reranker(self) -> LocalReranker:
        if self._reranker is None:
            self._reranker = LocalReranker()
        return self._reranker

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def _invalidate_vector_cache(self) -> None:
        self._paper_vec_cache = None
        self._section_vec_cache = None
        self._cache_version = -1

    def _db_data_version(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("PRAGMA data_version").fetchone()
        return int(row[0]) if row else 0

    def _ensure_vector_caches(self, conn: sqlite3.Connection) -> None:
        """Load L2-normalized paper & section embedding matrices once per DB version."""
        ver = self._db_data_version(conn)
        if self._paper_vec_cache is not None and self._cache_version == ver:
            return

        p_rows = conn.execute("SELECT paper_id, embedding FROM papers WHERE embedding IS NOT NULL").fetchall()
        p_ids: list[str] = []
        p_vecs: list[np.ndarray] = []
        for r in p_rows:
            p_ids.append(r["paper_id"])
            p_vecs.append(blob_to_vec(r["embedding"]))
        p_mat = np.vstack(p_vecs) if p_vecs else np.empty((0, 0), dtype=np.float32)
        self._paper_vec_cache = (p_ids, p_mat)

        # Cache full section matrix in memory up to ~25k sections (~38 MB); beyond that, query filtered rows dynamically
        sec_total = conn.execute("SELECT COUNT(*) FROM sections WHERE embedding IS NOT NULL").fetchone()[0]
        if sec_total <= 25000:
            s_rows = conn.execute(
                "SELECT paper_id, heading, section_id, embedding FROM sections WHERE embedding IS NOT NULL"
            ).fetchall()
            s_meta: list[tuple[str, str, int]] = []
            s_vecs: list[np.ndarray] = []
            for sr in s_rows:
                s_meta.append((sr["paper_id"], sr["heading"], int(sr["section_id"])))
                s_vecs.append(blob_to_vec(sr["embedding"]))
            s_mat = np.vstack(s_vecs) if s_vecs else np.empty((0, 0), dtype=np.float32)
            self._section_vec_cache = (s_meta, s_mat)
        else:
            self._section_vec_cache = None

        self._cache_version = ver

    def get_existing_authors(self, paper_id: str) -> list[str]:
        with self._connect() as conn:
            r = conn.execute("SELECT authors_json FROM papers WHERE paper_id = ?", (paper_id,)).fetchone()
            if r and r["authors_json"]:
                return json.loads(r["authors_json"])
        return []

    def delete_paper(self, paper_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM papers_fts WHERE paper_id = ?", (paper_id,))
            conn.execute("DELETE FROM sections_fts WHERE paper_id = ?", (paper_id,))
            conn.execute("DELETE FROM papers WHERE paper_id = ?", (paper_id,))
        self._invalidate_vector_cache()

    def upsert_paper(
        self,
        paper: CleanedPaper,
        card_text: str,
        compute_embeddings: bool = True,
    ) -> None:
        """Insert or update a paper, its sections, FTS rows, and local embeddings."""
        meta = paper.meta
        if not meta.authors:
            meta.authors = self.get_existing_authors(meta.paper_id)

        thesis = extract_one_line_thesis_from_card(card_text) or meta.seed_summary or meta.abstract[:240]
        now_iso = datetime.now(timezone.utc).isoformat()

        paper_emb_blob: bytes | None = None
        section_emb_blobs: list[bytes | None] = [None] * len(paper.sections)

        if compute_embeddings:
            paper_embed_input = _paper_embed_text(meta.title, meta.tags, thesis, meta.abstract)
            sec_inputs = [
                _prepare_section_embed_text(meta.title, sec.heading, sec.content)
                for sec in paper.sections
            ]
            all_vecs = self.embedder.embed_texts([paper_embed_input, *sec_inputs])
            if all_vecs:
                paper_emb_blob = vec_to_blob(all_vecs[0])
                for idx in range(len(paper.sections)):
                    if idx + 1 < len(all_vecs):
                        section_emb_blobs[idx] = vec_to_blob(all_vecs[idx + 1])

        with self._connect() as conn:
            conn.execute("DELETE FROM papers_fts WHERE paper_id = ?", (meta.paper_id,))
            conn.execute("DELETE FROM sections_fts WHERE paper_id = ?", (meta.paper_id,))
            conn.execute("DELETE FROM sections WHERE paper_id = ?", (meta.paper_id,))

            conn.execute(
                """
                INSERT INTO papers (
                    paper_id, title, authors_json, published, venue, url, pdf_url,
                    source_type, extraction_method, card_quality, tags_json,
                    arxiv_categories_json, code_urls_json, abstract, thesis, card_text,
                    word_count, est_tokens, ref_count, embedding, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET
                    title=excluded.title,
                    authors_json=CASE WHEN excluded.authors_json != '[]' THEN excluded.authors_json ELSE papers.authors_json END,
                    published=excluded.published,
                    venue=excluded.venue,
                    url=excluded.url,
                    pdf_url=excluded.pdf_url,
                    source_type=excluded.source_type,
                    extraction_method=excluded.extraction_method,
                    card_quality=excluded.card_quality,
                    tags_json=excluded.tags_json,
                    arxiv_categories_json=excluded.arxiv_categories_json,
                    code_urls_json=excluded.code_urls_json,
                    abstract=excluded.abstract,
                    thesis=excluded.thesis,
                    card_text=excluded.card_text,
                    word_count=excluded.word_count,
                    est_tokens=excluded.est_tokens,
                    ref_count=excluded.ref_count,
                    embedding=COALESCE(excluded.embedding, papers.embedding),
                    indexed_at=excluded.indexed_at
                """,
                (
                    meta.paper_id,
                    meta.title,
                    json.dumps(meta.authors, ensure_ascii=False),
                    meta.published,
                    meta.venue,
                    meta.url,
                    meta.pdf_url,
                    meta.source_type,
                    meta.extraction_method,
                    meta.card_quality,
                    json.dumps(sorted(set(meta.tags)), ensure_ascii=False),
                    json.dumps(meta.arxiv_categories, ensure_ascii=False),
                    json.dumps(meta.code_urls, ensure_ascii=False),
                    meta.abstract,
                    thesis,
                    card_text,
                    meta.word_count,
                    meta.est_tokens,
                    len(paper.references),
                    paper_emb_blob,
                    now_iso,
                ),
            )

            conn.execute(
                """
                INSERT INTO papers_fts (paper_id, title, authors, tags, venue, thesis, abstract, card_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    meta.paper_id,
                    _fold(meta.title),
                    _fold(", ".join(meta.authors)),
                    " ".join(meta.tags),
                    _fold(meta.venue),
                    _fold(thesis),
                    _fold(meta.abstract),
                    _fold(card_text),
                ),
            )

            for idx, sec in enumerate(paper.sections):
                cur = conn.execute(
                    """
                    INSERT INTO sections (
                        paper_id, sec_order, heading, slug, level,
                        line_start, line_end, is_appendix, est_tokens, content, embedding
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        meta.paper_id,
                        sec.order,
                        sec.heading,
                        sec.slug,
                        sec.level,
                        sec.line_start,
                        sec.line_end,
                        1 if sec.is_appendix else 0,
                        sec.est_tokens,
                        sec.content,
                        section_emb_blobs[idx],
                    ),
                )
                sec_id = cur.lastrowid
                conn.execute(
                    "INSERT INTO sections_fts (section_id, paper_id, heading, content) VALUES (?, ?, ?, ?)",
                    (sec_id, meta.paper_id, _fold(sec.heading), _fold(sec.content)),
                )

        self._invalidate_vector_cache()

    def list_papers(
        self,
        tag: str | None = None,
        venue: str | None = None,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Return compact paginated paper metadata records filtered by optional tag, venue, or date."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT paper_id, title, published, venue, url,
                       extraction_method, card_quality, tags_json, code_urls_json,
                       thesis, word_count, est_tokens, ref_count, card_text
                FROM papers
                ORDER BY published DESC, paper_id DESC
                """
            ).fetchall()

        filtered: list[dict[str, Any]] = []
        tag_norm = tag.strip().lower() if tag else None
        venue_norm = venue.strip().lower() if venue else None

        for r in rows:
            tags = json.loads(r["tags_json"] or "[]")
            if tag_norm and tag_norm not in [t.lower() for t in tags]:
                continue
            if venue_norm and venue_norm not in (r["venue"] or "").lower():
                continue
            if since and (r["published"] or "") < since:
                continue
            filtered.append(
                {
                    "paper_id": r["paper_id"],
                    "title": r["title"],
                    "published": r["published"],
                    "venue": r["venue"],
                    "url": r["url"],
                    "extraction_method": r["extraction_method"],
                    "card_quality": r["card_quality"],
                    "tags": tags,
                    "code_urls": json.loads(r["code_urls_json"] or "[]"),
                    "thesis": r["thesis"],
                    "word_count": r["word_count"],
                    "est_tokens": r["est_tokens"],
                    "ref_count": r["ref_count"],
                    "card_text": r["card_text"],
                }
            )
        start = max(0, offset)
        return filtered[start : start + max(1, limit)]

    def get_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n_papers,
                       COALESCE(SUM(est_tokens), 0) AS total_tokens,
                       COALESCE(SUM(word_count), 0) AS total_words,
                       SUM(CASE WHEN embedding IS NOT NULL THEN 1 ELSE 0 END) AS n_embedded,
                       SUM(CASE WHEN card_quality = 'enriched' THEN 1 ELSE 0 END) AS n_enriched
                FROM papers
                """
            ).fetchone()
            sec_count = conn.execute("SELECT COUNT(*) FROM sections").fetchone()[0]
            method_rows = conn.execute(
                "SELECT extraction_method, COUNT(*) AS cnt FROM papers GROUP BY extraction_method"
            ).fetchall()
            tag_rows = conn.execute("SELECT tags_json FROM papers").fetchall()

        tag_counts: dict[str, int] = {}
        for tr in tag_rows:
            for t in json.loads(tr["tags_json"] or "[]"):
                tag_counts[t] = tag_counts.get(t, 0) + 1

        return {
            "papers": int(row["n_papers"]),
            "sections": int(sec_count),
            "total_tokens": int(row["total_tokens"]),
            "total_words": int(row["total_words"]),
            "embedded_papers": int(row["n_embedded"] or 0),
            "enriched_cards": int(row["n_enriched"] or 0),
            "extraction_methods": {r["extraction_method"]: r["cnt"] for r in method_rows},
            "tags": dict(sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        }

    def get_paper_card(self, paper_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            r = conn.execute(
                "SELECT paper_id, title, published, venue, tags_json, card_text, est_tokens, card_quality FROM papers WHERE paper_id = ?",
                (paper_id,),
            ).fetchone()
            if not r:
                return None
            notes = conn.execute(
                "SELECT note_text, created_at FROM notes WHERE paper_id = ? ORDER BY note_id DESC",
                (paper_id,),
            ).fetchall()
        return {
            "paper_id": r["paper_id"],
            "title": r["title"],
            "published": r["published"],
            "venue": r["venue"],
            "tags": json.loads(r["tags_json"] or "[]"),
            "card_text": r["card_text"],
            "est_tokens": r["est_tokens"],
            "card_quality": r["card_quality"],
            "notes": [{"note": n["note_text"], "created_at": n["created_at"]} for n in notes],
        }

    def get_paper_outline(self, paper_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT sec_order, heading, slug, level, line_start, line_end, is_appendix, est_tokens
                FROM sections
                WHERE paper_id = ?
                ORDER BY sec_order ASC
                """,
                (paper_id,),
            ).fetchall()
        return [
            {
                "order": r["sec_order"],
                "heading": r["heading"],
                "slug": r["slug"],
                "level": r["level"],
                "line_start": r["line_start"],
                "line_end": r["line_end"],
                "is_appendix": bool(r["is_appendix"]),
                "est_tokens": r["est_tokens"],
            }
            for r in rows
        ]

    def get_paper_section(
        self,
        paper_id: str,
        section_query: str,
        max_tokens: int = 4500,
        find: str = "",
        offset: int = 0,
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT sec_order, heading, slug, level, line_start, line_end, is_appendix, est_tokens, content
                FROM sections
                WHERE paper_id = ?
                ORDER BY sec_order ASC
                """,
                (paper_id,),
            ).fetchall()

        if not rows:
            return None

        q = section_query.strip()
        q_low = q.lower()
        chosen = None

        if q.isdigit():
            idx = int(q)
            for r in rows:
                if r["sec_order"] == idx:
                    chosen = r
                    break

        if chosen is None:
            for r in rows:
                if r["heading"].lower() == q_low or r["slug"].lower() == q_low:
                    chosen = r
                    break

        if chosen is None:
            q_terms = set(re.findall(r"[^\W_]+", q_low))
            best_score = 0.0
            for r in rows:
                h_low = r["heading"].lower()
                if q_low in h_low:
                    chosen = r
                    break
                h_terms = set(re.findall(r"[^\W_]+", h_low))
                if q_terms and h_terms:
                    overlap = len(q_terms & h_terms) / len(q_terms)
                    if overlap > best_score:
                        best_score = overlap
                        chosen = r
            if best_score < 0.34 and chosen is not None and q_low not in chosen["heading"].lower():
                chosen = None

        if chosen is None:
            return None

        full = chosen["content"]
        content = full[max(offset, 0):]
        truncated = False
        extra: dict[str, Any] = {}
        if find.strip() and estimate_tokens(full) > 1000:
            content, missing = excerpt(full, find, max_tokens)
            truncated = True
            extra["excerpt"] = "Only the passages matching `find`; [...] marks skipped text."
            if missing:
                extra["not_found"] = missing
            if not content:
                extra["excerpt"] = "Nothing in this section matches `find`; try search_within_paper to locate it."
        elif estimate_tokens(content) > max_tokens:
            content = content[: int(max_tokens * 3.8)]
            content = content.rsplit("\n", 1)[0] if "\n" in content else content
            truncated = True
            extra["next_offset"] = max(offset, 0) + len(content)
            extra["hint"] = "Long section. Pass find='phrase; phrase' to get only the passages you need, or offset=next_offset to read on."

        return {
            "paper_id": paper_id,
            "order": chosen["sec_order"],
            "heading": chosen["heading"],
            "level": chosen["level"],
            "line_start": chosen["line_start"],
            "line_end": chosen["line_end"],
            "is_appendix": bool(chosen["is_appendix"]),
            "est_tokens": chosen["est_tokens"],
            "truncated": truncated,
            **extra,
            "content": content,
        }

    def search(
        self,
        query: str,
        mode: str = "hybrid",  # hybrid | bm25 | semantic
        tag: str | None = None,
        since: str | None = None,
        scope: str = "all",  # all | cards | sections
        top_k: int = 8,
        rerank: bool = False,
        rerank_top_n: int = 20,
    ) -> list[SearchHit]:
        """Hybrid BM25 + Cached 2-Stage Local Semantic RRF search over cards and parent sections."""
        if not query or not query.strip():
            return []

        tag_norm = tag.strip().lower() if tag else None

        with self._connect() as conn:
            paper_rows = conn.execute(
                "SELECT paper_id, title, published, venue, tags_json, thesis, est_tokens FROM papers"
            ).fetchall()

            paper_map: dict[str, dict[str, Any]] = {}
            allowed_ids: set[str] = set()
            for r in paper_rows:
                tags = json.loads(r["tags_json"] or "[]")
                if tag_norm and tag_norm not in [t.lower() for t in tags]:
                    continue
                if since and (r["published"] or "") < since:
                    continue
                pid = r["paper_id"]
                allowed_ids.add(pid)
                paper_map[pid] = {
                    "title": r["title"],
                    "published": r["published"],
                    "venue": r["venue"],
                    "tags": tags,
                    "thesis": r["thesis"],
                    "est_tokens": r["est_tokens"],
                }

            if not allowed_ids:
                return []

            rrf_k = 60.0
            candidates: dict[tuple[str, str], dict[str, Any]] = {}

            def add_rank(pid: str, heading: str, rank: int, snippet: str, src: str, weight: float = 1.0) -> None:
                key = (pid, heading)
                inc = weight / (rrf_k + rank)
                if key not in candidates:
                    candidates[key] = {"score": inc, "snippet": snippet, "sources": {src}}
                else:
                    candidates[key]["score"] += inc
                    candidates[key]["sources"].add(src)
                    if len(snippet) > len(candidates[key]["snippet"]):
                        candidates[key]["snippet"] = snippet

            # --- 1. BM25 (SQLite FTS5): strict AND pass first, then relaxed OR fallback ---
            if mode in ("hybrid", "bm25"):
                fts_terms = _extract_fts_terms(query)
                and_q = _sanitize_fts_and_query(query)
                fts_q = _sanitize_fts_query(query)

                if and_q:
                    strict_card_rows = []
                    strict_sec_rows = []
                    strict_pids: set[str] = set()

                    if scope in ("all", "cards"):
                        rows = conn.execute(
                            """
                            SELECT paper_id, abstract, thesis, bm25(papers_fts, 0.0, 5.0, 1.0, 3.0, 2.0, 3.5, 2.0, 1.5) AS rank_score
                            FROM papers_fts
                            WHERE papers_fts MATCH ?
                            ORDER BY rank_score ASC
                            LIMIT ?
                            """,
                            (and_q, top_k * 4),
                        ).fetchall()
                        for r in rows:
                            pid = r["paper_id"]
                            if pid in allowed_ids:
                                strict_card_rows.append(r)
                                strict_pids.add(pid)

                    if scope in ("all", "sections"):
                        rows = conn.execute(
                            """
                            SELECT paper_id, heading, content, bm25(sections_fts, 0.0, 0.0, 3.0, 1.0) AS rank_score
                            FROM sections_fts
                            WHERE sections_fts MATCH ?
                            ORDER BY rank_score ASC
                            LIMIT ?
                            """,
                            (and_q, top_k * 5),
                        ).fetchall()
                        for r in rows:
                            pid = r["paper_id"]
                            if pid in allowed_ids:
                                strict_sec_rows.append(r)
                                strict_pids.add(pid)

                    is_rare_exact = 1 <= len(strict_pids) <= 5
                    card_w = 1.65 + (1.35 if is_rare_exact else 0.0)
                    sec_w = 1.55 + (1.35 if is_rare_exact else 0.0)

                    for rank, r in enumerate(strict_card_rows, start=1):
                        snip = _make_snippet(r["thesis"] + " " + r["abstract"], query)
                        add_rank(r["paper_id"], "Paper Card / Abstract", rank, snip, "bm25", weight=card_w)
                    for rank, r in enumerate(strict_sec_rows, start=1):
                        snip = _make_snippet(r["content"], query)
                        add_rank(r["paper_id"], r["heading"], rank, snip, "bm25", weight=sec_w)

                if fts_q and (len(fts_terms) > 1 or not and_q):
                    if scope in ("all", "cards"):
                        rows = conn.execute(
                            """
                            SELECT paper_id, abstract, thesis, bm25(papers_fts, 0.0, 5.0, 1.0, 3.0, 2.0, 3.5, 2.0, 1.5) AS rank_score
                            FROM papers_fts
                            WHERE papers_fts MATCH ?
                            ORDER BY rank_score ASC
                            LIMIT ?
                            """,
                            (fts_q, top_k * 4),
                        ).fetchall()
                        rank = 1
                        for r in rows:
                            pid = r["paper_id"]
                            if pid not in allowed_ids:
                                continue
                            snip = _make_snippet(r["thesis"] + " " + r["abstract"], query)
                            add_rank(pid, "Paper Card / Abstract", rank, snip, "bm25", weight=1.15)
                            rank += 1

                    if scope in ("all", "sections"):
                        rows = conn.execute(
                            """
                            SELECT paper_id, heading, content, bm25(sections_fts, 0.0, 0.0, 3.0, 1.0) AS rank_score
                            FROM sections_fts
                            WHERE sections_fts MATCH ?
                            ORDER BY rank_score ASC
                            LIMIT ?
                            """,
                            (fts_q, top_k * 5),
                        ).fetchall()
                        rank = 1
                        for r in rows:
                            pid = r["paper_id"]
                            if pid not in allowed_ids:
                                continue
                            snip = _make_snippet(r["content"], query)
                            add_rank(pid, r["heading"], rank, snip, "bm25", weight=1.0)
                            rank += 1

            # --- 2. Cached 2-Stage Local Semantic Search ---
            if mode in ("hybrid", "semantic"):
                self._ensure_vector_caches(conn)
                q_vec = self.embedder.embed_query(query)
                top_paper_candidates: set[str] = set()

                if self._paper_vec_cache:
                    p_ids, p_mat = self._paper_vec_cache
                    if p_mat.size > 0:
                        mask = [i for i, pid in enumerate(p_ids) if pid in allowed_ids]
                        if mask:
                            sub_mat = p_mat[mask] if len(mask) < len(p_ids) else p_mat
                            sub_ids = [p_ids[i] for i in mask] if len(mask) < len(p_ids) else p_ids
                            stage1_k = max(top_k * 5, 40)
                            for rank, (idx, _sim) in enumerate(cosine_top_k(q_vec, sub_mat, stage1_k), start=1):
                                pid = sub_ids[idx]
                                top_paper_candidates.add(pid)
                                if scope in ("all", "cards") and rank <= top_k * 4:
                                    add_rank(pid, "Paper Card / Abstract", rank, paper_map[pid]["thesis"], "semantic", weight=1.1)

                if scope in ("all", "sections"):
                    # 2-stage pruning when corpus is large (>100 allowed papers)
                    sec_allowed = (
                        (top_paper_candidates | {pid for pid, _ in candidates.keys()})
                        if len(allowed_ids) > 100 and top_paper_candidates
                        else allowed_ids
                    )

                    if self._section_vec_cache is not None:
                        s_meta, s_mat = self._section_vec_cache
                        if s_mat.size > 0:
                            s_mask = [i for i, (pid, _, _) in enumerate(s_meta) if pid in sec_allowed]
                            if s_mask:
                                sub_mat = s_mat[s_mask] if len(s_mask) < len(s_meta) else s_mat
                                sub_meta = [s_meta[i] for i in s_mask] if len(s_mask) < len(s_meta) else s_meta
                                top_sec_hits = cosine_top_k(q_vec, sub_mat, top_k * 5)
                                hit_sec_ids = [sub_meta[idx][2] for idx, _ in top_sec_hits]
                                content_map: dict[int, str] = {}
                                if hit_sec_ids:
                                    qmarks = ",".join("?" * len(hit_sec_ids))
                                    for cr in conn.execute(
                                        f"SELECT section_id, content FROM sections WHERE section_id IN ({qmarks})",
                                        hit_sec_ids,
                                    ).fetchall():
                                        content_map[int(cr["section_id"])] = cr["content"]
                                for rank, (idx, _sim) in enumerate(top_sec_hits, start=1):
                                    pid, heading, sid = sub_meta[idx]
                                    snip = _make_snippet(content_map.get(sid, paper_map[pid]["thesis"]), query)
                                    add_rank(pid, heading, rank, snip, "semantic", weight=1.0)
                    elif sec_allowed:
                        # Ultra-large corpus (>25k sections): query only candidate papers' sections directly from SQLite
                        qmarks = ",".join("?" * len(sec_allowed))
                        sec_rows = conn.execute(
                            f"SELECT paper_id, heading, content, embedding FROM sections WHERE paper_id IN ({qmarks}) AND embedding IS NOT NULL",
                            list(sec_allowed),
                        ).fetchall()
                        if sec_rows:
                            mat = np.vstack([blob_to_vec(sr["embedding"]) for sr in sec_rows])
                            for rank, (idx, _sim) in enumerate(cosine_top_k(q_vec, mat, top_k * 5), start=1):
                                sr = sec_rows[idx]
                                add_rank(sr["paper_id"], sr["heading"], rank, _make_snippet(sr["content"], query), "semantic", weight=1.0)

        # Deduplicate to best hit per paper_id
        best_per_paper: dict[str, tuple[str, dict[str, Any]]] = {}
        for (pid, heading), data in sorted(candidates.items(), key=lambda kv: -kv[1]["score"]):
            if pid not in best_per_paper:
                best_per_paper[pid] = (heading, data)
            elif best_per_paper[pid][0] == "Paper Card / Abstract" and heading != "Paper Card / Abstract":
                best_per_paper[pid][1]["score"] += data["score"] * 0.25
                best_per_paper[pid] = (heading, best_per_paper[pid][1])

        pool_size = max(rerank_top_n, top_k) if rerank else top_k
        ranked = sorted(best_per_paper.items(), key=lambda kv: -kv[1][1]["score"])[:pool_size]

        if rerank and len(ranked) > 1:
            docs = [
                f"{paper_map[pid]['title']}\nSection: {heading}\n{paper_map[pid]['thesis']}\n{data['snippet']}"
                for pid, (heading, data) in ranked
            ]
            ce_scores = self.reranker.score_documents(query, docs)
            rescored = [
                (ce, pid, heading, data)
                for (pid, (heading, data)), ce in zip(ranked, ce_scores)
            ]
            rescored.sort(key=lambda item: -item[0])
            ranked = [
                (pid, (heading, {**data, "score": ce, "sources": set(data["sources"]) | {"rerank"}}))
                for ce, pid, heading, data in rescored[:top_k]
            ]
        else:
            ranked = ranked[:top_k]

        hits: list[SearchHit] = []
        for pid, (heading, data) in ranked:
            pm = paper_map[pid]
            srcs = data["sources"]
            if "rerank" in srcs:
                mtype = "reranked"
            else:
                mtype = "hybrid" if len(srcs) > 1 else next(iter(srcs))
            hits.append(
                SearchHit(
                    paper_id=pid,
                    title=pm["title"],
                    score=round(float(data["score"]), 5),
                    match_type=mtype,
                    section_heading=heading,
                    snippet=data["snippet"],
                    tags=pm["tags"],
                    published=pm["published"],
                    venue=pm["venue"],
                    est_tokens=pm["est_tokens"],
                )
            )
        return hits

    def search_within_paper(
        self,
        paper_id: str,
        query: str,
        top_k: int = 3,
    ) -> list[dict[str, Any]]:
        """Scoped hybrid BM25 + semantic section search inside a single paper."""
        pid = paper_id.strip()
        if not pid or not query or not query.strip():
            return []

        with self._connect() as conn:
            sec_rows = conn.execute(
                """
                SELECT section_id, sec_order, heading, level, is_appendix, est_tokens, content, embedding
                FROM sections WHERE paper_id = ? ORDER BY sec_order ASC
                """,
                (pid,),
            ).fetchall()
            if not sec_rows:
                return []

            by_sid = {int(r["section_id"]): r for r in sec_rows}
            rrf_k = 60.0
            scores: dict[int, float] = {}
            sources: dict[int, set[str]] = {}

            def add_hit(sid: int, rank: int, src: str, weight: float = 1.0) -> None:
                scores[sid] = scores.get(sid, 0.0) + weight / (rrf_k + rank)
                sources.setdefault(sid, set()).add(src)

            fts_terms = _extract_fts_terms(query)
            and_q = _sanitize_fts_and_query(query)
            fts_q = _sanitize_fts_query(query)
            if and_q:
                bm25_rows = conn.execute(
                    """
                    SELECT section_id, bm25(sections_fts, 0.0, 0.0, 3.0, 1.0) AS rank_score
                    FROM sections_fts
                    WHERE paper_id = ? AND sections_fts MATCH ?
                    ORDER BY rank_score ASC
                    LIMIT 20
                    """,
                    (pid, and_q),
                ).fetchall()
                for rank, br in enumerate(bm25_rows, start=1):
                    sid = int(br["section_id"])
                    if sid in by_sid:
                        add_hit(sid, rank, "bm25", weight=1.5)
            if fts_q and (len(fts_terms) > 1 or not and_q):
                bm25_rows = conn.execute(
                    """
                    SELECT section_id, bm25(sections_fts, 0.0, 0.0, 3.0, 1.0) AS rank_score
                    FROM sections_fts
                    WHERE paper_id = ? AND sections_fts MATCH ?
                    ORDER BY rank_score ASC
                    LIMIT 20
                    """,
                    (pid, fts_q),
                ).fetchall()
                for rank, br in enumerate(bm25_rows, start=1):
                    sid = int(br["section_id"])
                    if sid in by_sid:
                        add_hit(sid, rank, "bm25", weight=1.0)

        emb_rows = [r for r in sec_rows if r["embedding"] is not None]
        if emb_rows:
            q_vec = self.embedder.embed_query(query)
            mat = np.vstack([blob_to_vec(r["embedding"]) for r in emb_rows])
            for rank, (idx, _sim) in enumerate(cosine_top_k(q_vec, mat, min(20, len(emb_rows))), start=1):
                sid = int(emb_rows[idx]["section_id"])
                add_hit(sid, rank, "semantic", weight=1.0)

        ranked_sids = sorted(scores.items(), key=lambda kv: -kv[1])[: max(1, min(top_k, 10))]
        out: list[dict[str, Any]] = []
        for sid, sc in ranked_sids:
            r = by_sid[sid]
            srcs = sources.get(sid, set())
            out.append(
                {
                    "order": int(r["sec_order"]),
                    "heading": r["heading"],
                    "level": int(r["level"]),
                    "is_appendix": bool(r["is_appendix"]),
                    "est_tokens": int(r["est_tokens"]),
                    "score": round(float(sc), 5),
                    "match_type": "hybrid" if len(srcs) > 1 else (next(iter(srcs)) if srcs else "semantic"),
                    "snippet": _make_snippet(r["content"], query, max_chars=280),
                }
            )
        return out

    def find_related_papers(self, paper_id: str, top_k: int = 5) -> list[dict[str, Any]]:
        """Find semantically + topically related papers in the library."""
        with self._connect() as conn:
            self._ensure_vector_caches(conn)
            rows = conn.execute(
                "SELECT paper_id, title, published, venue, tags_json, thesis FROM papers"
            ).fetchall()

        meta_map: dict[str, dict[str, Any]] = {}
        for r in rows:
            meta_map[r["paper_id"]] = {
                "paper_id": r["paper_id"],
                "title": r["title"],
                "published": r["published"],
                "venue": r["venue"],
                "tags": json.loads(r["tags_json"] or "[]"),
                "thesis": r["thesis"],
            }

        if paper_id not in meta_map or not self._paper_vec_cache:
            return []

        p_ids, p_mat = self._paper_vec_cache
        id_to_idx = {pid: i for i, pid in enumerate(p_ids)}
        target_tags = set(meta_map[paper_id]["tags"])
        sims: dict[str, float] = {}
        if paper_id in id_to_idx and p_mat.size > 0:
            tvec = p_mat[id_to_idx[paper_id]]
            dot = p_mat @ tvec
            for i, pid in enumerate(p_ids):
                if pid != paper_id:
                    sims[pid] = float(dot[i])

        scored: list[tuple[float, dict[str, Any]]] = []
        for pid, item in meta_map.items():
            if pid == paper_id:
                continue
            sim = sims.get(pid, 0.0)
            other_tags = set(item["tags"])
            union = len(target_tags | other_tags)
            jaccard = (len(target_tags & other_tags) / union) if union else 0.0
            combined = 0.8 * sim + 0.2 * jaccard
            out = dict(item)
            out["similarity"] = round(combined, 4)
            scored.append((combined, out))

        scored.sort(key=lambda kv: -kv[0])
        return [item for _, item in scored[:top_k]]

    def add_note(self, paper_id: str, note_text: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO notes (paper_id, note_text, created_at) VALUES (?, ?, ?)",
                (paper_id, note_text.strip(), now_iso),
            )

    def get_papers_metadata(
        self,
        paper_ids: list[str] | None = None,
        tag: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return full metadata rows (including authors_json) for citation export or graph building."""
        with self._connect() as conn:
            if paper_ids:
                clean_ids = [pid.strip() for pid in paper_ids if pid and pid.strip()]
                if not clean_ids:
                    return []
                qmarks = ",".join("?" * len(clean_ids))
                rows = conn.execute(
                    f"""
                    SELECT paper_id, title, authors_json, published, venue, url, source_type,
                           extraction_method, tags_json, arxiv_categories_json
                    FROM papers WHERE paper_id IN ({qmarks})
                    """,
                    clean_ids,
                ).fetchall()
                by_id = {r["paper_id"]: dict(r) for r in rows}
                return [by_id[pid] for pid in clean_ids if pid in by_id]

            rows = conn.execute(
                """
                SELECT paper_id, title, authors_json, published, venue, url, source_type,
                       extraction_method, tags_json, arxiv_categories_json
                FROM papers ORDER BY published DESC, paper_id ASC
                """
            ).fetchall()

        out: list[dict[str, Any]] = []
        norm_tag = tag.strip().lower() if tag else ""
        for r in rows:
            d = dict(r)
            if norm_tag:
                tags = [str(t).lower() for t in json.loads(d.get("tags_json") or "[]")]
                if norm_tag not in tags:
                    continue
            out.append(d)
        return out

    def rebuild_citations(self, refs_dir: Path | None = None) -> int:
        """Scan refs/*.json and populate internal citation edges between papers in the library."""
        from research_kb.citations import build_citation_edges
        from research_kb.config import REFS_DIR

        rows = self.get_papers_metadata()
        edges = build_citation_edges(rows, refs_dir=refs_dir or REFS_DIR)
        with self._connect() as conn:
            conn.execute("DELETE FROM citations")
            if edges:
                conn.executemany(
                    "INSERT OR IGNORE INTO citations (citing_paper_id, cited_paper_id, match_method) VALUES (?, ?, ?)",
                    edges,
                )
        return len(edges)

    def _ensure_citations_populated(self) -> None:
        with self._connect() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM citations").fetchone()[0]
        if cnt == 0:
            self.rebuild_citations()

    def get_citation_links(self, paper_id: str) -> dict[str, Any]:
        """Return internal papers cited by `paper_id` and internal papers that cite `paper_id`."""
        self._ensure_citations_populated()
        pid = paper_id.strip()
        with self._connect() as conn:
            cites = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT c.cited_paper_id AS paper_id, p.title, p.published, p.venue, c.match_method
                    FROM citations c JOIN papers p ON p.paper_id = c.cited_paper_id
                    WHERE c.citing_paper_id = ?
                    ORDER BY p.published DESC
                    """,
                    (pid,),
                ).fetchall()
            ]
            cited_by = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT c.citing_paper_id AS paper_id, p.title, p.published, p.venue, c.match_method
                    FROM citations c JOIN papers p ON p.paper_id = c.citing_paper_id
                    WHERE c.cited_paper_id = ?
                    ORDER BY p.published DESC
                    """,
                    (pid,),
                ).fetchall()
            ]
        return {"paper_id": pid, "cites_in_library": cites, "cited_by_in_library": cited_by}

    def top_cited_in_library(self, tag: str | None = None, limit: int = 15) -> list[dict[str, Any]]:
        """Rank library papers by how many other papers in the library cite them."""
        self._ensure_citations_populated()
        norm_tag = tag.strip().lower() if tag else ""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.paper_id, p.title, p.published, p.venue, p.tags_json,
                       COUNT(c.citing_paper_id) AS in_library_citations
                FROM citations c
                JOIN papers p ON p.paper_id = c.cited_paper_id
                GROUP BY p.paper_id
                ORDER BY in_library_citations DESC, p.published DESC
                """
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            tags = json.loads(r["tags_json"] or "[]")
            if norm_tag and norm_tag not in [str(t).lower() for t in tags]:
                continue
            out.append(
                {
                    "paper_id": r["paper_id"],
                    "title": r["title"],
                    "published": r["published"],
                    "venue": r["venue"],
                    "tags": tags,
                    "in_library_citations": r["in_library_citations"],
                }
            )
            if len(out) >= limit:
                break
        return out
