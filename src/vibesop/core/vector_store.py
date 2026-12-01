"""Canonical cross-process binary vector store (`.npz`) for local VibeSOP caches.

Consolidates persistent dense-vector storage behind one thread-safe,
cross-process locked, per-PID atomic ``.npz`` store used by
``EmbeddingCache`` (query embeddings) and new semantic caches.

Storage contract:
- Lock file follows the gate44 convention: ``<target>.lock``
  (``path.with_name(path.name + ".lock")``).
- Writes use per-PID + random temp files in the same directory and atomic
  ``Path.replace()``, cleaning up stale ``*.tmp`` leftovers on read.
- ``model_id`` is persisted in ``metadata``; a mismatch invalidates the cache
  cleanly (cold start) instead of mixing incompatible vector spaces.
- All disk IO is fail-open and never breaks routing or CLI execution.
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
    ) -> None:
        self.store_path = Path(store_path)
        self.model_id = model_id
        self.version = version
        self._lock = threading.Lock()

    @property
    def lock_path(self) -> Path:
        return self.store_path.with_name(self.store_path.name + ".lock")

    def load(self) -> dict[str, np.ndarray]:
        """Load all cached vectors matching ``model_id``; returns ``{}`` on miss/corrupt."""
        with self._lock:
            return self._read_unlocked()

    def merge_and_save(
        self,
        entries: Mapping[str, np.ndarray],
        *,
        drop_keys: Collection[str] = (),
    ) -> dict[str, np.ndarray]:
        """Atomically merge *entries* with on-disk state under a cross-process lock.

        Caller-supplied *entries* take precedence over older disk entries with the
        same key; other processes' keys are preserved unless listed in *drop_keys*.
        Returns the merged dict. Fail-open: IO/lock errors keep in-memory *entries*
        without raising.
        """
        if not entries and not drop_keys:
            return {}
        drop_set = set(drop_keys)
        merged: dict[str, np.ndarray] = {
            k: np.asarray(v, dtype=np.float32) for k, v in entries.items() if k not in drop_set
        }
        with self._lock:
            try:
                self.store_path.parent.mkdir(parents=True, exist_ok=True)
                with file_lock.cross_process_lock(self.lock_path):
                    disk = self._read_unlocked()
                    for k, v in disk.items():
                        if k not in merged and k not in drop_set:
                            merged[k] = v
                    if merged:
                        self._write_unlocked(merged)
                    elif drop_set and self.store_path.exists():
                        with contextlib.suppress(OSError):
                            self.store_path.unlink()
            except (OSError, file_lock.CouldNotLock) as exc:
                logger.warning(
                    "vector store flush skipped (%s); entries remain in-memory",
                    exc,
                )
        return merged

    def _cleanup_stale_tmp(self) -> None:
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
        self._cleanup_stale_tmp()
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
                keys = [str(k) for k in npz["keys"].tolist()]
                vectors = npz["vectors"]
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
        except (KeyError, ValueError, OSError, json.JSONDecodeError) as exc:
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
