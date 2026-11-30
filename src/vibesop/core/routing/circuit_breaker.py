"""Circuit breaker for AI Triage to enable graceful degradation.

Trips open when:
- Monthly budget is exhausted
- Consecutive failures exceed threshold
- Average latency over recent window exceeds threshold

When open, AI Triage fast-fails and falls through to the matcher pipeline.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from vibesop.utils.atomic_writer import AtomicWriteError
from vibesop.utils.atomic_writer import write_text as atomic_write_text
from vibesop.utils.file_lock import CouldNotLock, cross_process_lock

logger = logging.getLogger(__name__)

_BREAKER_SCHEMA_VERSION = 1
_MAX_BACKWARD_CLOCK_SKEW_SECONDS = 5.0
_LOCK_RETRY_ATTEMPTS = 4
_LOCK_RETRY_SLEEP_SECONDS = 0.015


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class CircuitState(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class TriageCircuitBreaker:
    """Circuit breaker for AI Triage LLM calls.

    Tracks recent call outcomes and latencies to decide whether to allow
    the next LLM call or fast-fail and let the matcher pipeline handle it.

    When ``storage_dir`` is provided (e.g. ``.vibe/``), state is persisted
    atomically in ``triage_breaker.json`` under an advisory cross-process lock
    (``triage_breaker.json.lock``) so repeated CLI/Hook invocations share
    failure counts, cooldown windows, and single-probe ``HALF_OPEN`` leases.
    All disk IO is fail-open and never breaks routing.
    """

    enabled: bool = True
    failure_threshold: int = 3
    latency_threshold_ms: float = 500.0
    cooldown_seconds: int = 60
    latency_window_size: int = 10
    storage_dir: str | Path | None = None

    _state: CircuitState = field(default=CircuitState.CLOSED, repr=False)
    _consecutive_failures: int = field(default=0, repr=False)
    _last_failure_time: float | None = field(default=None, repr=False)
    _last_failure_epoch: float | None = field(default=None, repr=False)
    _half_open_probe_epoch: float | None = field(default=None, repr=False)
    _latencies_ms: deque[float] = field(default_factory=lambda: deque(maxlen=10), repr=False)
    _last_trip_reason: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self._latencies_ms.maxlen != self.latency_window_size:
            self._latencies_ms = deque(self._latencies_ms, maxlen=max(1, self.latency_window_size))
        if self.storage_dir is not None:
            self._load_state_fail_open()

    @property
    def _state_path(self) -> Path | None:
        if self.storage_dir is None:
            return None
        return Path(self.storage_dir) / "triage_breaker.json"

    @property
    def _lock_path(self) -> Path | None:
        state_path = self._state_path
        if state_path is None:
            return None
        # Follows file_lock.py gate44 naming convention: "<target>.lock".
        return state_path.with_name(state_path.name + ".lock")

    def _reset_in_memory_state(self) -> None:
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._last_failure_time = None
        self._last_failure_epoch = None
        self._half_open_probe_epoch = None
        self._last_trip_reason = None
        self._latencies_ms.clear()

    def _snapshot(self) -> tuple[Any, ...]:
        return (
            self._state.value,
            self._consecutive_failures,
            self._last_failure_epoch,
            self._half_open_probe_epoch,
            self._last_trip_reason,
            tuple(self._latencies_ms),
        )

    def _load_state_fail_open(self) -> None:
        """Load persisted breaker state from disk, ignoring any IO or parse errors."""
        state_path = self._state_path
        if state_path is None:
            return
        try:
            if not state_path.exists():
                # Clean reset: if an operator deleted triage_breaker.json,
                # drop stale in-memory state instead of resurrecting it.
                self._reset_in_memory_state()
                return
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(data, dict) or data.get("v") != _BREAKER_SCHEMA_VERSION:
            return
        try:
            self._state = CircuitState(str(data.get("state", CircuitState.CLOSED.value)))
        except ValueError:
            self._state = CircuitState.CLOSED
        raw_failures = data.get("consecutive_failures", 0)
        if isinstance(raw_failures, int) and not isinstance(raw_failures, bool):
            self._consecutive_failures = max(0, raw_failures)
        else:
            self._consecutive_failures = 0
        raw_epoch = data.get("last_failure_epoch")
        self._last_failure_epoch = float(raw_epoch) if _is_finite_number(raw_epoch) else None
        raw_probe = data.get("half_open_probe_epoch")
        self._half_open_probe_epoch = float(raw_probe) if _is_finite_number(raw_probe) else None
        raw_reason = data.get("last_trip_reason")
        self._last_trip_reason = str(raw_reason) if isinstance(raw_reason, str) else None
        raw_latencies = data.get("latencies_ms")
        if isinstance(raw_latencies, list):
            valid = [float(x) for x in raw_latencies if _is_finite_number(x)]
            self._latencies_ms = deque(valid, maxlen=max(1, self.latency_window_size))

    def _save_state_fail_open(self) -> None:
        """Atomically persist breaker state to disk, swallowing all IO errors."""
        state_path = self._state_path
        if state_path is None:
            return
        try:
            payload = json.dumps(
                {
                    "v": _BREAKER_SCHEMA_VERSION,
                    "state": self._state.value,
                    "consecutive_failures": self._consecutive_failures,
                    "last_failure_epoch": self._last_failure_epoch,
                    "half_open_probe_epoch": self._half_open_probe_epoch,
                    "last_trip_reason": self._last_trip_reason,
                    "latencies_ms": list(self._latencies_ms),
                },
                ensure_ascii=False,
            )
            atomic_write_text(state_path, payload, encoding="utf-8")
        except (OSError, AtomicWriteError) as e:
            logger.debug("Circuit breaker state persist skipped: %s", e)

    def _with_persisted_lock(self, fn: Any) -> Any:
        """Run *fn()* with bounded-retry cross-process lock and dirty-checked save.

        Only lock-acquisition ``(CouldNotLock, OSError)`` errors degrade to
        in-memory execution; ``fn()`` is guaranteed to execute at most once.
        """
        lock_path = self._lock_path
        if lock_path is None or not self.enabled:
            return fn()
        for attempt in range(_LOCK_RETRY_ATTEMPTS):
            try:
                lock_cm = cross_process_lock(lock_path, blocking=False)
                lock_cm.__enter__()
            except (CouldNotLock, OSError) as e:
                if attempt + 1 < _LOCK_RETRY_ATTEMPTS:
                    time.sleep(_LOCK_RETRY_SLEEP_SECONDS)
                    continue
                logger.debug("Circuit breaker lock unavailable (fail-open): %s", e)
                return fn()
            try:
                self._load_state_fail_open()
                before = self._snapshot()
                result = fn()
                if self._snapshot() != before:
                    self._save_state_fail_open()
                return result
            finally:
                with contextlib.suppress(OSError):
                    lock_cm.__exit__(None, None, None)
        return fn()

    def _probe_lease_active(self) -> bool:
        """Return True if another process holds an active HALF_OPEN probe lease."""
        if self.storage_dir is None or self._half_open_probe_epoch is None:
            return False
        now = time.time()
        if self._half_open_probe_epoch > now + _MAX_BACKWARD_CLOCK_SKEW_SECONDS:
            return False
        lease_seconds = max(10.0, float(self.cooldown_seconds))
        return max(0.0, now - self._half_open_probe_epoch) < lease_seconds

    def _cooldown_elapsed(self) -> tuple[bool, float]:
        """Return ``(elapsed_ok, elapsed_seconds)`` using wall-clock when persisted."""
        if self.storage_dir is not None:
            if self._last_failure_epoch is None:
                return True, float(self.cooldown_seconds)
            now = time.time()
            # Guard against large backward NTP clock jumps so the breaker self-heals.
            if self._last_failure_epoch > now + _MAX_BACKWARD_CLOCK_SKEW_SECONDS:
                return True, float(self.cooldown_seconds)
            elapsed = max(0.0, now - self._last_failure_epoch)
            return elapsed >= self.cooldown_seconds, elapsed
        if self._last_failure_time is None:
            return True, float(self.cooldown_seconds)
        elapsed = time.monotonic() - self._last_failure_time
        return elapsed >= self.cooldown_seconds, elapsed

    def is_open(self) -> bool:
        """Side-effect-free check: True when enabled and blocking calls right now."""
        if not self.enabled:
            return False
        if self.storage_dir is not None:
            self._load_state_fail_open()
        if self._state == CircuitState.OPEN:
            elapsed_ok, _ = self._cooldown_elapsed()
            return not elapsed_ok
        if self._state == CircuitState.HALF_OPEN:
            return self._probe_lease_active()
        return False

    def can_execute(self) -> bool:
        """Check whether the next AI Triage call is allowed."""
        if not self.enabled:
            return True

        if self.storage_dir is not None:
            self._load_state_fail_open()

        if self._state == CircuitState.CLOSED:
            return True

        if self._state == CircuitState.OPEN:
            elapsed_ok, elapsed = self._cooldown_elapsed()
            if elapsed_ok:
                logger.debug(
                    "Circuit breaker entering HALF_OPEN after %.0fs cooldown",
                    elapsed,
                )
                if self.storage_dir is not None:

                    def _claim_half_open_probe() -> bool:
                        if self._state == CircuitState.CLOSED:
                            return True
                        if self._state == CircuitState.HALF_OPEN:
                            if self._probe_lease_active():
                                return False
                            self._half_open_probe_epoch = time.time()
                            return True
                        ok, _ = self._cooldown_elapsed()
                        if ok:
                            self._state = CircuitState.HALF_OPEN
                            self._half_open_probe_epoch = time.time()
                            return True
                        return False

                    return bool(self._with_persisted_lock(_claim_half_open_probe))
                self._state = CircuitState.HALF_OPEN
                return True
            logger.debug(
                "Circuit breaker OPEN (%s), cooldown remaining %.0fs",
                self._last_trip_reason,
                self.cooldown_seconds - elapsed,
            )
            return False

        # HALF_OPEN: in persisted mode, allow only one active probe lease at a time
        # so concurrent processes do not thundering-herd a failing LLM.
        if self.storage_dir is not None:

            def _check_or_claim_probe() -> bool:
                if self._state == CircuitState.CLOSED:
                    return True
                if self._state == CircuitState.OPEN:
                    ok, _ = self._cooldown_elapsed()
                    if not ok:
                        return False
                    self._state = CircuitState.HALF_OPEN
                    self._half_open_probe_epoch = time.time()
                    return True
                if self._probe_lease_active():
                    return False
                self._half_open_probe_epoch = time.time()
                return True

            return bool(self._with_persisted_lock(_check_or_claim_probe))

        # In-memory HALF_OPEN: allow probe call
        return True

    def record_success(self, latency_ms: float) -> None:
        """Record a successful LLM call."""

        def _apply() -> None:
            self._consecutive_failures = 0
            self._latencies_ms.append(latency_ms)

            if self._state == CircuitState.HALF_OPEN:
                logger.debug("Circuit breaker CLOSED after successful HALF_OPEN call")
                self._state = CircuitState.CLOSED
                self._last_failure_time = None
                self._last_failure_epoch = None
                self._half_open_probe_epoch = None
                self._last_trip_reason = None

        self._with_persisted_lock(_apply)

    def record_failure(self, latency_ms: float | None = None, reason: str | None = None) -> None:
        """Record a failed LLM call."""

        def _apply() -> None:
            self._consecutive_failures += 1
            if latency_ms is not None:
                self._latencies_ms.append(latency_ms)

            # Check if we should trip
            if self._state == CircuitState.HALF_OPEN:
                logger.debug("Circuit breaker OPEN after HALF_OPEN failure")
                self._trip(reason or "half_open_failure")
                return

            if self._consecutive_failures >= self.failure_threshold:
                self._trip(reason or f"{self._consecutive_failures} consecutive failures")
                return

        self._with_persisted_lock(_apply)

    def trip(self, reason: str) -> None:
        """Manually trip the circuit (e.g., budget exhausted)."""

        def _apply() -> None:
            if self._state == CircuitState.OPEN:
                return
            logger.warning("AI Triage circuit breaker tripped: %s", reason)
            self._trip(reason)

        self._with_persisted_lock(_apply)

    def _trip(self, reason: str) -> None:
        self._state = CircuitState.OPEN
        self._last_failure_time = time.monotonic()
        self._last_failure_epoch = time.time()
        self._half_open_probe_epoch = None
        self._last_trip_reason = reason

    def check_latency(self) -> bool:
        """Return True if recent average latency is within threshold."""
        if self.storage_dir is not None:
            self._load_state_fail_open()
        if not self._latencies_ms:
            return True
        avg_latency = sum(self._latencies_ms) / len(self._latencies_ms)
        return avg_latency <= self.latency_threshold_ms

    def maybe_trip_on_latency(self) -> None:
        """Trip the circuit if recent average latency exceeds threshold."""
        if not self.enabled:
            return

        def _apply() -> None:
            if not self.enabled or self._state != CircuitState.CLOSED:
                return
            if len(self._latencies_ms) < 3:
                return
            avg_latency = sum(self._latencies_ms) / len(self._latencies_ms)
            if avg_latency > self.latency_threshold_ms:
                self._trip(f"avg latency {avg_latency:.0f}ms > {self.latency_threshold_ms:.0f}ms")

        self._with_persisted_lock(_apply)

    @property
    def state(self) -> str:
        if self.storage_dir is not None:
            self._load_state_fail_open()
        return self._state.value

    def get_stats(self) -> dict[str, Any]:
        """Get circuit breaker statistics."""
        if self.storage_dir is not None:
            self._load_state_fail_open()
        return {
            "state": self._state.value,
            "enabled": self.enabled,
            "consecutive_failures": self._consecutive_failures,
            "last_trip_reason": self._last_trip_reason,
            "cooldown_seconds": self.cooldown_seconds,
            "recent_calls": len(self._latencies_ms),
            "avg_latency_ms": round(sum(self._latencies_ms) / len(self._latencies_ms), 1)
            if self._latencies_ms
            else 0.0,
        }


__all__ = ["CircuitState", "TriageCircuitBreaker"]
