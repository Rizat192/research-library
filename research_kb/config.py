"""Configuration, paths, and flexible topic taxonomy loader."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"
TOPICS_CONFIG_PATH = CONFIG_DIR / "topics.yaml"

PAPERS_DIR = ROOT_DIR / "papers"
CARDS_DIR = ROOT_DIR / "cards"
REFS_DIR = ROOT_DIR / "refs"
TOPICS_DIR = ROOT_DIR / "topics"
NOTES_DIR = ROOT_DIR / "notes"
INDEX_DIR = ROOT_DIR / "index"
CACHE_DIR = ROOT_DIR / ".cache"
FASTEMBED_CACHE_DIR = CACHE_DIR / "fastembed"

DB_PATH = INDEX_DIR / "research.db"
INDEX_MD_PATH = ROOT_DIR / "INDEX.md"

# Lightweight, high-accuracy local ONNX embedding model (~65 MB, 384-dim)
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
# Choices of `cli.py search-model`. Both give 384 numbers, so mixing them would go unnoticed: the database records its model.
EMBEDDING_MODELS = {
    "english": DEFAULT_EMBEDDING_MODEL,
    "multilingual": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",  # ~240 MB
}
# Lightweight local ONNX cross-encoder reranker (~22 MB, optional/eval-gated)
DEFAULT_RERANKER_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"

# Polite user-agent for arXiv / OpenReview / HF requests
HTTP_USER_AGENT = "ResearchKB/1.0 (local academic knowledge base; mailto:local-user@example.com)"


@dataclass
class TopicDefinition:
    slug: str
    name: str
    description: str = ""
    arxiv_categories: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)


def ensure_directories() -> None:
    """Create all standard workspace directories if missing."""
    for d in (
        CONFIG_DIR,
        PAPERS_DIR,
        CARDS_DIR,
        REFS_DIR,
        NOTES_DIR,
        INDEX_DIR,
        FASTEMBED_CACHE_DIR,
    ):
        d.mkdir(parents=True, exist_ok=True)


def load_topic_definitions(path: Path = TOPICS_CONFIG_PATH) -> dict[str, TopicDefinition]:
    """Load optional starter topic definitions from config/topics.yaml."""
    if not path.exists():
        return {}
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    topics_raw = raw.get("topics") or {}
    result: dict[str, TopicDefinition] = {}
    for slug, cfg in topics_raw.items():
        if not isinstance(cfg, dict):
            continue
        result[slug] = TopicDefinition(
            slug=slug,
            name=str(cfg.get("name") or slug.replace("-", " ").title()),
            description=str(cfg.get("description") or ""),
            arxiv_categories=list(cfg.get("arxiv_categories") or []),
            keywords=[str(k).lower() for k in (cfg.get("keywords") or [])],
        )
    return result
