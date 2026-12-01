"""LightweightRouter — minimal routing API for sub-agent consumption.

Provides a zero-friction interface for sub-agents and scripts to query
the VibeSOP routing system. Designed for:

- Fast response (<50ms for keyword routing)
- Sub-agent friendliness: results are simple dicts, easy to parse
- Batch support: route multiple queries in one call
- No side effects: purely returns routing results, never writes files

Usage from CLI:
    vibe route "debug this error" --json --minimal

Usage from Python:
    router = LightweightRouter(project_root=".")
    result = router.route("debug this error")
    print(result["skill_id"])  # "systematic-debugging"
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class LightweightRouter:
    """Lightweight routing API for sub-agent consumption.

    Wraps UnifiedRouter's keyword/fast-path routing only — no LLM calls,
    ensuring sub-50ms response times. Falls back gracefully when the
    full router is unavailable.

    Args:
        project_root: Project root directory for config resolution.
        plan_annotator: Optional callable ``(ExecutionPlan) -> None`` that
            annotates a freshly built plan with its truthful
            ``execution_ready`` verdict (e.g.
            ``SkillInjector.annotate_plan_skill_files``). Without it the
            orchestrator never writes ``execution_ready`` and G-1 demotes
            EVERY orchestrated result on this path to a false "plan
            blocked" no_match (8.3.1-P1-1). Core cannot import the
            agent-layer SkillInjector (layering rule), so callers that
            consume multi-intent results must inject it here.
    """

    def __init__(
        self,
        project_root: str | Path = ".",
        plan_annotator: Any = None,
        *,
        allow_ai_triage: bool = False,
        orchestrate: bool | None = None,
    ) -> None:
        self._project_root = Path(project_root).resolve()
        self._plan_annotator = plan_annotator
        self._allow_ai_triage = allow_ai_triage
        # Sub-agent default: single-task skill adaptation unless the caller
        # explicitly requests orchestration or injects a plan_annotator (via
        # __init__ or set_plan_annotator).
        self._orchestrate_override = orchestrate
        self._router: Any = None

    @property
    def _should_orchestrate(self) -> bool:
        if self._orchestrate_override is not None:
            return self._orchestrate_override
        return self._plan_annotator is not None

    def set_plan_annotator(self, annotator: Any) -> None:
        """Inject the plan annotator, including on an already-built router."""
        self._plan_annotator = annotator
        if self._router is not None:
            self._router.plan_annotator = annotator

    def cache_stats(self) -> dict[str, Any] | None:
        """Return persistent triage cache stats from the underlying router, if initialized."""
        if self._router is None:
            return None
        triage = getattr(self._router, "triage_service", None)
        return getattr(triage, "cache_stats", None)

    def _get_router(self) -> Any:
        """Lazily initialize the UnifiedRouter."""
        if self._router is not None:
            return self._router

        try:
            from vibesop.core.routing import UnifiedRouter

            self._router = UnifiedRouter(project_root=self._project_root)
            if self._plan_annotator is not None:
                self._router.plan_annotator = self._plan_annotator
        except Exception as e:
            logger.debug("Failed to initialize UnifiedRouter: %s", e)
            self._router = None
        return self._router

    def route(
        self,
        query: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Route a single sub-agent task query to the best matching skill.

        By default (when no ``plan_annotator`` is provided and
        ``orchestrate=False``), runs single-task skill adaptation via
        ``router.route(..., record_telemetry=False)`` so sub-agent prompts are
        never falsely demoted to a blocked multi-step plan.

        Args:
            query: Natural language task query.
            context: Optional context (phase, step, conversation_id).

        Returns:
            Dict with skill_id, confidence, reasoning, layer, alternatives.
        """
        router = self._get_router()
        if router is None:
            return self._fallback_result()

        try:
            from vibesop.core.matching import RoutingContext

            ctx = RoutingContext(skip_ai_triage=not self._allow_ai_triage)
            if context:
                if "conversation_id" in context:
                    ctx.conversation_id = context["conversation_id"]
                if "phase" in context:
                    ctx.strategy_hint = f"phase:{context['phase']}"

            if self._should_orchestrate:
                result = router.orchestrate(query, context=ctx)
            else:
                result = router.route(query, context=ctx, record_telemetry=False)
            return self._format_result(result)
        except Exception as e:
            logger.debug("LightweightRouter.route failed: %s", e)
            return self._fallback_result(str(e))

    def route_batch(
        self,
        queries: list[str],
        context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Route multiple queries.

        Args:
            queries: List of natural language queries.
            context: Shared context for all queries.

        Returns:
            List of routing result dicts, one per query.
        """
        return [self.route(q, context) for q in queries]

    @staticmethod
    def _format_result(result: Any) -> dict[str, Any]:
        """Format routing or orchestration result into a minimal dict."""
        mode_obj = getattr(result, "mode", None)
        mode_val = mode_obj.value if mode_obj is not None and hasattr(mode_obj, "value") else ""
        if mode_val == "orchestrated" and getattr(result, "execution_plan", None):
            plan = result.execution_plan
            if "execution_ready" not in plan.metadata:
                # Never-annotated plan (no plan_annotator injected): demote
                # fail-closed like a blocked plan, but log loudly — this is a
                # wiring gap (8.3.1-P1-1), not a user-facing skill problem.
                logger.warning(
                    "LightweightRouter: orchestrated plan %s has no "
                    "execution_ready annotation — inject plan_annotator so the "
                    "verdict is truthful; demoting to no_match fail-closed",
                    getattr(plan, "plan_id", "?"),
                )
            if not plan.metadata.get("execution_ready", False):
                # 8.3.1 (G-1): a blocked plan must not be formatted as a
                # handoffable orchestrated dict — LightweightRouter.route()
                # and AgentRuntime.route_step() consume this without the
                # CLI's attach-based demote. Same predicate as
                # OrchestrationResult.has_match / _plan_blocked. Plain text
                # notice only: core cannot import the agent-layer
                # SkillInjector.blocked_plan_notice (layering rule).
                return {
                    "mode": "no_match",
                    "skill_id": "",
                    "confidence": 0.0,
                    "reasoning": (
                        "Execution plan blocked: one or more required skills are "
                        "unavailable. Restore the skills and rebuild the plan."
                    ),
                    "has_match": False,
                    "notice_only": True,
                    "notice": (
                        "Execution plan blocked: one or more required skills are "
                        "unavailable. Restore the skills and rebuild the plan."
                    ),
                }
            steps = []
            for s in plan.steps:
                steps.append(
                    {
                        "step": s.step_number,
                        "skill_id": s.skill_id,
                        "intent": s.intent,
                        "query": s.input_query,
                    }
                )
            return {
                "mode": "orchestrated",
                "pattern": plan.workflow_pattern.value,
                "plan_id": plan.plan_id,
                "steps": steps,
                "skill_id": steps[0]["skill_id"] if steps else "",
                "confidence": 0.9,
                "reasoning": f"Multi-intent: {len(steps)} steps",
            }

        # Single skill match
        primary = result.primary
        if primary is None:
            return {
                "mode": "no_match",
                "skill_id": "",
                "confidence": 0.0,
                "reasoning": "No matching skill found",
            }

        alternatives = []
        for alt in getattr(result, "alternatives", []) or []:
            alternatives.append(
                {
                    "skill_id": alt.skill_id,
                    "confidence": alt.confidence,
                }
            )

        meta = getattr(primary, "metadata", None)
        cache_match = str(meta.get("cache_match", "")) if isinstance(meta, dict) else ""
        return {
            "mode": "single",
            "skill_id": primary.skill_id,
            "confidence": primary.confidence,
            "reasoning": getattr(primary, "reasoning", ""),
            "layer": primary.layer.value if hasattr(primary, "layer") else "",
            "cache_match": cache_match,
            "alternatives": alternatives[:5],
        }

    @staticmethod
    def _fallback_result(
        error: str = "",
    ) -> dict[str, Any]:
        """Fallback when router is unavailable."""
        return {
            "mode": "fallback",
            "skill_id": "",
            "confidence": 0.0,
            "reasoning": f"Router unavailable: {error}" if error else "Router unavailable",
        }

    def route_json(
        self,
        query: str,
        context: dict[str, Any] | None = None,
    ) -> str:
        """Route and return JSON string (for CLI consumption).

        Args:
            query: Natural language query.
            context: Optional context.

        Returns:
            JSON string with routing result.
        """
        result = self.route(query, context)
        return json.dumps(result, ensure_ascii=False)
