"""Single-source archival deprecation registry for heavy orchestration modules (ADR-007).

VibeSOP delegates multi-agent runtime execution to host coding agents
(Claude Code, Codex, Grok Build, Pi, OpenCode, Orca) and retains thin
deterministic primitives (Task-to-Skill adaptation, ``PlanTracker`` ledger,
default-deny verification predicates, and role-scoped skill allowlists).
"""

from __future__ import annotations

import warnings

ARCHIVED_ORCHESTRATION_MODULES: frozenset[str] = frozenset(
    {
        "vibesop.core.orchestration.workflow_engine",
        "vibesop.core.orchestration.tournament",
        "vibesop.core.orchestration.reorchestrator",
        "vibesop.core.orchestration.collaboration_protocol",
        "vibesop.core.orchestration.agent_squad_composer",
        "vibesop.core.orchestration.agent_capability",
        "vibesop.core.orchestration.role_templates",
        "vibesop.core.orchestration.parallel_scheduler",
        "vibesop.core.orchestration.commands",
        "vibesop.core.orchestration.verifier",
        "vibesop.core.prompt_chain",
        "vibesop.core.prompt_chain.generator",
        "vibesop.core.prompt_chain.validator",
    }
)


def warn_archived_orchestration(symbol: str, replacement: str) -> None:
    """Emit a uniform DeprecationWarning for archived heavy-orchestration APIs (ADR-007)."""
    warnings.warn(
        f"{symbol} is archived/deprecated per ADR-007 and scheduled for removal in 9.0. "
        f"{replacement}",
        DeprecationWarning,
        stacklevel=3,
    )


__all__ = ["ARCHIVED_ORCHESTRATION_MODULES", "warn_archived_orchestration"]
