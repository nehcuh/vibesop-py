"""Plan builder — converts sub-tasks into an ExecutionPlan with skill routing."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from vibesop.core.matching import RoutingContext
from vibesop.core.matching.strategies import is_management_skill_id
from vibesop.core.models import (
    AgentSquad,
    ExecutionMode,
    ExecutionPlan,
    ExecutionStep,
    PlanStatus,
    RoutingLayer,
    RoutingResult,
    SkillRoute,
    StepStatus,
    TrustLevel,
    WorkflowPattern,
)
from vibesop.core.orchestration.agent_squad_composer import AgentSquadComposer
from vibesop.core.orchestration.patterns import (
    DEPENDENCY_INDICATORS,
    PARALLEL_KEYWORDS,
    SEQUENTIAL_KEYWORDS,
)
from vibesop.core.orchestration.skill_composer import SkillComposer

if TYPE_CHECKING:
    from vibesop.core.routing.unified import UnifiedRouter

logger = logging.getLogger(__name__)

# Standard capability tags and their task_type mapping
# When a sub-task has task_type X, prefer skills with capability X
CAPABILITY_TO_TASK_TYPE: dict[str, str] = {
    "analysis": "analysis",
    "review": "review",
    "design": "design",
    "debug": "debug",
    "refactor": "refactor",
    "plan": "plan",
    "test": "test",
    "deploy": "deploy",
    "clarify": "clarify",
    "optimize": "optimize",
    "security": "security",
    "document": "document",
}

# Step type classification keywords
_STEP_TYPE_KEYWORDS: dict[str, list[str]] = {
    "analysis": ["分析", "评审", "review", "audit", "read", "了解", "analyze", "诊断", "diagnosis"],
    "quick_win": ["快速", "quick", "简单", "small", "minor", "tiny", "快速修复"],
    "refactor": ["重构", "refactor", "restructure", "重写", "rewrite"],
    "security": ["安全", "security", "漏洞", "vulnerability"],
    "review": ["测试", "test", "验证", "verify", "检查", "check"],
}

# Default verification skill for adversarial plans. Explicit invalid values are
# rejected instead of silently falling back to this default.
DEFAULT_VERIFIER_SKILL_ID: str = "builtin/verify-result"
_FORBIDDEN_VERIFIER_SKILL_IDS: frozenset[str] = frozenset({"fallback-llm"})


def _validate_verifier_skill_id(verifier_skill_id: object) -> str:
    """Resolve the adversarial verifier skill id, rejecting invalid values.

    Blank, non-string (including ``None``), or forbidden values raise instead
    of silently falling back to the default.
    """
    if not isinstance(verifier_skill_id, str):
        raise ValueError(
            f"verifier_skill_id must be a non-empty string, got {type(verifier_skill_id).__name__}"
        )
    resolved = verifier_skill_id.strip()
    if not resolved:
        raise ValueError("verifier_skill_id must not be blank")
    if resolved in _FORBIDDEN_VERIFIER_SKILL_IDS:
        raise ValueError(f"verifier_skill_id must not be '{resolved}'")
    return resolved


# Skill → source file mapping for prompt chain generation
_SKILL_FILE_MAP: dict[str, list[str]] = {
    "core/routing": [
        "src/vibesop/core/routing/unified.py",
        "src/vibesop/core/routing/_pipeline.py",
        "src/vibesop/core/routing/_layers.py",
        "src/vibesop/core/routing/orchestrator.py",
    ],
    "core/orchestration": [
        "src/vibesop/core/orchestration/workflow_engine.py",
        "src/vibesop/core/orchestration/classifier.py",
        "src/vibesop/core/orchestration/prompt_chain_generator.py",
        "src/vibesop/core/orchestration/plan_builder.py",
    ],
    "core/skills": [
        "src/vibesop/core/skills/manager.py",
        "src/vibesop/core/skills/loader.py",
        "src/vibesop/core/skills/parser.py",
    ],
    "core/models": ["src/vibesop/core/models.py"],
    "core/protocols": ["src/vibesop/core/protocols.py"],
    "core/exceptions": ["src/vibesop/core/exceptions.py"],
    "adapters": ["src/vibesop/adapters/base.py", "src/vibesop/adapters/claude_code.py"],
    "llm": ["src/vibesop/llm/base.py", "src/vibesop/llm/anthropic.py"],
    "cli": ["src/vibesop/cli/main.py"],
    "security": ["src/vibesop/security/"],
    "docs": ["README.md", "docs/"],
}


class PlanBuilder:
    """Builds an ExecutionPlan from decomposed sub-tasks.

    For each sub-task, routes to the best skill. Steps can be ordered
    sequentially or in parallel based on dependencies.

    Parallel detection:
    - Keywords like "同时", "parallel", "simultaneously" trigger parallel mode
    - Dependencies are inferred from task descriptions
    - Steps without dependencies can run in parallel

    Capability matching (v5.5):
    - Skills have capability tags (analysis, review, design, debug, etc.)
    - Sub-tasks have task_types
    - Matching boosts confidence for skills whose capabilities align with task_type
    """

    MIN_STEP_CONFIDENCE: float = 0.3

    def __init__(self, router: UnifiedRouter):
        self._router = router
        self._capability_cache: dict[str, list[str]] = {}
        self._squad_composer: AgentSquadComposer | None = None
        self._skill_composer: SkillComposer | None = None

    @property
    def _squad_composer_instance(self) -> AgentSquadComposer:
        if self._squad_composer is None:
            self._squad_composer = AgentSquadComposer()
        return self._squad_composer

    @property
    def _skill_composer_instance(self) -> SkillComposer:
        if self._skill_composer is None:
            self._skill_composer = SkillComposer()
        return self._skill_composer

    def _get_skill_capabilities(self, skill_id: str) -> list[str]:
        """Fetch capability tags for a skill from the skill loader.

        Tries the router's skill_loader first, then the candidate_manager's,
        then falls back to an empty list. Results are cached per instance.
        """
        if skill_id in self._capability_cache:
            return self._capability_cache[skill_id]

        caps: list[str] = []

        # Use router's public skill loader accessor (handles both
        # _skill_loader and _candidate_manager._skill_loader fallback)
        skill_loader = self._router.get_skill_loader()
        if skill_loader is not None:
            try:
                loaded = skill_loader.get_skill(skill_id)
                if loaded is not None:
                    caps = loaded.metadata.capabilities or []
            except Exception as e:
                logger.debug("Failed to get capability for skill %s: %s", skill_id, e)

        self._capability_cache[skill_id] = caps
        return caps

    def _capability_score(self, capabilities: list[str], task_type: str) -> float:
        """Score a skill's match against a task type based on capability tags.

        Returns 0.0-1.0 where:
        - 1.0 = exact capability match
        - 0.5 = related capability (e.g., "analysis" for "debug" task)
        - 0.0 = no matching capability
        """
        if not task_type:
            return 0.0
        if task_type in capabilities:
            return 1.0
        # Related capability scoring
        related: dict[str, list[str]] = {
            "debug": ["analysis"],
            "analysis": ["debug", "optimize"],
            "optimize": ["analysis"],
            "review": ["security", "test"],
            "test": ["review", "debug"],
            "design": ["plan"],
            "plan": ["design"],
            "clarify": ["analysis", "design"],
        }
        related_caps = related.get(task_type, [])
        overlap = set(capabilities) & set(related_caps)
        return 0.5 if overlap else 0.0

    def _select_best_by_capability(
        self,
        primary_skill_id: str,
        primary_confidence: float,
        alternatives: list[Any],  # list[SkillRoute]
        task_type: str,
    ) -> tuple[str, float]:
        """Select the best skill for a task_type, considering capabilities.

        Returns (skill_id, adjusted_confidence).
        """
        if not task_type:
            return primary_skill_id, primary_confidence

        primary_caps = self._get_skill_capabilities(primary_skill_id)
        best_skill = primary_skill_id
        best_score = primary_confidence + self._capability_score(primary_caps, task_type) * 0.15

        for alt in alternatives:
            alt_caps = self._get_skill_capabilities(alt.skill_id)
            alt_score = alt.confidence + self._capability_score(alt_caps, task_type) * 0.15
            if alt_score > best_score:
                best_score = alt_score
                best_skill = alt.skill_id

        return best_skill, min(best_score, 1.0)

    @staticmethod
    def _classify_step_type(intent: str, query: str = "") -> str:
        """Classify step type based on intent and query keywords."""
        text = f"{intent} {query}".lower()
        for step_type, keywords in _STEP_TYPE_KEYWORDS.items():
            if any(kw in text for kw in keywords):
                return step_type
        return "implementation"

    @staticmethod
    def _resolve_step_files(skill_id: str) -> list[str]:
        """Resolve skill_id to real source file paths."""
        if skill_id in _SKILL_FILE_MAP:
            return list(_SKILL_FILE_MAP[skill_id])
        for prefix, files in _SKILL_FILE_MAP.items():
            if skill_id.startswith(prefix):
                return list(files)
        # Fallback: external skill packs (omx/*, superpowers/*, mattpocock/*, etc.)
        # These don't map to specific files — return project source directories
        # so the agent at least knows where to explore.
        return ["src/", "tests/", "docs/", "README.md", "pyproject.toml"]

    @staticmethod
    def _estimate_risk(step_type: str, intent: str) -> str:
        """Estimate risk level for a step."""
        if step_type in ("analysis", "review"):
            return "low"
        if step_type in ("security", "refactor"):
            return "high"
        core_kw = ["核心", "core", "架构", "architecture", "引擎", "engine"]
        if any(kw in intent.lower() for kw in core_kw):
            return "high"
        return "medium"

    def build_plan(
        self,
        original_query: str,
        sub_tasks: list[Any],  # SubTask from task_decomposer
        workflow_pattern: WorkflowPattern = WorkflowPattern.SEQUENTIAL,
        metadata: dict[str, Any] | None = None,
        *,
        verifier_skill_id: object = DEFAULT_VERIFIER_SKILL_ID,
    ) -> ExecutionPlan:
        """Build execution plan from sub-tasks with parallel support.

        Args:
            original_query: The user's original query
            sub_tasks: Decomposed sub-tasks
            workflow_pattern: Dynamic workflow pattern selected by ClassifierAgent
            verifier_skill_id: Keyword-only skill id for the ADVERSARIAL
                verification step. Defaults to ``builtin/verify-result``.
                For ADVERSARIAL plans an explicit blank, non-string
                (including ``None``), or forbidden value raises ValueError
                instead of silently falling back to the default. For any
                other pattern the argument is ignored and plan generation
                is unchanged.
        """
        # Detect execution mode (legacy) or use pattern-driven mode
        execution_mode = self._detect_execution_mode(original_query, sub_tasks)
        # Override mode based on workflow pattern
        execution_mode = self._pattern_to_execution_mode(workflow_pattern, execution_mode)
        if metadata and metadata.get("_explicit_sequential") is True:
            execution_mode = ExecutionMode.SEQUENTIAL

        steps: list[ExecutionStep] = []
        detected_intents: list[str] = []
        reasoning_parts: list[str] = []

        # Sub-tasks should use lightweight local matching only (keyword/scenario).
        # Pass skip_ai_triage through RoutingContext instead of mutating config
        # to keep the router thread-safe and avoid N serial LLM calls.
        sub_context = RoutingContext(skip_ai_triage=True)

        from vibesop.core.routing.matcher_pipeline import invocation_disabled_skill_ids

        disabled_ids = invocation_disabled_skill_ids(self._router)

        last_step_id: str | None = None
        for i, sub_task in enumerate(sub_tasks, 1):
            # Build contextualized query for this step
            contextualized_query = self._build_step_query(original_query, sub_task.query, i, steps)

            # Route to best skill for this sub-task
            # Prefer LLM-assigned skill_id from decomposition if available
            pre_assigned = getattr(sub_task, "skill_id", None)
            if (
                pre_assigned
                and pre_assigned not in ("null", "fallback-llm")
                and not is_management_skill_id(str(pre_assigned))
                and pre_assigned not in disabled_ids
            ):
                skill_id = pre_assigned
                confidence = 0.99
            else:
                # Use single-skill routing for sub-tasks to avoid recursive
                # orchestration (which would trigger repeated multi-intent detection
                # and cause exponential LLM calls / timeouts).
                route_method = getattr(self._router, "_single_skill_route", None)
                if route_method is None:
                    route_method = getattr(self._router, "orchestrate", None)
                if route_method is None:
                    route_method = getattr(self._router, "route", None)
                if route_method is None:
                    logger.warning("Router has no route method for sub-task %d", i)
                    route_result = RoutingResult(
                        primary=SkillRoute(skill_id="fallback-llm", layer=RoutingLayer.FALLBACK_LLM)
                    )
                else:
                    route_result = route_method(contextualized_query, context=sub_context)

                primary = route_result.primary
                if primary is None:
                    logger.warning("No skill match for sub-task %d: %s", i, sub_task.query[:50])
                    # An unresolved step must remain visible for the handoff gate.
                    primary = SkillRoute(skill_id="fallback-llm", layer=RoutingLayer.FALLBACK_LLM)

                is_fallback = (
                    primary.layer == RoutingLayer.FALLBACK_LLM or primary.skill_id == "fallback-llm"
                )
                if is_fallback:
                    logger.warning(
                        "Fallback LLM for sub-task %d, using anyway: %s",
                        i,
                        sub_task.query[:50],
                    )

                if primary.confidence < self.MIN_STEP_CONFIDENCE and not is_fallback:
                    logger.warning(
                        "Low confidence (%s) for sub-task %d, using anyway",
                        primary.confidence,
                        i,
                    )

                skill_id = primary.skill_id
                confidence = primary.confidence
                # Filter alternatives ONCE: exclude management tools (slash-*),
                # invocation-disabled skills, and passive [RECOMMENDED]/[DISCOVER]
                # suggestions so neither fallback substitution nor capability
                # re-ranking can re-introduce them (Review 2 P1-3).
                alternatives = [
                    a
                    for a in (getattr(route_result, "alternatives", None) or [])
                    if not is_management_skill_id(a.skill_id)
                    and a.skill_id not in disabled_ids
                    and not (getattr(a, "metadata", None) or {}).get("recommended")
                    and not (getattr(a, "metadata", None) or {}).get("discovery")
                ]

                # Never assign VibeSOP management tools (slash-*) to sub-tasks.
                # These are CLI meta-tools, not domain skills. Try the best
                # eligible alternative instead; if none, preserve unresolved step.
                if is_management_skill_id(skill_id):
                    if alternatives:
                        alt = alternatives[0]
                        logger.info(
                            "Sub-task %d: management skill '%s' → alternative '%s'",
                            i,
                            skill_id,
                            alt.skill_id,
                        )
                        skill_id = alt.skill_id
                        confidence = alt.confidence
                    else:
                        logger.warning(
                            "Sub-task %d: management skill '%s' matched but no "
                            "alternatives available — preserving unresolved step",
                            i,
                            skill_id,
                        )
                        skill_id = "fallback-llm"
                        confidence = 0.0

                # Apply capability matching boost when sub-task has a task_type
                task_type = getattr(sub_task, "task_type", None) or ""
                if task_type and alternatives:
                    adjusted_id, adjusted_conf = self._select_best_by_capability(
                        skill_id,
                        confidence,
                        alternatives,
                        task_type,
                    )
                    if adjusted_id != skill_id:
                        logger.info(
                            "Capability boost: sub-task %d '%s' → %s (task_type=%s)",
                            i,
                            sub_task.intent,
                            adjusted_id,
                            task_type,
                        )
                        skill_id = adjusted_id
                        confidence = adjusted_conf

            detected_intents.append(sub_task.intent)
            reasoning_parts.append(f"Step {i}: '{sub_task.intent}' → {skill_id} ({confidence:.0%})")

            step_number = len(steps) + 1
            step_id = str(uuid.uuid4())[:8]

            # Determine dependencies based on execution mode
            dependencies, can_parallel = self._determine_dependencies(
                step_number, sub_task, execution_mode, last_step_id
            )

            # Classify step type and resolve files
            classified_type = self._classify_step_type(sub_task.intent, sub_task.query)
            source_files = self._resolve_step_files(skill_id)
            risk = self._estimate_risk(classified_type, sub_task.intent)

            steps.append(
                ExecutionStep(
                    step_id=step_id,
                    step_number=step_number,
                    skill_id=skill_id,
                    intent=sub_task.intent,
                    original_query_segment=sub_task.original_intent or sub_task.query,
                    input_query=contextualized_query,
                    output_as=f"step_{step_number}_result",
                    status=StepStatus.PENDING,
                    dependencies=dependencies,
                    can_parallel=can_parallel,
                    step_type=classified_type,
                    estimated_risk=risk,
                    estimated_file_count=len(source_files),
                    source_files=source_files,
                    confidence=float(confidence),
                )
            )
            last_step_id = step_id

        # Apply pattern-specific step adjustments; verifier_skill_id is only
        # consumed (and validated) by the ADVERSARIAL branch of _apply_pattern.
        steps = self._apply_pattern(steps, workflow_pattern, original_query, verifier_skill_id)

        # Agent squad path: replace sub-task steps with squad steps when the
        # pattern is squad-oriented and an IntentAnalysis is present in metadata.
        squad: Any | None = None
        if workflow_pattern in (
            WorkflowPattern.AGENT_SQUAD,
            WorkflowPattern.DEBATE,
            WorkflowPattern.RED_TEAM,
        ):
            analysis = (metadata or {}).get("intent_analysis")
            if analysis is not None:
                steps, squad = self._build_squad_steps(analysis, workflow_pattern)
                # v7.3.6 fix (Round 4 P2): regenerate reasoning from the
                # squad's actual skill assignments. Before this, reasoning
                # was built from the standard-path routing (which runs
                # first and produces e.g. "Step 1: 设计微服务架构 →
                # mattpocock/grill-me (99%)"), but then steps got replaced
                # by squad steps whose skill_id came from skill_composer
                # (often "fallback-llm" when role-keyword matching found
                # nothing). Result: Reasoning section showed real skills,
                # Execution Summary showed fallback-llm — confusing.
                reasoning_parts = self._build_squad_reasoning(steps, squad)

        plan_metadata = dict(metadata or {})
        if squad is not None:
            plan_metadata["agent_squad"] = squad.to_dict()

        return ExecutionPlan(
            plan_id=str(uuid.uuid4())[:12],
            original_query=original_query,
            steps=steps,
            detected_intents=detected_intents,
            reasoning="; ".join(reasoning_parts)
            if reasoning_parts
            else "No decomposition reasoning",
            created_at=datetime.now(UTC).isoformat(),
            status=PlanStatus.PENDING,
            execution_mode=execution_mode,
            workflow_pattern=workflow_pattern,
            metadata=plan_metadata,
        )

    def _detect_execution_mode(
        self,
        original_query: str,
        sub_tasks: list[Any],
    ) -> ExecutionMode:
        """Detect if parallel execution should be used.

        Args:
            original_query: The user's original query
            sub_tasks: List of decomposed sub-tasks

        Returns:
            ExecutionMode (SEQUENTIAL, PARALLEL, or MIXED)
        """
        query_lower = original_query.lower()

        # Check for explicit parallel keywords
        has_parallel_keyword = any(kw in query_lower for kw in PARALLEL_KEYWORDS)

        # Check for sequential keywords
        has_sequential_keyword = any(kw in query_lower for kw in SEQUENTIAL_KEYWORDS)

        # Multiple tasks without explicit sequence = parallel
        if len(sub_tasks) > 1 and has_parallel_keyword:
            return ExecutionMode.PARALLEL

        if len(sub_tasks) > 1 and not has_sequential_keyword:
            # Default to PARALLEL for multiple independent tasks
            return ExecutionMode.PARALLEL

        return ExecutionMode.SEQUENTIAL

    def _determine_dependencies(
        self,
        step_number: int,
        sub_task: Any,
        execution_mode: ExecutionMode,
        previous_step_id: str | None = None,
    ) -> tuple[list[str], bool]:
        """Determine dependencies and parallel capability for a step.

        Args:
            step_number: The step's position in the final plan (1-indexed)
            sub_task: The SubTask object
            execution_mode: The detected execution mode
            previous_step_id: The step_id of the last successfully added step,
                              if any. Used to create valid dependency references.

        Returns:
            Tuple of (dependencies list, can_parallel bool)
        """
        if execution_mode == ExecutionMode.SEQUENTIAL:
            # Sequential: each step depends on the previous actual step
            if step_number > 1 and previous_step_id is not None:
                return [previous_step_id], False
            return [], True

        if execution_mode == ExecutionMode.PARALLEL:
            # Parallel: no dependencies (all can run together)
            return [], True

        # MIXED mode: infer from task description
        # Check for dependency indicators in the intent
        intent_lower = sub_task.intent.lower()
        has_dependency = any(indicator in intent_lower for indicator in DEPENDENCY_INDICATORS)

        if has_dependency and step_number > 1 and previous_step_id is not None:
            return [previous_step_id], False

        return [], True

    # ── Pattern-aware plan generation ────────────────────────────────────────

    @staticmethod
    def _pattern_to_execution_mode(
        pattern: WorkflowPattern,
        detected_mode: ExecutionMode,
    ) -> ExecutionMode:
        """Map workflow pattern to execution mode.

        Patterns drive the high-level structure; execution_mode controls
        how the agent executor interprets dependencies.

        Only override the detected mode when the pattern explicitly demands
        it.  SEQUENTIAL (the default) preserves legacy keyword-based
        detection so existing tests and callers keep their behaviour.
        """
        if pattern == WorkflowPattern.SEQUENTIAL:
            return detected_mode
        if pattern in (WorkflowPattern.PARALLEL, WorkflowPattern.FAN_OUT):
            return ExecutionMode.PARALLEL
        if pattern == WorkflowPattern.ADVERSARIAL:
            # Adversarial runs sequentially (execute → verify)
            return ExecutionMode.SEQUENTIAL
        if pattern == WorkflowPattern.LOOP_UNTIL_DRY:
            return ExecutionMode.SEQUENTIAL
        if pattern == WorkflowPattern.TOURNAMENT:
            return ExecutionMode.PARALLEL
        if pattern == WorkflowPattern.PROMPT_CHAIN:
            # Prompt chain runs sequentially — each prompt depends on prior output
            return ExecutionMode.SEQUENTIAL
        if pattern in (
            WorkflowPattern.AGENT_SQUAD,
            WorkflowPattern.DEBATE,
            WorkflowPattern.RED_TEAM,
        ):
            # Squad-oriented patterns respect their own execution order
            return ExecutionMode.SEQUENTIAL
        return detected_mode

    def _apply_pattern(
        self,
        steps: list[ExecutionStep],
        pattern: WorkflowPattern,
        original_query: str,
        verifier_skill_id: object = DEFAULT_VERIFIER_SKILL_ID,
    ) -> list[ExecutionStep]:
        """Apply workflow pattern to step list.

        May modify dependencies, can_parallel flags, or append
        synthetic steps (e.g. synthesise for FAN_OUT, verify for ADVERSARIAL).
        """
        if pattern == WorkflowPattern.FAN_OUT:
            return self._apply_fan_out(steps, original_query)
        if pattern == WorkflowPattern.ADVERSARIAL:
            return self._apply_adversarial(steps, original_query, verifier_skill_id)
        if pattern == WorkflowPattern.PARALLEL:
            return self._apply_parallel(steps)
        if pattern == WorkflowPattern.LOOP_UNTIL_DRY:
            return self._apply_loop_until_dry(steps, original_query)
        if pattern == WorkflowPattern.TOURNAMENT:
            return self._apply_tournament(steps, original_query)
        # SEQUENTIAL: nothing to change
        return steps

    def _build_squad_steps(
        self,
        analysis: Any,
        workflow_pattern: WorkflowPattern,
    ) -> tuple[list[ExecutionStep], AgentSquad]:
        """Build ExecutionStep list from an agent squad for squad-oriented patterns."""
        from vibesop.core.models import IntentAnalysis

        if not isinstance(analysis, IntentAnalysis):
            analysis = IntentAnalysis.model_validate(analysis)

        squad = self._squad_composer_instance.compose(analysis)
        global_skills = self._collect_global_skills()
        squad = self._skill_composer_instance.compose_for_squad(squad, global_skills)

        step_by_id = {s.step_id: s for s in squad.steps}
        execution_steps: list[ExecutionStep] = []

        for idx, step_id in enumerate(squad.execution_order, start=1):
            squad_step = step_by_id[step_id]
            dependencies = [dep_id for dep_id in squad_step.input_from if dep_id in step_by_id]

            execution_steps.append(
                ExecutionStep(
                    step_id=squad_step.step_id,
                    step_number=idx,
                    skill_id=squad_step.skill_ids[0] if squad_step.skill_ids else "fallback-llm",
                    intent=f"{squad_step.role_id}: {workflow_pattern.value}",
                    original_query_segment="",
                    input_query="",
                    output_as=f"step_{idx}_result",
                    status=StepStatus.PENDING,
                    dependencies=dependencies,
                    can_parallel=len(dependencies) == 0,
                    step_type=self._infer_step_type(squad_step.role_id),
                    estimated_risk=squad_step.trust_level.value,
                    estimated_file_count=0,
                    source_files=[],
                    assigned_role=squad_step.role_id,
                    agent_squad_id=squad.squad_id,
                    role_skills=squad_step.skill_ids,
                    confidence=(
                        # structurally mandated, not routing-derived — but only
                        # when a real skill was assigned; an empty assignment
                        # falls back to "fallback-llm" and must stay at 0.0 so
                        # ambiguous_only confirmation is not silently skipped.
                        0.99 if squad_step.skill_ids else 0.0
                    ),
                )
            )

        return execution_steps, squad

    def _build_squad_reasoning(
        self,
        steps: list[ExecutionStep],
        squad: Any,  # noqa: ARG002
    ) -> list[str]:
        """Generate reasoning strings that match the squad's actual skill assignments.

        v7.3.6 addition (Round 4 P2 fix). Before this, ``plan.reasoning`` was
        built from the standard routing path (which runs first and produces
        e.g. "Step 1: '设计微服务架构' → mattpocock/grill-me (99%)"), then the
        squad path replaced ``steps`` with squad-composed steps whose
        ``skill_id`` came from ``SkillComposer`` (often ``"fallback-llm"``
        when role-keyword matching found nothing).

        Result: ``Reasoning`` section showed real skills, ``Execution Summary``
        section showed ``fallback-llm`` — confusing and inconsistent.

        This method rebuilds reasoning from the FINAL squad steps so both
        sections stay in sync. Each entry follows the same format as the
        standard path::

            Step {n}: '{role}' → {skill_id} (squad)

        The trailing ``(squad)`` tag distinguishes squad-assigned skills
        from routing-derived ones in the reasoning string.
        """
        reasoning_parts: list[str] = []
        for step in steps:
            role = getattr(step, "assigned_role", "") or f"step-{step.step_number}"
            skill = step.skill_id or "fallback-llm"
            # Show top role_skill if available — gives users a hint of the
            # full allowlist beyond the primary skill_id.
            role_skills = getattr(step, "role_skills", None) or []
            extras = f" [+{len(role_skills) - 1} more]" if len(role_skills) > 1 else ""
            reasoning_parts.append(f"Step {step.step_number}: '{role}' → {skill}{extras} (squad)")
        return reasoning_parts

    def _collect_global_skills(self) -> list[dict[str, Any]]:
        """Collect all available skills as dicts for SkillComposer."""
        skills: list[dict[str, Any]] = []

        # Try router's skill_loader
        skill_loader = self._router.get_skill_loader()
        if skill_loader is not None:
            try:
                discovered = getattr(skill_loader, "discover_all", lambda: {})()
                for skill_id, loaded in discovered.items():
                    skills.append(self._loaded_skill_to_dict(skill_id, loaded))
            except Exception as e:
                logger.debug("Failed to collect global skills: %s", e)

        return skills

    @staticmethod
    def _loaded_skill_to_dict(skill_id: str, loaded: Any) -> dict[str, Any]:
        """Convert a LoadedSkill-like object to a plain dict."""
        metadata = getattr(loaded, "metadata", None) or {}
        return {
            "id": skill_id,
            "skill_id": skill_id,
            "name": getattr(metadata, "name", skill_id),
            "description": getattr(metadata, "description", ""),
            "intent": getattr(metadata, "intent", ""),
            "tags": getattr(metadata, "tags", None) or [],
            "capabilities": getattr(metadata, "capabilities", None) or [],
            "triggers": getattr(metadata, "triggers", None) or [],
        }

    @staticmethod
    def _infer_step_type(role_id: str) -> str:
        """Map a squad role to a step type."""
        mapping: dict[str, str] = {
            "architect": "analysis",
            "implementer": "implementation",
            "reviewer": "review",
            "tester": "test",
            "red_team": "security",
            "debater": "analysis",
            "orchestrator": "analysis",
            "documenter": "document",
            "operator": "deploy",
        }
        return mapping.get(role_id, "implementation")

    def _apply_fan_out(
        self,
        steps: list[ExecutionStep],
        original_query: str,
    ) -> list[ExecutionStep]:
        """FAN_OUT: all sub-tasks parallel, then synthesise step."""
        if len(steps) <= 1:
            return steps

        # Clear dependencies so all run in parallel
        for step in steps:
            step.dependencies = []
            step.can_parallel = True

        # Append a synthesise step
        synthesise_step = ExecutionStep(
            step_id=str(uuid.uuid4())[:8],
            step_number=len(steps) + 1,
            skill_id="builtin/slash-orchestrate",  # meta skill for synthesis
            intent="综合所有并行步骤的结果",
            original_query_segment=original_query,
            input_query=(
                "综合以下并行分析的结果，给出统一结论:\n"
                + "\n".join(f"- 步骤 {s.step_number} ({s.skill_id}): {s.intent}" for s in steps)
            ),
            output_as="synthesis_result",
            status=StepStatus.PENDING,
            dependencies=[s.step_id for s in steps],
            can_parallel=False,
            confidence=0.99,  # pattern-mandated step, not routing-derived
        )
        steps.append(synthesise_step)
        return steps

    @staticmethod
    def _apply_adversarial(
        steps: list[ExecutionStep],
        original_query: str,
        verifier_skill_id: object = DEFAULT_VERIFIER_SKILL_ID,
    ) -> list[ExecutionStep]:
        """ADVERSARIAL: execute steps, then verify.

        Appends a verification step that depends on ALL original steps and
        carries the original request, per-step type / expected output /
        requirements, and itemized-evidence acceptance rules.
        """
        resolved_verifier = _validate_verifier_skill_id(verifier_skill_id)
        if not steps:
            return steps

        # Steps run sequentially (existing dependency chain)
        # Append a verify step that depends on all previous steps
        verify_step = ExecutionStep(
            step_id=str(uuid.uuid4())[:8],
            step_number=len(steps) + 1,
            skill_id=resolved_verifier,
            intent="独立验证执行结果",
            original_query_segment=original_query,
            input_query=(
                "验收以下步骤的执行结果。原始需求:\n"
                f"{original_query}\n\n"
                "待验收步骤:\n"
                + "\n".join(
                    f"- 步骤 {s.step_number} ({s.skill_id}, 类型: {s.step_type or 'implementation'})"
                    f": {s.intent}\n  预期产出: {s.output_as}"
                    for s in steps
                )
                + "\n\n验收要求:\n"
                "1. 逐项核对每个步骤的预期产出，给出对应证据（文件、日志、测试输出或实际状态），"
                "不得以代理自述代替证据\n"
                "2. 缺证据标 blocked，实际失败标 failed，只有全部满足才标 passed\n"
                "3. 仅做验收：不得修改实现，不得运行未获授权的部署，不得默认通过，"
                "不得将计划标记为完成"
            ),
            output_as="verification_result",
            status=StepStatus.PENDING,
            dependencies=[s.step_id for s in steps],
            can_parallel=False,
            is_verification_step=True,  # Mark as verification step for Phase 2
            trust_level=TrustLevel.QUARANTINE,  # Verifier runs in quarantine mode
            confidence=0.99,  # pattern-mandated verifier, not routing-derived
        )
        steps.append(verify_step)
        return steps

    def _apply_parallel(self, steps: list[ExecutionStep]) -> list[ExecutionStep]:
        """PARALLEL: clear dependencies so all steps run concurrently."""
        for step in steps:
            step.dependencies = []
            step.can_parallel = True
        return steps

    def _apply_loop_until_dry(
        self,
        steps: list[ExecutionStep],
        _original_query: str,
    ) -> list[ExecutionStep]:
        """LOOP_UNTIL_DRY: mark steps for iterative refinement."""
        for step in steps:
            step.loop_iteration = 0
        # Steps run sequentially; the WorkflowEngine will handle the loop logic
        return steps

    def _apply_tournament(
        self,
        steps: list[ExecutionStep],
        original_query: str,
        num_contestants: int = 3,
    ) -> list[ExecutionStep]:
        """TOURNAMENT: create N contestant copies + judge step."""
        if not steps:
            return steps

        tournament_steps: list[ExecutionStep] = []

        # Create contestant copies for each original step
        for step in steps:
            for i in range(num_contestants):
                contestant = step.model_copy(
                    update={
                        "step_id": str(uuid.uuid4())[:8],
                        "step_number": len(tournament_steps) + 1,
                        "intent": f"{step.intent} (contestant {i + 1})",
                        "output_as": f"contestant_{i + 1}_step_{step.step_number}_result",
                        "dependencies": [],
                        "can_parallel": True,
                        "contestant_index": i,
                        "trust_level": TrustLevel.TRUSTED,
                    }
                )
                tournament_steps.append(contestant)

        # Append judge step
        contestant_ids = [s.step_id for s in tournament_steps]
        judge_step = ExecutionStep(
            step_id=str(uuid.uuid4())[:8],
            step_number=len(tournament_steps) + 1,
            skill_id="builtin/slash-orchestrate",
            intent="评估所有方案并选出最优解",
            original_query_segment=original_query,
            input_query=(
                f"评估以下 {num_contestants} 个方案，选出最优解:\n"
                + "\n".join(
                    f"- 方案 {s.contestant_index is not None and s.contestant_index + 1}: {s.intent}"
                    for s in tournament_steps
                )
            ),
            output_as="tournament_result",
            status=StepStatus.PENDING,
            dependencies=contestant_ids,
            can_parallel=False,
            is_verification_step=True,
            trust_level=TrustLevel.QUARANTINE,
            confidence=0.99,  # pattern-mandated judge, not routing-derived
        )
        tournament_steps.append(judge_step)
        return tournament_steps

    def _build_step_query(
        self,
        _original_query: str,
        sub_task_query: str,
        step_number: int,
        previous_steps: list[ExecutionStep],
    ) -> str:
        """Build contextualized query for a step.

        v1: Simple prefix-based context passing.
        Each step gets the original query plus a note about previous steps.
        """
        if step_number == 1:
            return sub_task_query

        # Reference previous steps
        prev_refs = []
        for prev in previous_steps[-2:]:  # Reference last 2 steps max
            prev_refs.append(f"- {prev.intent} (completed)")

        context = "\n".join(prev_refs)
        return f"{sub_task_query}\n\nContext from previous steps:\n{context}"
