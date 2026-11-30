# pyright: reportPrivateUsage=false
"""Router orchestration mixin - multi-intent detection and execution planning.

Extracted from UnifiedRouter to reduce class size and separate concerns.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from vibesop.core.models import OrchestrationMode, OrchestrationResult, RoutingResult

if TYPE_CHECKING:
    from vibesop.core.orchestration.multi_intent_detector import MultiIntentDetector
    from vibesop.core.orchestration.plan_builder import PlanBuilder
    from vibesop.core.orchestration.plan_tracker import PlanTracker
    from vibesop.core.orchestration.task_decomposer import TaskDecomposer
    from vibesop.core.routing.triage_service import TriageService


logger = logging.getLogger(__name__)


class _OrchestrationHost(Protocol):
    """Protocol defining the interface expected by RouterOrchestrationMixin."""

    _multi_intent_detector: MultiIntentDetector | None
    _task_decomposer: TaskDecomposer | None
    _plan_builder: PlanBuilder | None
    _plan_tracker: PlanTracker | None
    _triage_service: TriageService
    project_root: Path
    _llm: Any | None
    logger: logging.Logger

    def _init_decomposer_llm(self) -> Any | None: ...


class RouterOrchestrationMixin:
    """Mixin providing multi-intent detection and execution planning methods.

    Intended for use with UnifiedRouter. Expects the following attributes
    on the host class:
        - _config: RoutingConfig
        - _multi_intent_detector: MultiIntentDetector | None
        - _task_decomposer: TaskDecomposer | None
        - _plan_builder: PlanBuilder | None
        - _plan_tracker: PlanTracker | None
        - _triage_service: TriageService
        - project_root: Path
    """

    def _to_orchestration_result(self, result: RoutingResult, query: str) -> OrchestrationResult:
        """Convert a single RoutingResult to OrchestrationResult."""
        mode = (
            OrchestrationMode.SINGLE if result.primary is not None else OrchestrationMode.FALLBACK
        )
        return OrchestrationResult(
            mode=mode,
            original_query=query,
            primary=result.primary,
            alternatives=result.alternatives,
            routing_path=result.routing_path,
            layer_details=result.layer_details,
            duration_ms=result.duration_ms,
        )

    def _get_multi_intent_detector(self) -> MultiIntentDetector:
        host = cast("_OrchestrationHost", self)
        if host._multi_intent_detector is None:
            from vibesop.core.orchestration.multi_intent_detector import MultiIntentDetector

            host._multi_intent_detector = MultiIntentDetector()
        return host._multi_intent_detector

    def _get_task_decomposer(self) -> TaskDecomposer:
        host = cast("_OrchestrationHost", self)
        if host._task_decomposer is None:
            from vibesop.core.orchestration.task_decomposer import TaskDecomposer

            llm = host._init_decomposer_llm()
            host._task_decomposer = TaskDecomposer(llm_client=llm)
        return host._task_decomposer

    def _init_decomposer_llm(self) -> Any | None:
        """Delegate LLM resolution to the canonical ``UnifiedRouter.resolve_llm()``."""
        resolver = getattr(self, "resolve_llm", None)
        if callable(resolver):
            return resolver()
        host = cast("_OrchestrationHost", self)
        agent_llm = getattr(host, "_llm", None)
        if agent_llm is not None:
            return agent_llm
        return getattr(host._triage_service, "_llm", None)

    def _get_plan_builder(self) -> PlanBuilder:
        host = cast("_OrchestrationHost", self)
        if host._plan_builder is None:
            from vibesop.core.orchestration.plan_builder import PlanBuilder

            host._plan_builder = PlanBuilder(router=self)  # pyright: ignore[reportArgumentType]
        return host._plan_builder

    def _get_plan_tracker(self) -> PlanTracker:
        host = cast("_OrchestrationHost", self)
        if host._plan_tracker is None:
            from vibesop.core.orchestration.plan_tracker import PlanTracker

            host._plan_tracker = PlanTracker(storage_dir=host.project_root / ".vibe")
        return host._plan_tracker
