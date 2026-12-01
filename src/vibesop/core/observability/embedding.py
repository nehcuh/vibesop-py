"""Embedding cache for task-memory loop (W1 Task A).

Stores query embeddings computed via FastEmbed (MiniLM-L12-v2). Cache
survives across CLI invocations so ``vibe recall`` doesn't re-run the
ONNX model on every query.

Cache key: ``sha1(model_id + normalize(query))[:16]`` — reuses task_id's
``normalize_query`` so cache hits align with task_id equivalence
(queries that normalize identically share one cache entry, one task_id).

Model upgrade: bump ``model_id``. Stored metadata records the model_id
used to compute each batch; on load, mismatched model_id invalidates
the whole cache (entries treated as misses → re-computed lazily).

Storage format (``.vibe/cache/embeddings.npz``):

- ``metadata`` : 0-d numpy ``<U`` array wrapping JSON ``{"model_id": ...}``
- ``keys``     : 1-d numpy ``<U16`` array of cache keys
- ``vectors``  : 2-d ``float32`` array, shape ``(N, dim)``

Cross-process safety: ``fcntl.flock`` during the read-modify-write,
mirroring ``SpanWriter``. Race tolerance: lost updates are acceptable
because embeddings are deterministic (re-computation yields the same
vector). The recent ReflectionStore race ([[project-dashboard-v3-phase-b-shipped]])
taught us RMW under a shared lock is the correct pattern; we apply it
here even though contention is low.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from pathlib import Path

import numpy as np

from vibesop.core.embedding_loader import encode_texts, get_cached_fastembed_model
from vibesop.core.observability.task_id import normalize_query
from vibesop.core.vector_store import LocalVectorStore

logger = logging.getLogger(__name__)

__all__ = ["EmbeddingCache", "get_embedding_cache"]

_DEFAULT_CACHE_PATH = Path(".vibe/cache/embeddings.npz")
# fastembed ≥0.8 requires the namespaced id; the bare name raises
# ValueError("not supported") at TextEmbedding() — which was swallowed into
# a per-query warning and silently disabled ALL embeddings (soft-merge
# never fired) until gate16 caught it on real data.
_DEFAULT_MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
_DEFAULT_MODEL_ID = "minilm-l12-v2"
_DEFAULT_DIM = 384

_embedding_cache: EmbeddingCache | None = None


class EmbeddingCache:
    """Persistent cache of query embeddings keyed by ``model_id + normalize(query)``."""

    def __init__(
        self,
        cache_path: Path | str | None = None,
        model_name: str = _DEFAULT_MODEL_NAME,
        model_id: str = _DEFAULT_MODEL_ID,
        dim: int = _DEFAULT_DIM,
    ) -> None:
        self._cache_path = Path(cache_path) if cache_path else _DEFAULT_CACHE_PATH
        self._model_name = model_name
        self._model_id = model_id
        self._dim = dim
        self._model: object | None = None
        self._lock = threading.Lock()
        self._store = LocalVectorStore(self._cache_path, model_id=self._model_id)
        self._cache: dict[str, np.ndarray] = {}
        self._load()

    def embed(self, query: str) -> np.ndarray | None:
        """Return cached embedding or compute+store. ``None`` if library missing."""
        key = self._make_key(query)
        if key is None:
            return None
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                return cached
        vec = self._compute(query)
        if vec is None:
            return None
        with self._lock:
            if self._cache.get(key) is None:
                self._cache[key] = vec
                self._flush_locked()
        return self._cache[key]

    def embed_batch(self, queries: list[str]) -> list[np.ndarray | None]:
        """Embed multiple queries. ``None`` per-slot where library missing."""
        results: list[np.ndarray | None] = [None] * len(queries)
        misses: list[tuple[int, str, str]] = []
        with self._lock:
            for i, q in enumerate(queries):
                key = self._make_key(q)
                if key is None:
                    continue
                cached = self._cache.get(key)
                if cached is not None:
                    results[i] = cached
                else:
                    misses.append((i, q, key))
        if not misses:
            return results
        computed = self._compute_batch([q for _, q, _ in misses])
        with self._lock:
            new_entries = 0
            for (idx, _, key), vec in zip(misses, computed, strict=False):
                if vec is None:
                    continue
                if self._cache.get(key) is None:
                    self._cache[key] = vec
                    new_entries += 1
                results[idx] = self._cache[key]
            if new_entries > 0:
                self._flush_locked()
        return results

    def _make_key(self, query: str) -> str | None:
        normalized = normalize_query(query)
        if not normalized:
            return None
        h = hashlib.sha1((self._model_id + "\x1f" + normalized).encode("utf-8"))
        return h.hexdigest()[:16]

    def _compute(self, query: str) -> np.ndarray | None:
        """Compute embedding via canonical unified backend (FastEmbed → SentenceTransformer)."""
        if self._model is not None:
            try:
                vecs = list(self._model.embed([query]))  # type: ignore[union-attr]
                return np.asarray(vecs[0], dtype=np.float32) if vecs else None
            except Exception as exc:
                logger.warning("embedding computation failed for query: %s", exc)
                return None
        try:
            self._model = get_cached_fastembed_model(self._model_name)
            vecs = list(self._model.embed([query]))  # type: ignore[union-attr]
            return np.asarray(vecs[0], dtype=np.float32) if vecs else None
        except ImportError:
            # FastEmbed not installed — fall back cleanly to unified encoder
            # (tries cached SentenceTransformer, returns None if absent).
            encoded = encode_texts([query], model_name=self._model_name, prefer_fastembed=False)
            return np.asarray(encoded[0], dtype=np.float32) if encoded else None
        except Exception as exc:
            logger.warning("fastembed model %r failed to load: %s", self._model_name, exc)
            return None

    def _compute_batch(self, queries: list[str]) -> list[np.ndarray | None]:
        """Compute embeddings for a batch. Default: per-query fallback.

        Subclasses can override to use FastEmbed's batched embed, which is
        meaningfully faster for >8 queries. For MVP correctness, per-query
        fallback is fine.
        """
        return [self._compute(q) for q in queries]

    def _load(self) -> None:
        """Load cache from disk via canonical LocalVectorStore."""
        self._cache = self._store.load()

    def _merge_external_locked(self) -> None:
        """Merge entries written by other processes into in-memory cache."""
        disk = self._store.load()
        for key, vec in disk.items():
            if key not in self._cache:
                self._cache[key] = vec

    def _flush_locked(self) -> None:
        """Persist cache atomically via canonical LocalVectorStore. Caller holds ``self._lock``."""
        if not self._cache:
            return
        self._cache = self._store.merge_and_save(self._cache)


def get_embedding_cache() -> EmbeddingCache:
    """Return the module-level singleton. Created lazily on first call."""
    global _embedding_cache  # noqa: PLW0603
    if _embedding_cache is None:
        _embedding_cache = EmbeddingCache()
    return _embedding_cache
