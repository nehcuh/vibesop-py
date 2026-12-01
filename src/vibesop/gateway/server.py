"""VibeSOP local companion HTTP gateway server (`vibe serve`).

Exposes VibeSOP's canonical skill routing, security auditing, deterministic
delivery verification, and cache/adoption telemetry over loopback HTTP for
Magpie gateway hooks (``magpie.hooks``), MCP tools (``magpie.tools``), and
native plugin pages (``magpie.page``).

Security & architecture invariants:
- Loopback-only by default (``127.0.0.1:3489``). Non-loopback binding is
  refused unless ``allow_remote=True`` AND a non-empty ``auth_token`` is set.
- DNS-rebinding defense: loopback servers enforce an explicit ``Host`` header
  allowlist (rejecting foreign hostnames with HTTP 403).
- Optional Bearer authentication uses constant-time ``hmac.compare_digest``
  over UTF-8 bytes.
- Server-level ``allow_ai_triage`` is a strict ceiling: requests may narrow
  (disable) AI triage, never widen it when disabled on the server.
- All skill routing delegates to canonical ``LightweightRouter`` (single-task
  ``orchestrate=False`` contract backed by ``UnifiedRouter`` + ``TriageCache``
  + ``TriageCircuitBreaker``), serialized per pooled router, reading candidates
  via lock-protected ``get_cached_candidates()``.
- Every matched skill file is read once and audited via canonical
  ``SkillSecurityAuditor.audit_skill_file_with_content()`` (no TOCTOU;
  fail-closed on CRITICAL/HIGH threats).
- ``/v1/observe`` records structured counters only (never stores raw prompts
  or model replies).
- ``/v1/verify-delivery`` delegates to canonical ``is_verified_success`` /
  ``is_acceptance_failure`` and ``PlanTracker.get_plan()`` without creating
  stray ``.vibe/`` directories on read-only checks.
"""

from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from vibesop._version import __version__
from vibesop.core.orchestration.plan_tracker import PlanTracker
from vibesop.core.orchestration.verification_loop import (
    is_acceptance_failure,
    is_verified_success,
)
from vibesop.core.routing.lightweight_api import LightweightRouter
from vibesop.llm.magpie import create_magpie_provider, discover_magpie_base_url
from vibesop.security.skill_auditor import SkillSecurityAuditor
from vibesop.utils.bundled import resolve_builtin_skills_dir

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 3489
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_DEFAULT_ALLOWED_HTTP_HOSTS = ("127.0.0.1", "localhost", "::1", "testserver")
_MAX_POOLED_ROUTERS = 16
_DEFAULT_MAIN_MIN_CONFIDENCE = 0.72
_DEFAULT_SUBAGENT_MIN_CONFIDENCE = 0.60
_AVG_SKILL_PROMPT_TOKENS = 420
_MAGPIE_PROBE_TTL_SECONDS = 60.0
_LOCAL_PROVIDERS = frozenset({"ollama", "magpie"})

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "GatewayState",
    "create_app",
    "validate_bind_host",
]


def validate_bind_host(
    host: str,
    *,
    allow_remote: bool = False,
    auth_token: str | None = None,
) -> str:
    """Enforce loopback-only binding unless remote + auth_token are explicitly provided."""
    normalized = host.strip().lower()
    if normalized in _LOOPBACK_HOSTS:
        return host.strip()
    if not allow_remote:
        raise ValueError(
            f"Refusing to bind non-loopback host {host!r}; pass allow_remote=True "
            "with a strong auth_token to expose remotely."
        )
    if not auth_token or not auth_token.strip():
        raise ValueError(
            f"Refusing to bind non-loopback host {host!r} without a non-empty auth_token."
        )
    return host.strip()


def _extract_host_without_port(host_header: str) -> str:
    raw = host_header.strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end > 0 else raw
    if ":" in raw:
        return raw.split(":", 1)[0]
    return raw


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate *text* to at most *max_bytes* UTF-8 bytes without splitting codepoints."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    if max_bytes <= 3:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    clipped = encoded[: max_bytes - 3].decode("utf-8", errors="ignore").rstrip()
    return f"{clipped}..."


