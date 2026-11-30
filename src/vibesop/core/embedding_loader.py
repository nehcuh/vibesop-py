"""Shared SentenceTransformer loader — offline-first with explicit online retry.

gate40 主项 (r2.2 §1): hook cold-start paid 13-30s per prompt because every
``SentenceTransformer(...)`` load went online (HF Hub HEAD requests). All six
load sites route through :func:`load_sentence_transformer`: try
``local_files_only=True`` first (cache hit → no network), and on any
cache-miss-class failure retry exactly once online (first download, or
completion of a broken/partial cache — no silent downgrade).

Exception taxonomy (pinned by gate40 §1.2):

- ``ImportError`` / ``KeyboardInterrupt`` / ``SystemExit`` / ``MemoryError``
  from the offline attempt are re-raised WITHOUT retry. They are not
  cache-miss signals, and retrying would turn a millisecond fail-open into
  a 13-30s online wait (the Grok hook's 10s timeout would kill the process
  before fail-open even ran).
- Any other ``Exception`` from the offline attempt triggers one online
  retry; if the retry also raises, that exception propagates AS-IS — no
  new wrapper type — so each call site's existing ``except`` shape keeps
  its exact semantics.

The helper is stateless: every call is independent. Per-site sticky-failure
semantics (e.g. ``EmbeddingRecall._model_failed``) stay with the call sites.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "clear_sentence_transformer_cache",
    "get_cached_sentence_transformer",
    "load_sentence_transformer",
]

_MODEL_CACHE: dict[str, tuple[Any, Any]] = {}
_MODEL_CACHE_LOCK = threading.Lock()
_MODEL_KEY_LOCKS: dict[str, threading.Lock] = {}


def clear_sentence_transformer_cache() -> None:
    """Clear the process-level SentenceTransformer singleton cache."""
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE.clear()
        _MODEL_KEY_LOCKS.clear()


def _get_key_lock(model_name: str) -> threading.Lock:
    with _MODEL_CACHE_LOCK:
        lock = _MODEL_KEY_LOCKS.get(model_name)
        if lock is None:
            lock = threading.Lock()
            _MODEL_KEY_LOCKS[model_name] = lock
        return lock


def get_cached_sentence_transformer(model_name: str) -> Any:
    """Return a process-wide cached SentenceTransformer for *model_name*.

    Delegates to :func:`load_sentence_transformer` on cache miss so offline-first
    retry semantics, exception taxonomy, and test patches on
    ``load_sentence_transformer`` or ``sentence_transformers.SentenceTransformer``
    are preserved verbatim. Failures are never cached.
    """
    # If load_sentence_transformer has been monkeypatched (e.g. in tests where
    # sentence_transformers is absent or stubbed to None), bypass importing
    # sentence_transformers and delegate directly so patches work cleanly.
    if load_sentence_transformer is not _ORIG_LOAD_SENTENCE_TRANSFORMER:
        return load_sentence_transformer(model_name)

    from sentence_transformers import (
        SentenceTransformer,  # pyright: ignore[reportMissingImports]
    )

    with _MODEL_CACHE_LOCK:
        entry = _MODEL_CACHE.get(model_name)
        if entry is not None and entry[0] is SentenceTransformer:
            return entry[1]

    # Per-model single-flight lock prevents cold-start thundering herd
    # (multiple threads loading duplicate ~470MB MiniLM weights concurrently).
    key_lock = _get_key_lock(model_name)
    with key_lock:
        with _MODEL_CACHE_LOCK:
            entry = _MODEL_CACHE.get(model_name)
            if entry is not None and entry[0] is SentenceTransformer:
                return entry[1]
        model = load_sentence_transformer(model_name)
        with _MODEL_CACHE_LOCK:
            _MODEL_CACHE[model_name] = (SentenceTransformer, model)
            return model


def load_sentence_transformer(model_name: str) -> Any:
    """Load a SentenceTransformer offline-first, with one explicit online retry.

    Raises whatever the underlying load raises (see module docstring for the
    retry taxonomy); the caller's existing fail-open handling applies.
    """
    from sentence_transformers import (
        SentenceTransformer,  # pyright: ignore[reportMissingImports]
    )

    try:
        model = SentenceTransformer(model_name, local_files_only=True)
    except (ImportError, KeyboardInterrupt, SystemExit, MemoryError):
        raise  # not a cache-miss class — never retry online
    except Exception:
        logger.debug(
            "offline load of %r failed; retrying online (first download or broken cache)",
            model_name,
        )
        model = SentenceTransformer(model_name)  # second failure re-raises as-is
        logger.debug("online retry of %r succeeded", model_name)
    else:
        logger.debug("loaded %r from local cache (local_files_only=True)", model_name)
    return model


_ORIG_LOAD_SENTENCE_TRANSFORMER = load_sentence_transformer
