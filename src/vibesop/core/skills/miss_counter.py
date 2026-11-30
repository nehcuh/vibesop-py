"""Always-on, hash-only missed-query counter (P1: data foundation).

The single-route path historically wrote nothing when no skill matched, so the
product had no signal about *what users ask for that VibeSOP cannot route*.
``AnalyticsStore`` is opt-in (F-06) and stores redacted text; this counter is
the always-on complement: it persists only a **salted hash** of the query plus
a count and first/last timestamps — never the raw text — so it needs no
opt-in. The salt (``.vibe/miss_salt``, mode 0o600) makes the hashes
irreversible without local access, and the query still passes through
``redact_sensitive`` *before* hashing so a pasted secret cannot be recovered
by dictionary-attacking the hash.

Data file: ``<project_root>/.vibe/miss_counter.json`` — a JSON object mapping
hash -> entry (not JSONL, so counts can be updated in place)::

    {"<hash16>": {"n": 3, "first": "<iso>", "last": "<iso>"}}

Writes are atomic (``vibesop.utils.atomic_writer.write_text``) and every
operation is fault-tolerant: telemetry must never break routing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from vibesop.utils.atomic_writer import write_text
from vibesop.utils.redaction import redact_sensitive

logger = logging.getLogger(__name__)

_HASH_LENGTH = 16


def normalize_miss_query(query: str) -> str:
    """Canonical whitespace-collapsed lowercase key shared by MissCounter and MissedQueryTracker."""
    return " ".join(query.split()).lower()


@dataclass
class MissedHashCluster:
    """A frequently-missed query cluster, identified by hash only (no raw text).

    Consumed by the P2 missed-query loop (clustering + suggestions).
    """

    hash: str
    count: int
    first: str  # ISO timestamp of first occurrence
    last: str  # ISO timestamp of most recent occurrence


class MissCounter:
    """Counts no-match/fallback routing misses, keyed by salted query hash."""

    def __init__(self, project_root: str | Path) -> None:
        self._vibe_dir = Path(project_root) / ".vibe"
        self._data_path = self._vibe_dir / "miss_counter.json"
        self._salt_path = self._vibe_dir / "miss_salt"
        self._salt: str | None = None

    def record(self, query: str) -> None:
        """Increment the counter for *query* (normalized → redacted → hashed).

        Normalization (strip, collapse whitespace, lowercase) makes
        cosmetically-different queries share one counter. Fault-tolerant: any
        failure is logged and swallowed so routing is never affected.

        Concurrency: not safe for concurrent writers (read-modify-write has no
        file lock — worst case is a lost increment, never corruption, since
        writes go through ``atomic_writer``). Acceptable for a single-user CLI;
        the loop tick lock already serializes loop-driven routes.
        """
        try:
            normalized = normalize_miss_query(query)
            if not normalized:
                return
            digest = self._hash(normalized)
            data = self._load()
            now = datetime.now(UTC).isoformat()
            entry = data.get(digest)
            if entry is None:
                data[digest] = {"n": 1, "first": now, "last": now}
            else:
                entry["n"] = int(entry.get("n", 0)) + 1
                entry["last"] = now
            write_text(self._data_path, json.dumps(data, ensure_ascii=False, indent=2))
        except Exception as e:  # telemetry must never break routing
            logger.debug("Failed to record missed query: %s", e)

    def count_for(self, query: str) -> MissedHashCluster | None:
        """Return the counter entry for *query* (normalized), or None if unseen.

        Read-only companion to ``record`` used by the P2 live suggestion path
        to check whether the query being routed right now is a repeat miss.
        """
        normalized = normalize_miss_query(query)
        if not normalized:
            return None
        digest = self._hash(normalized)
        entry = self._load().get(digest)
        if entry is None:
            return None
        try:
            count = int(entry.get("n", 0))
        except (TypeError, ValueError):
            return None
        return MissedHashCluster(
            hash=digest,
            count=count,
            first=str(entry.get("first", "")),
            last=str(entry.get("last", "")),
        )

    def frequent(self, min_count: int = 3) -> list[MissedHashCluster]:
        """Return clusters whose count reached *min_count*, most frequent first."""
        clusters: list[MissedHashCluster] = []
        for digest, entry in self._load().items():
            try:
                count = int(entry.get("n", 0))
            except (TypeError, ValueError):
                continue
            if count < min_count:
                continue
            clusters.append(
                MissedHashCluster(
                    hash=digest,
                    count=count,
                    first=str(entry.get("first", "")),
                    last=str(entry.get("last", "")),
                )
            )
        clusters.sort(key=lambda c: c.count, reverse=True)
        return clusters

    def clear(self) -> None:
        """Delete the counter data file (the salt is kept). Used by data purge."""
        try:
            self._data_path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Failed to clear miss counter: %s", e)

    def decay_frequent(
        self,
        min_count: int = 3,
        *,
        hashes: set[str] | None = None,
    ) -> list[MissedHashCluster]:
        """Halve counts for clusters at or above *min_count*, persist, return
        the decayed clusters.

        Used by ``vibe instinct feedback-collect`` instead of ``clear()`` so
        the feedback loop doesn't erase its own signal after the first tick
        (plan v2 §4 — kimi/pi MUST-FIX D). Each decay leaves the residual
        count in place so a persistent miss still surfaces next tick.

        Args:
            min_count: Clusters with count below this are left untouched.
            hashes: Filter restricting which clusters get decayed.
                Three distinct behaviours (deep-diagnosis-2026-07-24 P1-7 —
                a previous version conflated these and made the API a trap):

                * ``None``       → decay EVERY cluster at or above ``min_count``
                                   (legacy / global-decay behaviour).
                * ``set()``      → decay NOTHING (filter is empty).
                * ``{"<hash>"}`` → decay ONLY those clusters whose digest is
                                   in the set (and that meet ``min_count``).

                Pass the set of hashes the caller actually acted on so
                unrelated clusters keep their full count (pi Phase D P2-D).
                If you want "decay everything I touched or didn't touch",
                pass None; if you have nothing to decay, pass an empty set
                (or skip the call entirely — both are no-ops on the data
                file, but ``set()`` still pays the load+write cost).

        Returns:
            The list of clusters that were decayed this call (pre-decay
            counts), so the caller can correlate with which instincts it
            penalised.
        """
        try:
            data = self._load()
            decayed: list[MissedHashCluster] = []
            for digest, entry in data.items():
                if hashes is not None and digest not in hashes:
                    continue
                try:
                    count = int(entry.get("n", 0))
                except (TypeError, ValueError):
                    continue
                if count < min_count:
                    continue
                decayed.append(
                    MissedHashCluster(
                        hash=digest,
                        count=count,
                        first=str(entry.get("first", "")),
                        last=str(entry.get("last", "")),
                    )
                )
                entry["n"] = count // 2
            write_text(self._data_path, json.dumps(data, ensure_ascii=False, indent=2))
            return decayed
        except Exception as e:  # telemetry must never break routing
            logger.debug("Failed to decay miss counter: %s", e)
            return []

    def hash_for(self, query: str) -> str:
        """Public wrapper over ``_hash`` for callers that need to match
        patterns against frequent misses (e.g. ``feedback-collect`` matching
        instinct patterns to ``frequent()`` hashes).

        Idempotent normalization (strip + collapse whitespace + lowercase)
        is applied to match what ``record()`` does internally — without this,
        a caller passing an instinct's raw ``pattern`` (possibly mixed-case,
        original whitespace) would get a different digest than the one
        ``record()`` stored for the same query, and the lookup would silently
        miss every time (Phase D P0 bug surfaced 2026-07-24 by deep-diagnosis
        agent).

        Privacy: the salt is mode 0o600 local-only; calling this with raw
        user input is safe (it gets hashed before any storage) but
        redaction works best on normalised text.
        """
        normalized = " ".join(query.split()).lower()
        return self._hash(normalized)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _hash(self, normalized_query: str) -> str:
        """sha256(salt + redacted_query)[:16] — irreversible without the salt."""
        redacted = redact_sensitive(normalized_query)
        payload = (self._get_salt() + redacted).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()[:_HASH_LENGTH]

    def _get_salt(self) -> str:
        """Read the per-install salt, generating it (mode 0o600) on first use."""
        if self._salt:
            return self._salt
        try:
            existing = self._salt_path.read_text(encoding="utf-8").strip()
        except OSError:
            existing = ""
        if existing:
            self._salt = existing
            return existing
        salt = secrets.token_hex(16)
        self._vibe_dir.mkdir(parents=True, exist_ok=True)
        # os.open with an explicit mode: no pathlib equivalent creates the file
        # with restrictive permissions atomically.
        fd = os.open(self._salt_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(salt)
        self._salt = salt
        return salt

    def _load(self) -> dict[str, dict[str, Any]]:
        """Load the counter file; tolerate absence or corruption as empty."""
        try:
            data: Any = json.loads(self._data_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): v for k, v in data.items() if isinstance(v, dict)}


__all__ = ["MissCounter", "MissedHashCluster"]
