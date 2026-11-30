"""Persistent cross-process cache for AI triage results.

``vibe route`` is a CLI — every invocation is a new process, so in-process
caches never survive long enough to help. This module persists triage results
in ``.vibe/triage_cache.json`` so repeat and near-duplicate queries skip the
LLM call entirely, and stale entries serve as a last-good fallback when the
LLM fails.

Privacy & concurrency contract:
- No raw query text or raw query tokens are persisted: keys are SHA-256 hashes
  of canonically normalized & redacted queries, and L2 similarity fingerprints
  are truncated SHA-256 hashes of lexical tokens.
- Non-blocking advisory cross-process lock, atomic per-PID temp+rename writes,
  and fail-open semantics — corruption, lock contention, or any IO error
  silently degrades to "no cache" and never breaks the routing main flow.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vibesop.core.observability.task_id import normalize_query
from vibesop.core.routing.lexical_recall import lexical_tokens
from vibesop.utils.redaction import redact_sensitive

logger = logging.getLogger(__name__)

MAX_ENTRIES = 1000
_HASH_LENGTH = 16
_TOKEN_HASH_LENGTH = 12

#: Minimum number of unique lexical tokens required before L2 similarity lookup
#: is permitted (prevents short 1-2 word queries from colliding).
MIN_SIMILAR_TOKENS = 3

#: Minimum Jaccard similarity over hashed lexical tokens for an L2 positive hit.
SIMILARITY_THRESHOLD = 0.80

__all__ = [
    "MAX_ENTRIES",
    "MIN_SIMILAR_TOKENS",
    "SIMILARITY_THRESHOLD",
    "TriageCache",
    "TriageCacheStats",
]


@dataclass
class TriageCacheStats:
    """In-process telemetry for ``TriageCache`` lookups."""

    exact_hits: int = 0
    similar_hits: int = 0
    negative_hits: int = 0
    stale_hits: int = 0
    misses: int = 0

    @property
    def total_requests(self) -> int:
        return (
            self.exact_hits + self.similar_hits + self.negative_hits + self.stale_hits + self.misses
        )

    @property
    def hit_rate(self) -> float:
        total = self.total_requests
        if total == 0:
            return 0.0
        return (self.exact_hits + self.similar_hits + self.negative_hits) / total

    def to_dict(self) -> dict[str, Any]:
        return {
            "exact_hits": self.exact_hits,
            "similar_hits": self.similar_hits,
            "negative_hits": self.negative_hits,
            "stale_hits": self.stale_hits,
            "misses": self.misses,
            "total_requests": self.total_requests,
            "hit_rate": round(self.hit_rate, 4),
        }


class TriageCache:
    """File-backed cross-process cache of triage results with L1 exact + L2 token-hash similarity."""

    # Entries missing this version (or carrying a different one) were written
    # under older semantics and must not surface as fresh hits or last-good
    # fallbacks.
    # v3: structured-only triage + negative caching + selected_candidate_hash
    # v4: canonical NFKC/punctuation query normalization + privacy-preserving
    #     hashed token fingerprints for L2 similarity hits.
    SCHEMA_VERSION = 4

    # No-match entries (skill_id None) amortize repeat LLM calls for the
    # chat/QA traffic that dominates hook queries, but stale negatives are
    # cheap to re-derive — cap them well below the positive TTL.
    NEGATIVE_TTL_HOURS = 6.0

    def __init__(self, storage_dir: str | Path = ".vibe") -> None:
        self.cache_path = Path(storage_dir) / "triage_cache.json"
        self.lock_path = Path(storage_dir) / "triage_cache.lock"
        self._stats = TriageCacheStats()

    @property
    def stats(self) -> TriageCacheStats:
        """Observable hit/miss counters for this cache instance."""
        return self._stats

    def get_stats(self) -> dict[str, Any]:
        """Return cache statistics as a JSON-friendly dict."""
        return self._stats.to_dict()

    @staticmethod
    def normalize_for_key(query: str) -> str:
        """Canonical redaction + NFKC/XML/casefold/punctuation normalization."""
        redacted = redact_sensitive(query)
        normalized = normalize_query(redacted)
        if normalized:
            return normalized
        return " ".join(redacted.split()).lower()

    @classmethod
    def key_for(cls, query: str) -> str:
        """Hash the canonically normalized query."""
        normalized = cls.normalize_for_key(query)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    @classmethod
    def token_fingerprints(cls, query: str) -> list[str]:
        """Privacy-preserving sorted token hashes for L2 Jaccard similarity.

        Raw lexical tokens are never written to disk; only truncated SHA-256
        digests are stored.
        """
        normalized = cls.normalize_for_key(query)
        if not normalized:
            return []
        tokens = lexical_tokens(normalized)
        if not tokens:
            return []
        return sorted(
            {hashlib.sha256(tok.encode("utf-8")).hexdigest()[:_TOKEN_HASH_LENGTH] for tok in tokens}
        )

    @staticmethod
    def candidates_hash(candidates: list[dict[str, Any]]) -> str:
        """Fingerprint routing-relevant metadata, independent of list order.

        Skills retaining an ID may change intent or applicability. Incidental
        usage stats do not invalidate decisions; source and governance do.
        Schema version separates pre-hybrid decisions from the current policy.
        """
        fields = (
            "id",
            "name",
            "description",
            "intent",
            "triggers",
            "keywords",
            "scenarios",
            "scope",
            "enabled",
            "lifecycle",
            "management_only",
            "disable_model_invocation",
            "source_file",
            "routing_requires_any",
        )
        rows = [{key: c.get(key) for key in fields} for c in candidates]
        rows.sort(key=lambda row: json.dumps(row, sort_keys=True, default=str))
        payload = json.dumps(rows, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:_HASH_LENGTH]

    def lookup(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        ttl_hours: float,
        *,
        allow_similar: bool = True,
        similarity_threshold: float = SIMILARITY_THRESHOLD,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Look up ``query``; returns ``(fresh_entry, stale_entry)``.

        1. L1 exact lookup on the canonically normalized query hash. A fresh
           entry (within TTL and matching ``candidates_hash``) is returned in
           the first slot; an expired or candidate-mismatched entry is returned
           in the second slot as a last-good fallback.
        2. L2 similarity lookup (when L1 missed and ``allow_similar=True``):
           matches fresh positive entries for the exact same candidate pool
           whose hashed lexical token set clears ``similarity_threshold`` with
           at least ``MIN_SIMILAR_TOKENS`` overlapping tokens.

        Any failure (contention, corruption, IO) yields ``(None, None)``.
        """
        try:
            from vibesop.utils.file_lock import cross_process_lock

            with cross_process_lock(self.lock_path, blocking=False):
                data = self._read()
            if not data:
                self._stats.misses += 1
                return None, None
            key = self.key_for(query)
            now = time.time()
            cand_hash = self.candidates_hash(candidates)
            entry = data.get(key)
            if isinstance(entry, dict):
                if entry.get("v") != self.SCHEMA_VERSION:
                    # Self-heal: evict the incompatible entry instead of letting
                    # it squat in the file forever (it can never hit again).
                    # Re-read under the lock so pop+write is atomic against a
                    # concurrent store (the read above already released it);
                    # contention just skips the eviction.
                    with cross_process_lock(self.lock_path, blocking=False):
                        data = self._read()
                        if data and data.get(key, {}).get("v") != self.SCHEMA_VERSION:
                            data.pop(key, None)
                            self._write(data)
                    self._stats.misses += 1
                    return None, None
                age_seconds = now - float(entry.get("ts", 0))
                effective_ttl = (
                    min(ttl_hours, self.NEGATIVE_TTL_HOURS)
                    if not entry.get("skill_id")
                    else ttl_hours
                )
                fresh = entry.get("candidates_hash") == cand_hash and age_seconds <= (
                    effective_ttl * 3600
                )
                if fresh:
                    if entry.get("skill_id"):
                        self._stats.exact_hits += 1
                    else:
                        self._stats.negative_hits += 1
                    return entry, None
                self._stats.stale_hits += 1
                return None, entry

            if allow_similar:
                similar = self._lookup_similar(
                    query=query,
                    data=data,
                    cand_hash=cand_hash,
                    now=now,
                    ttl_hours=ttl_hours,
                    similarity_threshold=similarity_threshold,
                )
                if similar is not None:
                    self._stats.similar_hits += 1
                    return similar, None

            self._stats.misses += 1
            return None, None
        except Exception as e:  # cache must never break routing
            logger.debug("Triage cache lookup unavailable: %s", e)
            self._stats.misses += 1
            return None, None

    def _lookup_similar(
        self,
        *,
        query: str,
        data: dict[str, Any],
        cand_hash: str,
        now: float,
        ttl_hours: float,
        similarity_threshold: float,
    ) -> dict[str, Any] | None:
        """L2 privacy-preserving Jaccard similarity lookup over hashed lexical tokens."""
        query_hashes = set(self.token_fingerprints(query))
        if len(query_hashes) < MIN_SIMILAR_TOKENS:
            return None

        ttl_seconds = ttl_hours * 3600
        best_entry: dict[str, Any] | None = None
        best_sim = 0.0

        for entry in data.values():
            if not isinstance(entry, dict):
                continue
            if entry.get("v") != self.SCHEMA_VERSION:
                continue
            # Never approximate-match negative entries (a new slightly different
            # query could legitimately need a skill).
            if not entry.get("skill_id"):
                continue
            if entry.get("candidates_hash") != cand_hash:
                continue
            if now - float(entry.get("ts", 0)) > ttl_seconds:
                continue
            stored_hashes = entry.get("token_hashes")
            if not isinstance(stored_hashes, list) or len(stored_hashes) < MIN_SIMILAR_TOKENS:
                continue
            stored_set = set(stored_hashes)
            overlap = len(query_hashes & stored_set)
            if overlap < MIN_SIMILAR_TOKENS:
                continue
            union = len(query_hashes | stored_set)
            if union == 0:
                continue
            sim = overlap / union
            if sim >= similarity_threshold and sim > best_sim:
                best_sim = sim
                best_entry = entry

        if best_entry is None:
            return None
        hit = dict(best_entry)
        hit["_cache_match"] = "similar"
        hit["_cache_similarity"] = round(best_sim, 3)
        return hit

    def store(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        route: dict[str, Any],
    ) -> None:
        """Persist a triage result; evicts oldest entries past MAX_ENTRIES."""
        try:
            from vibesop.utils.file_lock import cross_process_lock

            with cross_process_lock(self.lock_path, blocking=False):
                data = self._read() or {}
                entry: dict[str, Any] = {
                    "v": self.SCHEMA_VERSION,
                    "skill_id": route["skill_id"],
                    "confidence": route["confidence"],
                    "source": route.get("source", ""),
                    "description": route.get("description", ""),
                    "candidates_hash": self.candidates_hash(candidates),
                    "selected_candidate_hash": self.candidates_hash(
                        [
                            c
                            for c in candidates
                            if str(c.get("id", "")).lower() == str(route["skill_id"]).lower()
                        ]
                    ),
                    "ts": time.time(),
                }
                if route.get("skill_id"):
                    fps = self.token_fingerprints(query)
                    if len(fps) >= MIN_SIMILAR_TOKENS:
                        entry["token_hashes"] = fps
                data[self.key_for(query)] = entry
                if len(data) > MAX_ENTRIES:
                    oldest = sorted(
                        data.items(),
                        key=lambda kv: float(kv[1].get("ts", 0)),
                    )[: len(data) - MAX_ENTRIES]
                    for key, _ in oldest:
                        data.pop(key, None)
                self._write(data)
        except Exception as e:  # cache must never break routing
            logger.debug("Triage cache store unavailable: %s", e)

    def _read(self) -> dict[str, Any] | None:
        """Read cache state; corrupt/missing state returns None (self-heals
        on the next ``_write``)."""
        self._cleanup_stale_tmp()
        if not self.cache_path.exists():
            return None
        try:
            with self.cache_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return None
        return data if isinstance(data, dict) else None

    def _cleanup_stale_tmp(self) -> None:
        """Remove ``triage_cache.<pid>.tmp`` leftovers from crashed writers."""
        for tmp in self.cache_path.parent.glob(f"{self.cache_path.stem}.*.tmp"):
            with contextlib.suppress(OSError):
                tmp.unlink()

    def _write(self, data: dict[str, Any]) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        # Per-process tmp name: two processes writing concurrently must not
        # interleave on a shared tmp file.
        tmp_path = self.cache_path.with_suffix(f".{os.getpid()}.tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        tmp_path.replace(self.cache_path)
