"""Canonical cross-process binary vector store (`.npz`) for local VibeSOP caches.

Consolidates persistent dense-vector storage behind one thread-safe,
cross-process locked, per-PID atomic ``.npz`` store used by
``EmbeddingCache`` (query embeddings) and ``TriageCache`` (L2b semantic cache).

Storage contract:
- Lock file follows the gate44 convention: ``<target>.lock``
  (``path.with_name(path.name + ".lock")``).
- Writes use per-PID + random temp files in the same directory and atomic
  ``Path.replace()``. Stale ``*.tmp`` cleanup runs ONLY while holding the
  cross-process lock so concurrent readers never delete active writer temps.
- ``model_id`` is persisted in ``metadata``; a mismatch invalidates the cache
  cleanly (cold start) instead of mixing incompatible vector spaces.
- All disk IO and dimension/corruption errors are fail-open and never break
  routing or CLI execution.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
from collections.abc import Collection, Mapping
from pathlib import Path

import numpy as np

from vibesop.utils import file_lock

logger = logging.getLogger(__name__)

__all__ = ["LocalVectorStore"]


class LocalVectorStore:
    """Thread-safe, cross-process persistent ``float32`` vector store backed by ``.npz``."""

    def __init__(
        self,
        store_path: Path | str,
        *,
        model_id: str,
        version: int = 1,
        blocking: bool = True,
    ) -> None:
        self.store_path = Path(store_path)
        self.model_id = model_id
        self.version = version
        self.blocking = blocking
        self._lock = threading.Lock()
        self._cached_stat: tuple[int, int] | None = None
        self._cached_data: dict[str, np.ndarray] = {}

    @property
    def lock_path(self) -> Path:
        return self.store_path.with_name(self.store_path.name + ".lock")

    def load(self) -> dict[str, np.ndarray]:
        """Load all cached vectors matching ``model_id``; returns ``{}`` on miss/corrupt.

        Uses ``(mtime_ns, st_size)`` stat caching so repeated reads of an
        unchanged ``.npz`` file avoid redundant disk decompression. Never
        deletes ``.tmp`` files outside the cross-process lock.
        """
        with self._lock:
            try:
                st = self.store_path.stat()
            except OSError:
                self._cached_stat = None
                self._cached_data = {}
                return {}
            sig = (st.st_mtime_ns, st.st_size)
            if self._cached_stat == sig:
                return dict(self._cached_data)
            data = self._read_unlocked()
            self._cached_stat = sig
            self._cached_data = data
            return dict(data)

    def merge_and_save(
        self,
        entries: Mapping[str, np.ndarray],
        *,
        drop_keys: Collection[str] = (),
        blocking: bool | None = None,
    ) -> dict[str, np.ndarray]:
        """Atomically merge *entries* with on-disk state under a cross-process lock.

        Caller-supplied *entries* take precedence over older disk entries with the
        same key; other processes' keys are preserved unless listed in *drop_keys*.
        Returns the merged dict. Fail-open: IO, lock, or shape errors keep
        in-memory *entries* without raising.
        """
        if not entries and not drop_keys:
            return {}
        drop_set = set(drop_keys)
        merged: dict[str, np.ndarray] = {}
        expected_dim: int | None = None
        for k, v in entries.items():
            if k in drop_set:
                continue
            arr = np.asarray(v, dtype=np.float32)
            if arr.ndim != 1 or arr.size == 0:
                logger.warning("vector store skipping non-1D/empty vector for key=%s", k)
                continue
            if expected_dim is None:
                expected_dim = int(arr.shape[0])
            elif int(arr.shape[0]) != expected_dim:
                logger.warning(
                    "vector store skipping mismatched vector dim=%d (expected %d) for key=%s",
                    arr.shape[0],
                    expected_dim,
                    k,
                )
                continue
            merged[k] = arr

        use_blocking = self.blocking if blocking is None else blocking
        with self._lock:
            try:
                self.store_path.parent.mkdir(parents=True, exist_ok=True)
                lock_ctx = (
                    file_lock.cross_process_lock(self.lock_path)
                    if use_blocking
                    else file_lock.cross_process_lock(self.lock_path, blocking=False)
                )
                with lock_ctx:
                    self._cleanup_stale_tmp()
                    disk = self._read_unlocked()
                    for k, v in disk.items():
                        if k in merged or k in drop_set:
                            continue
                        if v.ndim != 1 or v.size == 0:
                            continue
                        if expected_dim is None:
                            expected_dim = int(v.shape[0])
                        elif int(v.shape[0]) != expected_dim:
                            continue
                        merged[k] = v
                    if merged:
                        self._write_unlocked(merged)
                        with contextlib.suppress(OSError):
                            st = self.store_path.stat()
                            self._cached_stat = (st.st_mtime_ns, st.st_size)
                            self._cached_data = dict(merged)
                    elif drop_set and self.store_path.exists():
                        with contextlib.suppress(OSError):
                            self.store_path.unlink()
                        self._cached_stat = None
                        self._cached_data = {}
            except (OSError, file_lock.CouldNotLock, ValueError) as exc:
                logger.warning(
                    "vector store flush skipped (%s); entries remain in-memory",
                    exc,
                )
        return merged

    def _cleanup_stale_tmp(self) -> None:
        """Remove leftover temp files. Caller MUST hold the cross-process lock."""
        try:
            parent = self.store_path.parent
            if not parent.exists():
                return
            for tmp in parent.glob(f"{self.store_path.name}.*.tmp"):
                with contextlib.suppress(OSError):
                    tmp.unlink()
        except OSError:
            pass

    def _read_unlocked(self) -> dict[str, np.ndarray]:
        try:
            if not self.store_path.exists():
                return {}
        except OSError:
            return {}
        try:
            with np.load(self.store_path, allow_pickle=False) as npz:
                meta_arr = npz["metadata"]
                meta_str = meta_arr.item() if meta_arr.ndim == 0 else str(meta_arr[0])
                meta = json.loads(meta_str)
                if meta.get("model_id") != self.model_id:
                    logger.info(
                        "vector store model_id mismatch (stored=%s, current=%s); treating as cold",
                        meta.get("model_id"),
                        self.model_id,
                    )
                    return {}
                keys_arr = npz["keys"]
                vectors = npz["vectors"]
                if keys_arr.ndim != 1 or vectors.ndim != 2:
                    logger.warning(
                        "vector store invalid array dims: keys=%dD, vectors=%dD; ignoring",
                        keys_arr.ndim,
                        vectors.ndim,
                    )
                    return {}
                keys = [str(k) for k in keys_arr.tolist()]
                if len(keys) != vectors.shape[0]:
                    logger.warning(
                        "vector store shape mismatch: %d keys vs %d vectors; ignoring",
                        len(keys),
                        vectors.shape[0],
                    )
                    return {}
                return {
                    k: np.asarray(v, dtype=np.float32) for k, v in zip(keys, vectors, strict=True)
                }
        except (KeyError, ValueError, IndexError, OSError, json.JSONDecodeError) as exc:
            logger.warning("vector store load failed (%s); starting cold", exc)
            return {}

    def _write_unlocked(self, data: Mapping[str, np.ndarray]) -> None:
        keys = list(data.keys())
        if not keys:
            return
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        token = f"{os.getpid()}.{os.urandom(4).hex()}"
        tmp_path = self.store_path.with_name(f"{self.store_path.name}.{token}.tmp")
        try:
            vectors = np.stack([np.asarray(data[k], dtype=np.float32) for k in keys]).astype(
                np.float32
            )
            metadata = np.array(
                json.dumps({"model_id": self.model_id, "version": self.version, "count": len(keys)})
            )
            longest_key = max(len(k) for k in keys)
            max_key_len = max(16, longest_key)
            keys_arr = np.array(keys, dtype=f"<U{max_key_len}")
            with tmp_path.open("wb") as fh:
                np.savez(fh, metadata=metadata, keys=keys_arr, vectors=vectors)
            tmp_path.replace(self.store_path)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
