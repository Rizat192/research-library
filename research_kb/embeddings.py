"""100% local ONNX dense embeddings via fastembed (ASCII cache path safe for Windows)."""

from __future__ import annotations

from typing import Iterable

import numpy as np

from research_kb.config import DEFAULT_EMBEDDING_MODEL, DEFAULT_RERANKER_MODEL, FASTEMBED_CACHE_DIR


class LocalEmbedder:
    """Lazy-loading local ONNX embedding wrapper using fastembed (zero API keys, zero PyTorch)."""

    def __init__(self, model_name: str = DEFAULT_EMBEDDING_MODEL) -> None:
        self.model_name = model_name
        self._model = None

    @property
    def model(self):
        if self._model is None:
            FASTEMBED_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            from fastembed import TextEmbedding

            self._model = TextEmbedding(
                model_name=self.model_name,
                cache_dir=str(FASTEMBED_CACHE_DIR),
            )
        return self._model

    def embed_texts(self, texts: Iterable[str], batch_size: int = 32) -> list[np.ndarray]:
        items = [t.strip() if t and t.strip() else " " for t in texts]
        if not items:
            return []
        vecs: list[np.ndarray] = []
        for raw in self.model.embed(items, batch_size=batch_size):
            arr = np.asarray(raw, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            if norm > 0:
                arr = arr / norm
            vecs.append(arr)
        return vecs

    def embed_query(self, query: str) -> np.ndarray:
        if "bge" not in self.model_name:
            return self.embed_texts([query])[0]
        # BGE models benefit from query prefix for retrieval
        prefixed = f"Represent this sentence for searching relevant passages: {query.strip()}"
        return self.embed_texts([prefixed])[0]


class LocalReranker:
    """Lazy-loading local ONNX cross-encoder reranker via fastembed (ASCII cache path safe)."""

    def __init__(self, model_name: str = DEFAULT_RERANKER_MODEL) -> None:
        self.model_name = model_name
        self._model = None

    @property
    def model(self):
        if self._model is None:
            FASTEMBED_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            self._model = TextCrossEncoder(
                model_name=self.model_name,
                cache_dir=str(FASTEMBED_CACHE_DIR),
            )
        return self._model

    def score_documents(self, query: str, documents: list[str]) -> list[float]:
        """Return relevance scores aligned 1-to-1 with `documents`."""
        if not documents:
            return []
        cleaned = [d.strip() if d and d.strip() else " " for d in documents]
        return [float(s) for s in self.model.rerank(query.strip(), cleaned)]


def vec_to_blob(vec: np.ndarray) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def blob_to_vec(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


def cosine_top_k(query_vec: np.ndarray, matrix: np.ndarray, top_k: int) -> list[tuple[int, float]]:
    """Fast vectorized cosine similarity on L2-normalized float32 rows."""
    if matrix.size == 0 or len(matrix) == 0:
        return []
    scores = matrix @ query_vec
    k = min(top_k, len(scores))
    if k <= 0:
        return []
    top_idx = np.argpartition(-scores, k - 1)[:k]
    top_idx = top_idx[np.argsort(-scores[top_idx])]
    return [(int(i), float(scores[i])) for i in top_idx]
