"""Persistent cross-process cache for AI triage results.

``vibe route`` is a CLI — every invocation is a new process, so in-process
caches never survive long enough to help. This module persists triage results
in ``.vibe/triage_cache.json`` so repeat and near-duplicate queries skip the
LLM call entirely, and stale entries serve as a last-good fallback when the
LLM fails.

Privacy & concurrency contract:
- No raw query text or raw query tokens are persisted: keys are SHA-256 hashes
  of canonically normalized & redacted queries, and L2 similarity fingerprints
  are HMAC-SHA256 digests keyed with a per-project ``0o600`` local salt
  (``.vibe/triage_cache.salt``, same privacy model as ``MissCounter``).
- Non-blocking advisory cross-process lock, atomic per-PID temp+rename writes,
  and fail-open semantics — corruption, lock contention, or any IO error
  silently degrades to "no cache" and never breaks the routing main flow.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from vibesop.core.embedding_loader import DEFAULT_EMBEDDING_MODEL, encode_texts
from vibesop.core.matching.similarity import cosine_similarity_vectors
from vibesop.core.observability.task_id import normalize_query
from vibesop.core.routing.intent_constraints import _NEGATED
from vibesop.core.routing.lexical_recall import lexical_tokens
from vibesop.core.vector_store import LocalVectorStore
from vibesop.utils.redaction import redact_sensitive

logger = logging.getLogger(__name__)

MAX_ENTRIES = 1000
_HASH_LENGTH = 16
_TOKEN_HASH_LENGTH = 12

#: Minimum number of unique lexical tokens required before L2 similarity lookup
#: is permitted (prevents short 1-2 word queries from colliding).
MIN_SIMILAR_TOKENS = 3

#: Minimum Jaccard similarity over salted token fingerprints for an L2a positive hit.
SIMILARITY_THRESHOLD = 0.80

#: Minimum cosine similarity over query embeddings for an L2b semantic cache hit
#: (requires optional ``[semantic]`` backend; fail-open when absent).
SEMANTIC_SIMILARITY_THRESHOLD = 0.88

_XML_WRAPPER_RE = re.compile(
    r"^\s*<[a-zA-Z_][\w\-]*(?:\s[^>]*)?>(.*?)</[a-zA-Z_][\w\-]*>\s*$",
    re.DOTALL,
)
_REDACTED_TOKEN_RE = re.compile(r"\bredacted_[a-z0-9_]+\b")

__all__ = [
    "MAX_ENTRIES",
    "MIN_SIMILAR_TOKENS",
    "SEMANTIC_SIMILARITY_THRESHOLD",
    "SIMILARITY_THRESHOLD",
    "TriageCache",
    "TriageCacheStats",
]


@dataclass
class TriageCacheStats:
    """In-process telemetry for ``TriageCache`` lookups."""

    exact_hits: int = 0
    similar_hits: int = 0
    semantic_hits: int = 0
    negative_hits: int = 0
    stale_hits: int = 0
    misses: int = 0

    @property
    def total_requests(self) -> int:
        return (
            self.exact_hits
            + self.similar_hits
            + self.semantic_hits
            + self.negative_hits
            + self.stale_hits
            + self.misses
        )

    @property
    def hit_rate(self) -> float:
        total = self.total_requests
        if total == 0:
            return 0.0
        return (
            self.exact_hits + self.similar_hits + self.semantic_hits + self.negative_hits
        ) / total

    def to_dict(self) -> dict[str, Any]:
        return {
            "exact_hits": self.exact_hits,
            "similar_hits": self.similar_hits,
            "semantic_hits": self.semantic_hits,
            "negative_hits": self.negative_hits,
            "stale_hits": self.stale_hits,
            "misses": self.misses,
            "total_requests": self.total_requests,
            "hit_rate": round(self.hit_rate, 4),
        }


class TriageCache:
    """File-backed cross-process cache of triage results with L1 exact + L2 salted token-similarity."""

    # Entries missing this version (or carrying a different one) were written
    # under older semantics and must not surface as fresh hits or last-good
    # fallbacks.
    # v3: structured-only triage + negative caching + selected_candidate_hash
    # v4: canonical NFKC/punctuation query normalization + unsalted token hashes
    # v5: per-project salted HMAC token fingerprints + negation polarity gate
    SCHEMA_VERSION = 5

    # No-match entries (skill_id None) amortize repeat LLM calls for the
    # chat/QA traffic that dominates hook queries, but stale negatives are
    # cheap to re-derive — cap them well below the positive TTL.
    NEGATIVE_TTL_HOURS = 6.0

    def __init__(
        self,
        storage_dir: str | Path = ".vibe",
        *,
        semantic_enabled: bool = True,
        semantic_similarity_threshold: float = SEMANTIC_SIMILARITY_THRESHOLD,
    ) -> None:
        self.cache_path = Path(storage_dir) / "triage_cache.json"
        self.lock_path = Path(storage_dir) / "triage_cache.lock"
        self.salt_path = Path(storage_dir) / "triage_cache.salt"
        self.embeddings_path = Path(storage_dir) / "triage_embeddings.npz"
        self._vector_store = LocalVectorStore(
            self.embeddings_path,
            model_id=DEFAULT_EMBEDDING_MODEL,
            blocking=False,
        )
        self.semantic_enabled = semantic_enabled
        self.semantic_similarity_threshold = semantic_similarity_threshold
        self._salt: bytes | None = None
        self._stats = TriageCacheStats()

    @property
    def stats(self) -> TriageCacheStats:
        """Observable hit/miss counters for this cache instance."""
        return self._stats

    def get_stats(self) -> dict[str, Any]:
        """Return cache statistics as a JSON-friendly dict."""
        return self._stats.to_dict()

    def _get_salt(self) -> bytes:
        """Load or atomically create a per-project 0o600 salt for HMAC token fingerprints."""
        if self._salt is not None:
            return self._salt
        try:
            if self.salt_path.exists():
                raw = self.salt_path.read_text(encoding="utf-8").strip()
                if raw:
                    self._salt = raw.encode("utf-8")
                    return self._salt
            self.salt_path.parent.mkdir(parents=True, exist_ok=True)
            generated = secrets.token_hex(32)
            # Atomic publish via 0o600 per-PID temp file + hard link so a
            # concurrent reader can never observe an empty/partial salt file.
            tmp_salt = self.salt_path.with_suffix(f".{os.getpid()}.tmp")
            fd = os.open(tmp_salt, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, generated.encode("utf-8"))
            finally:
                os.close(fd)
            try:
                os.link(tmp_salt, self.salt_path)
                self._salt = generated.encode("utf-8")
            except FileExistsError:
                raw = self.salt_path.read_text(encoding="utf-8").strip()
                self._salt = raw.encode("utf-8") if raw else secrets.token_bytes(16)
            finally:
                with contextlib.suppress(OSError):
                    tmp_salt.unlink()
            return self._salt
        except OSError:
            # Fail-open fallback when storage_dir is read-only: ephemeral random salt.
            self._salt = secrets.token_bytes(16)
            return self._salt

    @staticmethod
    def _strip_xml_wrapper(query: str) -> str:
        match = _XML_WRAPPER_RE.match(query)
        return match.group(1) if match else query

    @classmethod
    def normalize_for_key(cls, query: str) -> str:
        """Strip outer XML wrapper, redact secrets, then apply canonical normalization."""
        unwrapped = cls._strip_xml_wrapper(query)
        redacted = redact_sensitive(unwrapped)
        normalized = normalize_query(redacted)
        if normalized:
            return normalized
        return " ".join(redacted.split()).lower()

    @classmethod
    def key_for(cls, query: str) -> str:
        """Hash the canonically normalized query."""
        normalized = cls.normalize_for_key(query)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    @staticmethod
    def _has_negation(query: str) -> bool:
        return bool(_NEGATED.search(query))

    def token_fingerprints(self, query: str) -> list[str]:
        """Privacy-preserving salted HMAC token digests for L2 Jaccard similarity.

        Raw lexical tokens are never written to disk; digests are keyed with a
        per-project 0o600 salt to defeat offline dictionary inversion, and
        redaction placeholders (``redacted_*``) are excluded so they cannot
        inflate similarity across unrelated redacted queries.
        """
        normalized = self.normalize_for_key(query)
        if not normalized:
            return []
        tokens = [t for t in lexical_tokens(normalized) if not t.startswith("redacted_")]
        if not tokens:
            return []
        salt = self._get_salt()
        return sorted(
            {
                hmac.new(salt, tok.encode("utf-8"), hashlib.sha256).hexdigest()[:_TOKEN_HASH_LENGTH]
                for tok in tokens
            }
        )

    @staticmethod
    def candidates_hash(candidates: list[dict[str, Any]]) -> str:
        """Fingerprint routing-relevant metadata, independent of list order."""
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
        semantic_similarity_threshold: float | None = None,
        record_miss: bool = True,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Look up ``query``; returns ``(fresh_entry, stale_entry)``.

        1. L1 exact lookup on the canonically normalized query hash.
        2. L2a lexical similarity lookup (when L1 missed and ``allow_similar=True``):
           matches fresh positive entries for the exact same candidate pool and
           negation polarity whose salted token set clears
           ``similarity_threshold`` with at least ``MIN_SIMILAR_TOKENS``
           overlapping tokens, breaking ties by newest timestamp.
        3. L2b optional semantic embedding lookup (when L2a missed,
           ``allow_similar=True``, ``self.semantic_enabled=True``, and a
           ``[semantic]`` backend is installed): matches fresh positive
           non-negated entries for the exact same candidate pool whose cosine
           similarity clears ``semantic_similarity_threshold``.
        """
        try:
            from vibesop.utils.file_lock import cross_process_lock

            with cross_process_lock(self.lock_path, blocking=False):
                data = self._read()
            if not data:
                if record_miss:
                    self._stats.misses += 1
                return None, None
            key = self.key_for(query)
            now = time.time()
            cand_hash = self.candidates_hash(candidates)
            entry = data.get(key)
            if isinstance(entry, dict):
                if entry.get("v") != self.SCHEMA_VERSION:
                    with cross_process_lock(self.lock_path, blocking=False):
                        data = self._read()
                        if data and data.get(key, {}).get("v") != self.SCHEMA_VERSION:
                            data.pop(key, None)
                            self._write(data)
                    if record_miss:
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

                if self.semantic_enabled:
                    sem_threshold = (
                        self.semantic_similarity_threshold
                        if semantic_similarity_threshold is None
                        else semantic_similarity_threshold
                    )
                    semantic = self._lookup_semantic(
                        query=query,
                        data=data,
                        cand_hash=cand_hash,
                        now=now,
                        ttl_hours=ttl_hours,
                        similarity_threshold=sem_threshold,
                    )
                    if semantic is not None:
                        self._stats.semantic_hits += 1
                        return semantic, None

            if record_miss:
                self._stats.misses += 1
            return None, None
        except Exception as e:  # cache must never break routing
            logger.debug("Triage cache lookup unavailable: %s", e)
            if record_miss:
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
        """L2 privacy-preserving Jaccard similarity lookup over salted lexical tokens."""
        # Skip L2 similarity whenever negation is present (exact L1 only — Review 2 nit).
        if self._has_negation(query):
            return None
        query_hashes = set(self.token_fingerprints(query))
        if len(query_hashes) < MIN_SIMILAR_TOKENS:
            return None

        ttl_seconds = ttl_hours * 3600
        best_entry: dict[str, Any] | None = None
        best_key: tuple[float, float] = (0.0, 0.0)

        for entry in data.values():
            if not isinstance(entry, dict):
                continue
            if entry.get("v") != self.SCHEMA_VERSION:
                continue
            if not entry.get("skill_id"):
                continue
            if entry.get("candidates_hash") != cand_hash:
                continue
            if bool(entry.get("negated", False)):
                continue
            ts = float(entry.get("ts", 0))
            if now - ts > ttl_seconds:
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
            cand_key = (sim, ts)
            if sim >= similarity_threshold and cand_key > best_key:
                best_key = cand_key
                best_entry = entry

        if best_entry is None:
            return None
        hit = dict(best_entry)
        hit["_cache_match"] = "similar"
        hit["_cache_similarity"] = round(best_key[0], 3)
        return hit

    @classmethod
    def _semantic_query_text(cls, query: str) -> str | None:
        """Return cleaned text eligible for L2b semantic embedding, or ``None``.

        Strips ``redacted_*`` placeholders so secret/path-dominated queries
        cannot collide on redaction tokens, and requires at least
        ``MIN_SIMILAR_TOKENS`` meaningful lexical tokens so short 1-2 word
        queries (``"ok"``, ``"fix"``, ``"帮我"``) never false-hit.
        """
        normalized = cls.normalize_for_key(query)
        if not normalized:
            return None
        tokens = [t for t in lexical_tokens(normalized) if not t.startswith("redacted_")]
        if len(tokens) < MIN_SIMILAR_TOKENS:
            return None
        cleaned = " ".join(_REDACTED_TOKEN_RE.sub(" ", normalized).split())
        return cleaned or None

    def _lookup_semantic(
        self,
        *,
        query: str,
        data: dict[str, Any],
        cand_hash: str,
        now: float,
        ttl_hours: float,
        similarity_threshold: float,
    ) -> dict[str, Any] | None:
        """L2b optional embedding-backed semantic lookup (fail-open, zero raw text on disk)."""
        if self._has_negation(query):
            return None
        if not self.embeddings_path.exists():
            return None
        semantic_text = self._semantic_query_text(query)
        if not semantic_text:
            return None

        ttl_seconds = ttl_hours * 3600
        eligible: dict[str, tuple[dict[str, Any], float]] = {}
        for entry_key, entry in data.items():
            if not isinstance(entry, dict):
                continue
            if entry.get("v") != self.SCHEMA_VERSION:
                continue
            if not entry.get("skill_id"):
                continue
            if entry.get("candidates_hash") != cand_hash:
                continue
            if bool(entry.get("negated", False)):
                continue
            if entry.get("index_similar", True) is False:
                continue
            ts = float(entry.get("ts", 0))
            if now - ts > ttl_seconds:
                continue
            eligible[entry_key] = (entry, ts)

        if not eligible:
            return None

        stored_vectors = self._vector_store.load()
        candidates_with_vec = [
            (entry_key, eligible[entry_key][0], eligible[entry_key][1], stored_vectors[entry_key])
            for entry_key in eligible
            if entry_key in stored_vectors
        ]
        if not candidates_with_vec:
            return None

        encoded = encode_texts([semantic_text], model_name=DEFAULT_EMBEDDING_MODEL)
        if not encoded:
            return None
        query_arr = np.asarray(encoded[0], dtype=np.float32)

        best_entry: dict[str, Any] | None = None
        best_key: tuple[float, float] = (0.0, 0.0)
        for _entry_key, entry, ts, stored_vec in candidates_with_vec:
            if stored_vec.shape != query_arr.shape:
                continue
            sim = cosine_similarity_vectors(query_arr, stored_vec)
            cand_key = (sim, ts)
            if sim >= similarity_threshold and cand_key > best_key:
                best_key = cand_key
                best_entry = entry

        if best_entry is None:
            return None
        hit = dict(best_entry)
        hit["_cache_match"] = "semantic"
        hit["_cache_similarity"] = round(best_key[0], 4)
        return hit

    def store(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        route: dict[str, Any],
        *,
        index_similar: bool = True,
    ) -> None:
        """Persist a triage result; evicts oldest entries past MAX_ENTRIES.

        Set ``index_similar=False`` for conversation-wrapped queries so prior
        turns never pollute L2 similarity or semantic lookups.
        """
        entry_key = self.key_for(query)
        is_negated = self._has_negation(query)
        evicted_keys: list[str] = []
        stored_ok = False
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
                    "negated": is_negated,
                    "index_similar": bool(index_similar),
                    "ts": time.time(),
                }
                if index_similar and route.get("skill_id") and not is_negated:
                    fps = self.token_fingerprints(query)
                    if len(fps) >= MIN_SIMILAR_TOKENS:
                        entry["token_hashes"] = fps
                data[entry_key] = entry
                if len(data) > MAX_ENTRIES:
                    oldest = sorted(
                        data.items(),
                        key=lambda kv: float(kv[1].get("ts", 0)),
                    )[: len(data) - MAX_ENTRIES]
                    for key, _ in oldest:
                        data.pop(key, None)
                        evicted_keys.append(key)
                self._write(data)
                stored_ok = True
        except Exception as e:  # cache must never break routing
            logger.debug("Triage cache store unavailable: %s", e)

        if not stored_ok:
            return

        # L2b semantic vector persistence runs outside triage_cache.lock so
        # optional embedding inference never blocks concurrent JSON cache IO.
        try:
            entry_eligible = bool(index_similar and route.get("skill_id") and not is_negated)
            semantic_text = self._semantic_query_text(query) if entry_eligible else None
            if self.semantic_enabled and semantic_text is not None:
                encoded = encode_texts([semantic_text], model_name=DEFAULT_EMBEDDING_MODEL)
                if encoded:
                    vec = np.asarray(encoded[0], dtype=np.float32)
                    self._vector_store.merge_and_save({entry_key: vec}, drop_keys=evicted_keys)
                    return
            # Only prune entry_key when the entry itself became ineligible (e.g.
            # overwritten with negative/negated/context-wrapped), NEVER merely
            # because this instance has semantic_enabled=False.
            drop_keys = list(evicted_keys)
            if not entry_eligible:
                drop_keys.append(entry_key)
            if drop_keys and self.embeddings_path.exists():
                self._vector_store.merge_and_save({}, drop_keys=drop_keys)
        except Exception as e:  # semantic index is strictly optional & fail-open
            logger.debug("Triage semantic cache store skipped: %s", e)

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
        tmp_path = self.cache_path.with_suffix(f".{os.getpid()}.tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        tmp_path.replace(self.cache_path)
