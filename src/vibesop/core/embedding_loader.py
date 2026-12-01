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
from collections.abc import Sequence
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_EMBEDDING_MODEL = "paraphrase-multilingual-MiniLM-L12-v2"
FASTEMBED_MODEL_ALIASES: dict[str, str] = {
    "paraphrase-multilingual-MiniLM-L12-v2": (
        "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    ),
}
_SENTENCE_TRANSFORMER_ALIASES: dict[str, str] = {v: k for k, v in FASTEMBED_MODEL_ALIASES.items()}

__all__ = [
    "DEFAULT_EMBEDDING_MODEL",
    "FASTEMBED_MODEL_ALIASES",
    "clear_embedding_model_cache",
    "clear_sentence_transformer_cache",
    "encode_texts",
    "get_cached_fastembed_model",
    "get_cached_sentence_transformer",
    "load_sentence_transformer",
]

_MODEL_CACHE: dict[str, tuple[Any, Any]] = {}
_MODEL_CACHE_LOCK = threading.Lock()
_MODEL_KEY_LOCKS: dict[str, threading.Lock] = {}

_FASTEMBED_CACHE: dict[str, tuple[Any, Any]] = {}
_FASTEMBED_CACHE_LOCK = threading.Lock()
_FASTEMBED_KEY_LOCKS: dict[str, threading.Lock] = {}


def clear_sentence_transformer_cache() -> None:
    """Clear process-level cached embedding models (SentenceTransformer & FastEmbed)."""
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE.clear()
        _MODEL_KEY_LOCKS.clear()
    with _FASTEMBED_CACHE_LOCK:
        _FASTEMBED_CACHE.clear()
        _FASTEMBED_KEY_LOCKS.clear()


clear_embedding_model_cache = clear_sentence_transformer_cache


def _get_fastembed_key_lock(model_name: str) -> threading.Lock:
    with _FASTEMBED_CACHE_LOCK:
        lock = _FASTEMBED_KEY_LOCKS.get(model_name)
        if lock is None:
            lock = threading.Lock()
            _FASTEMBED_KEY_LOCKS[model_name] = lock
        return lock


def _load_fastembed_offline_first(text_embedding_cls: Any, model_name: str) -> Any:
    """Load FastEmbed offline-first with one explicit online retry (mirrors gate40)."""
    try:
        return text_embedding_cls(model_name=model_name, local_files_only=True)
    except (ImportError, KeyboardInterrupt, SystemExit, MemoryError):
        raise
    except TypeError:
        # Older fastembed builds or test doubles that do not accept local_files_only.
        return text_embedding_cls(model_name=model_name)
    except Exception:
        logger.debug(
            "offline fastembed load of %r failed; retrying online (first download or broken cache)",
            model_name,
        )
        return text_embedding_cls(model_name=model_name)


def get_cached_fastembed_model(model_name: str = DEFAULT_EMBEDDING_MODEL) -> Any:
    """Return a process-wide cached ``fastembed.TextEmbedding`` singleton.

    Normalizes bare ``paraphrase-multilingual-MiniLM-L12-v2`` to the namespaced
    ONNX id required by fastembed >= 0.8 and loads offline-first with one online
    retry. Raises ``ImportError`` when fastembed is not installed; failures are
    never cached.
    """
    from fastembed import TextEmbedding  # pyright: ignore[reportMissingImports]

    resolved = FASTEMBED_MODEL_ALIASES.get(model_name, model_name)
    with _FASTEMBED_CACHE_LOCK:
        entry = _FASTEMBED_CACHE.get(resolved)
        if entry is not None and entry[0] is TextEmbedding:
            return entry[1]

    key_lock = _get_fastembed_key_lock(resolved)
    with key_lock:
        with _FASTEMBED_CACHE_LOCK:
            entry = _FASTEMBED_CACHE.get(resolved)
            if entry is not None and entry[0] is TextEmbedding:
                return entry[1]
        model = _load_fastembed_offline_first(TextEmbedding, resolved)
        with _FASTEMBED_CACHE_LOCK:
            _FASTEMBED_CACHE[resolved] = (TextEmbedding, model)
            return model


def encode_texts(
    texts: Sequence[str],
    *,
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    prefer_fastembed: bool = True,
) -> list[list[float]] | None:
    """Canonical unified text encoder across FastEmbed (ONNX) and SentenceTransformer.

    Tries the lightweight ONNX ``fastembed`` backend first (when ``prefer_fastembed``
    is True and installed), falling back seamlessly to the cached
    ``SentenceTransformer`` singleton. Returns ``None`` if neither optional
    ``[semantic]`` backend is available or encoding fails (fail-open).
    Fatal errors (``MemoryError``, ``KeyboardInterrupt``, ``SystemExit``) are
    never swallowed.
    """
    text_list = list(texts)
    if not text_list:
        return []

    if prefer_fastembed:
        try:
            fe_model = get_cached_fastembed_model(model_name)
            raw = list(fe_model.embed(text_list))
            return [v.tolist() if hasattr(v, "tolist") else [float(x) for x in v] for v in raw]
        except (KeyboardInterrupt, SystemExit, MemoryError):
            raise
        except ImportError:
            logger.debug("fastembed not installed; trying SentenceTransformer fallback")
        except Exception as exc:
            logger.debug("fastembed encode failed (%s); trying SentenceTransformer fallback", exc)

    try:
        st_model = get_cached_sentence_transformer(model_name)
        raw_st = st_model.encode(text_list, show_progress_bar=False)
        return [v.tolist() if hasattr(v, "tolist") else [float(x) for x in v] for v in raw_st]
    except (KeyboardInterrupt, SystemExit, MemoryError):
        raise
    except ImportError:
        logger.debug("No optional embedding backend installed (fastembed / sentence-transformers)")
        return None
    except Exception as exc:
        logger.debug("SentenceTransformer encode failed: %s", exc)
        return None


def _get_key_lock(model_name: str) -> threading.Lock:
    with _MODEL_CACHE_LOCK:
        lock = _MODEL_KEY_LOCKS.get(model_name)
        if lock is None:
            lock = threading.Lock()
            _MODEL_KEY_LOCKS[model_name] = lock
        return lock


def get_cached_sentence_transformer(model_name: str) -> Any:
    """Return a process-wide cached SentenceTransformer for *model_name*.

    Normalizes namespaced aliases (e.g. ``sentence-transformers/paraphrase-...``)
    to the canonical bare model name so FastEmbed fallback callers share the same
    ~470MB singleton instead of loading a duplicate copy.

    Delegates to :func:`load_sentence_transformer` on cache miss so offline-first
    retry semantics, exception taxonomy, and test patches on
    ``load_sentence_transformer`` or ``sentence_transformers.SentenceTransformer``
    are preserved verbatim. Failures are never cached.
    """
    resolved = _SENTENCE_TRANSFORMER_ALIASES.get(model_name, model_name)
    # If load_sentence_transformer has been monkeypatched (e.g. in tests where
    # sentence_transformers is absent or stubbed to None), bypass importing
    # sentence_transformers and delegate directly so patches work cleanly.
    if load_sentence_transformer is not _ORIG_LOAD_SENTENCE_TRANSFORMER:
        return load_sentence_transformer(resolved)

    from sentence_transformers import (
        SentenceTransformer,  # pyright: ignore[reportMissingImports]
    )

    with _MODEL_CACHE_LOCK:
        entry = _MODEL_CACHE.get(resolved)
        if entry is not None and entry[0] is SentenceTransformer:
            return entry[1]

    # Per-model single-flight lock prevents cold-start thundering herd
    # (multiple threads loading duplicate ~470MB MiniLM weights concurrently).
    key_lock = _get_key_lock(resolved)
    with key_lock:
        with _MODEL_CACHE_LOCK:
            entry = _MODEL_CACHE.get(resolved)
            if entry is not None and entry[0] is SentenceTransformer:
                return entry[1]
        model = load_sentence_transformer(resolved)
        with _MODEL_CACHE_LOCK:
            _MODEL_CACHE[resolved] = (SentenceTransformer, model)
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