def _build_allowed_skill_paths(project_root: Path) -> list[Path]:
    """Return canonical allowed roots for SkillSecurityAuditor including bundled builtins."""
    paths: list[Path] = [
        *[p.resolve() for p in SkillSecurityAuditor.ALLOWED_BASE_PATHS],
        (project_root / "core" / "skills").resolve(),
        (project_root / ".vibe" / "skills").resolve(),
        (project_root / ".claude" / "skills").resolve(),
    ]
    bundled = resolve_builtin_skills_dir(project_root)
    if bundled.exists():
        paths.append(bundled.resolve())
    return paths


def _has_explicit_cloud_llm_key() -> bool:
    explicit_provider = os.getenv("VIBE_LLM_PROVIDER", "").strip().lower()
    if explicit_provider and explicit_provider not in _LOCAL_PROVIDERS:
        return True
    return any(
        os.getenv(k)
        for k in (
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "DEEPSEEK_API_KEY",
            "KIMI_API_KEY",
            "ZHIPU_API_KEY",
        )
    )


class RouteRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=16000)
    cwd: str | None = None
    agent: str = ""
    kind: str = ""  # "subagent" | ""
    session: str = ""
    allow_ai_triage: bool | None = None
    min_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    max_bytes: int = Field(default=3200, ge=256, le=12000)


class ObserveRequest(BaseModel):
    session: str = ""
    skill_id: str = ""
    agent: str = ""
    kind: str = ""
    success: bool = True
    skill_adopted: bool = False
    latency_ms: float = Field(default=0.0, ge=0.0)


class AuditSkillRequest(BaseModel):
    path: str | None = None
    content: str | None = Field(default=None, max_length=200000)
    cwd: str | None = None


class VerifyDeliveryRequest(BaseModel):
    output: Any = None
    plan_id: str | None = None
    cwd: str | None = None


@dataclass
class _PooledRouter:
    router: LightweightRouter
    lock: threading.Lock


@dataclass
class _TelemetryCounters:
    total_routes: int = 0
    matched_routes: int = 0
    subagent_routes: int = 0
    subagent_matched: int = 0
    main_routes: int = 0
    main_matched: int = 0
    blocked_unsafe_skills: int = 0
    observations_total: int = 0
    observations_adopted: int = 0
    estimated_tokens_saved: int = 0


class GatewayState:
    """Thread-safe runtime state for the local VibeSOP companion server."""

    def __init__(
        self,
        *,
        default_project_root: Path | str = ".",
        allow_ai_triage: bool = False,
        magpie_auto: bool = True,
        auth_token: str | None = None,
        allowed_roots: tuple[Path, ...] | None = None,
    ) -> None:
        self.default_project_root = Path(default_project_root).resolve()
        self.allow_ai_triage = allow_ai_triage
        self.magpie_auto = magpie_auto
        self.auth_token = (auth_token or "").strip() or None
        self.allowed_roots = (
            tuple(Path(r).resolve() for r in allowed_roots) if allowed_roots is not None else None
        )
        self.started_at = time.monotonic()
        self._lock = threading.Lock()
        self._routers: OrderedDict[tuple[Path, bool], _PooledRouter] = OrderedDict()
        self._telemetry = _TelemetryCounters()
        self._magpie_url: str | None = None
        self._magpie_checked_at: float = 0.0

    def resolve_project_root(self, cwd: str | None) -> Path:
        """Resolve and validate *cwd*, rejecting null bytes, non-dirs, and out-of-bounds roots."""
        if cwd is not None and cwd.strip():
            if "\x00" in cwd:
                raise HTTPException(status_code=400, detail="Invalid cwd path")
            try:
                candidate = Path(cwd).expanduser().resolve()
            except OSError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid cwd path: {exc}") from exc
        else:
            candidate = self.default_project_root

        if self.allowed_roots is not None and not any(
            candidate.is_relative_to(root) for root in self.allowed_roots
        ):
            raise HTTPException(status_code=403, detail="cwd outside allowed project roots")

        if not candidate.is_dir():
            raise HTTPException(status_code=400, detail="cwd is not an existing directory")
        return candidate

    def _maybe_magpie_base_url(self) -> str | None:
        if not self.magpie_auto or _has_explicit_cloud_llm_key():
            return None
        now = time.monotonic()
        with self._lock:
            if (
                self._magpie_checked_at
                and (now - self._magpie_checked_at) < _MAGPIE_PROBE_TTL_SECONDS
            ):
                return self._magpie_url
        discovered = discover_magpie_base_url(timeout=0.35)
        with self._lock:
            self._magpie_url = discovered
            self._magpie_checked_at = now
            return discovered

    def _get_pooled_router(self, project_root: Path, *, allow_ai_triage: bool) -> _PooledRouter:
        key = (project_root, allow_ai_triage)
        with self._lock:
            existing = self._routers.get(key)
            if existing is not None:
                self._routers.move_to_end(key)
                return existing

        router = LightweightRouter(
            project_root=project_root,
            allow_ai_triage=allow_ai_triage,
            orchestrate=False,
        )
        if allow_ai_triage:
            magpie_url = self._maybe_magpie_base_url()
            if magpie_url:
                underlying = router._get_router()
                if underlying is not None and getattr(underlying, "_llm", None) is None:
                    try:
                        underlying.set_llm(create_magpie_provider(base_url=magpie_url))
                    except Exception as exc:
                        logger.debug("Auto-wiring Magpie LLM skipped: %s", exc)

        entry = _PooledRouter(router=router, lock=threading.Lock())
        with self._lock:
            existing = self._routers.get(key)
            if existing is not None:
                self._routers.move_to_end(key)
                return existing
            self._routers[key] = entry
            self._routers.move_to_end(key)
            while len(self._routers) > _MAX_POOLED_ROUTERS:
                self._routers.popitem(last=False)
        return entry

    def get_router(self, project_root: Path, *, allow_ai_triage: bool) -> LightweightRouter:
        return self._get_pooled_router(project_root, allow_ai_triage=allow_ai_triage).router

    def route(self, req: RouteRequest) -> dict[str, Any]:
        """Route a query and return audited skill excerpt + telemetry.

        Note: ``cache_match`` reports AI-triage persistent cache match mode
        (``"exact"``, ``"similar"``, ``"semantic"``) and is ``""`` when AI
        triage is disabled or matched by deterministic layers.
        """
        t0 = time.monotonic()
        project_root = self.resolve_project_root(req.cwd)
        # Server allow_ai_triage is a strict ceiling; requests may narrow, never widen.
        use_ai = self.allow_ai_triage and (
            True if req.allow_ai_triage is None else req.allow_ai_triage
        )
        is_subagent = req.kind.strip().lower() == "subagent"
        min_conf = (
            req.min_confidence
            if req.min_confidence is not None
            else (_DEFAULT_SUBAGENT_MIN_CONFIDENCE if is_subagent else _DEFAULT_MAIN_MIN_CONFIDENCE)
        )

        pooled = self._get_pooled_router(project_root, allow_ai_triage=use_ai)
        ctx: dict[str, Any] = {}
        if req.session:
            ctx["conversation_id"] = req.session

        skill_name = ""
        skill_file = ""
        candidate_count = 0

        with pooled.lock:
            router = pooled.router
            raw = router.route(req.query, context=ctx or None)
            skill_id = str(raw.get("skill_id", "") or "")
            confidence = float(raw.get("confidence", 0.0) or 0.0)
            layer = str(raw.get("layer", "") or "")
            mode = str(raw.get("mode", "no_match") or "no_match")
            cache_match = str(raw.get("cache_match", "") or "")

            matched = (
                mode == "single"
                and bool(skill_id)
                and skill_id != "fallback-llm"
                and confidence >= min_conf
            )

            underlying = getattr(router, "_router", None)
            if underlying is not None:
                cm = getattr(underlying, "_candidate_manager", None)
                if cm is not None:
                    try:
                        candidates = cm.get_cached_candidates()
                        candidate_count = len(candidates)
                        if matched:
                            target = next(
                                (
                                    c
                                    for c in candidates
                                    if str(c.get("id", "")).lower() == skill_id.lower()
                                ),
                                None,
                            )
                            if target is not None:
                                skill_name = str(target.get("name", "") or "")
                                skill_file = str(target.get("source_file", "") or "")
                    except Exception as exc:
                        logger.debug("Candidate metadata lookup skipped: %s", exc)

        excerpt = ""
        audit_passed = True
        blocked_reason = ""
        if matched and skill_file:
            skill_path = Path(skill_file)
            auditor = SkillSecurityAuditor(
                allowed_paths=_build_allowed_skill_paths(project_root),
                project_root=project_root,
            )
            # Single-read audit + excerpt extraction eliminates TOCTOU race.
            audit, raw_text = auditor.audit_skill_file_with_content(skill_path)
            if not audit.is_safe:
                matched = False
                audit_passed = False
                blocked_reason = audit.reason or f"Security audit failed ({audit.risk_level.value})"
            elif raw_text:
                excerpt = _truncate_utf8(raw_text.strip(), req.max_bytes)

        tokens_saved = max(0, (candidate_count - 1) * _AVG_SKILL_PROMPT_TOKENS) if matched else 0

        with self._lock:
            self._telemetry.total_routes += 1
            if is_subagent:
                self._telemetry.subagent_routes += 1
                if matched:
                    self._telemetry.subagent_matched += 1
            else:
                self._telemetry.main_routes += 1
                if matched:
                    self._telemetry.main_matched += 1
            if matched:
                self._telemetry.matched_routes += 1
                self._telemetry.estimated_tokens_saved += tokens_saved
            if not audit_passed:
                self._telemetry.blocked_unsafe_skills += 1

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return {
            "matched": matched,
            "skill_id": skill_id if matched else "",
            "skill_name": skill_name if matched else "",
            "skill_file": Path(skill_file).as_posix() if matched and skill_file else "",
            "confidence": round(confidence, 4) if matched else 0.0,
            "layer": layer if matched else "no_match",
            "cache_match": cache_match if matched else "",
            "excerpt": excerpt if matched else "",
            "audit_passed": audit_passed,
            "blocked_reason": blocked_reason,
            "candidate_count": candidate_count,
            "estimated_tokens_saved": tokens_saved,
            "kind": "subagent" if is_subagent else "main",
            "latency_ms": elapsed_ms,
        }

    def observe(self, req: ObserveRequest) -> dict[str, Any]:
        with self._lock:
            self._telemetry.observations_total += 1
            if req.skill_adopted:
                self._telemetry.observations_adopted += 1
        return {"recorded": True}

    def audit_skill(self, req: AuditSkillRequest) -> dict[str, Any]:
        if req.path and req.content:
            raise HTTPException(
                status_code=400, detail="Provide either 'path' or 'content', not both"
            )
        if not req.path and not req.content:
            raise HTTPException(status_code=400, detail="Provide 'path' or 'content'")

        project_root = self.resolve_project_root(req.cwd)
        auditor = SkillSecurityAuditor(
            allowed_paths=_build_allowed_skill_paths(project_root),
            project_root=project_root,
        )
        if req.content is not None:
            return auditor.audit_content(req.content).to_dict()

        assert req.path is not None
        if "\x00" in req.path:
            raise HTTPException(status_code=400, detail="Invalid skill path")
        raw_path = Path(req.path).expanduser()
        target_path = raw_path if raw_path.is_absolute() else (project_root / raw_path)
        return auditor.audit_skill_file(target_path).to_dict()

    def verify_delivery(self, req: VerifyDeliveryRequest) -> dict[str, Any]:
        verified = is_verified_success(req.output)
        failed = is_acceptance_failure(req.output)
        if failed:
            outcome = "failed"
        elif verified:
            outcome = "verified_success"
        else:
            outcome = "unverified"

        plan_summary: dict[str, Any] | None = None
        if req.plan_id:
            project_root = self.resolve_project_root(req.cwd)
            vibe_dir = project_root / ".vibe"
            plans_file = vibe_dir / "execution_plans.jsonl"
            if plans_file.is_file():
                tracker = PlanTracker(storage_dir=vibe_dir)
                plan = tracker.get_plan(req.plan_id)
                if plan is not None:
                    plan_summary = {
                        "plan_id": plan.plan_id,
                        "status": plan.status.value,
                        "step_count": len(plan.steps),
                    }

        return {
            "outcome": outcome,
            "verified_success": verified and not failed,
            "acceptance_failure": failed,
            "plan": plan_summary,
        }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            t = self._telemetry
            routers_snapshot = [entry.router for entry in self._routers.values()]
            telemetry = {
                "total_routes": t.total_routes,
                "matched_routes": t.matched_routes,
                "match_rate": round(t.matched_routes / t.total_routes, 4)
                if t.total_routes
                else 0.0,
                "subagent_routes": t.subagent_routes,
                "subagent_matched": t.subagent_matched,
                "main_routes": t.main_routes,
                "main_matched": t.main_matched,
                "blocked_unsafe_skills": t.blocked_unsafe_skills,
                "observations_total": t.observations_total,
                "observations_adopted": t.observations_adopted,
                "adoption_rate": (
                    round(t.observations_adopted / t.observations_total, 4)
                    if t.observations_total
                    else 0.0
                ),
                "estimated_tokens_saved": t.estimated_tokens_saved,
            }

        cache_agg: dict[str, int] = {
            "exact_hits": 0,
            "similar_hits": 0,
            "semantic_hits": 0,
            "negative_hits": 0,
            "stale_hits": 0,
            "misses": 0,
        }
        for r in routers_snapshot:
            cs = r.cache_stats()
            if isinstance(cs, dict):
                for k in cache_agg:
                    cache_agg[k] += int(cs.get(k, 0))
        total_cache_reqs = sum(cache_agg.values())
        hits = (
            cache_agg["exact_hits"]
            + cache_agg["similar_hits"]
            + cache_agg["semantic_hits"]
            + cache_agg["negative_hits"]
        )
        return {
            "version": __version__,
            "uptime_s": round(time.monotonic() - self.started_at, 2),
            "pooled_routers": len(routers_snapshot),
            "telemetry": telemetry,
            "cache": {
                **cache_agg,
                "total_requests": total_cache_reqs,
                "hit_rate": round(hits / total_cache_reqs, 4) if total_cache_reqs else 0.0,
            },
        }


def create_app(
    *,
    default_project_root: Path | str = ".",
    allow_ai_triage: bool = False,
    magpie_auto: bool = True,
    auth_token: str | None = None,
    allowed_roots: tuple[Path, ...] | None = None,
    allowed_http_hosts: tuple[str, ...] | None = _DEFAULT_ALLOWED_HTTP_HOSTS,
) -> FastAPI:
    """Build the FastAPI companion gateway application."""
    state = GatewayState(
        default_project_root=default_project_root,
        allow_ai_triage=allow_ai_triage,
        magpie_auto=magpie_auto,
        auth_token=auth_token if auth_token is not None else os.getenv("VIBE_SERVE_TOKEN"),
        allowed_roots=allowed_roots,
    )
    app = FastAPI(title="VibeSOP Companion Gateway", version=__version__)
    app.state.gateway = state

    allowed_hosts_set = (
        frozenset(h.strip().lower().strip("[]") for h in allowed_http_hosts)
        if allowed_http_hosts is not None
        else None
    )

    @app.middleware("http")
    async def _dns_rebinding_guard(request: Request, call_next: Any) -> Any:
        if allowed_hosts_set is not None:
            host_header = request.headers.get("host", "")
            hostname = _extract_host_without_port(host_header)
            if not hostname or hostname not in allowed_hosts_set:
                return JSONResponse(
                    status_code=403,
                    content={"detail": f"Forbidden Host header: {hostname or '<missing>'}"},
                )
        return await call_next(request)

    def _require_auth(authorization: str | None) -> None:
        if not state.auth_token:
            return
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing bearer token")
        supplied = authorization[len("Bearer ") :].strip()
        if not hmac.compare_digest(supplied.encode("utf-8"), state.auth_token.encode("utf-8")):
            raise HTTPException(status_code=401, detail="Invalid bearer token")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "name": "vibesop",
            "version": __version__,
            "uptime_s": round(time.monotonic() - state.started_at, 2),
        }

    @app.post("/v1/route")
    def route_endpoint(
        req: RouteRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(authorization)
        return state.route(req)

    @app.post("/v1/observe")
    def observe_endpoint(
        req: ObserveRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(authorization)
        return state.observe(req)

    @app.post("/v1/audit-skill")
    def audit_skill_endpoint(
        req: AuditSkillRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(authorization)
        return state.audit_skill(req)

    @app.post("/v1/verify-delivery")
    def verify_delivery_endpoint(
        req: VerifyDeliveryRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(authorization)
        return state.verify_delivery(req)

    @app.get("/v1/stats")
    def stats_endpoint(
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(authorization)
        return state.stats()

    return app
