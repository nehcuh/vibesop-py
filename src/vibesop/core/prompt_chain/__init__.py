"""Feature Phase Chain & Container Validator — 多阶段功能脚手架提示词链与容器验证。

包含两个组件：
- :class:`FeaturePhaseChainGenerator` — 扇出诊断 + 生成分阶段功能提示词文件
- :class:`ContainerValidator` — 在 Linux 容器内端到端验证 VibeSOP 功能

注意：基于 ``ExecutionPlan`` 的通用提示词链生成器为
``vibesop.core.orchestration.prompt_chain_generator.PromptChainGenerator``。

公共 API：
    from vibesop.core.prompt_chain import FeaturePhaseChainGenerator, ContainerValidator
"""

from __future__ import annotations

from typing import Any

from vibesop.core.prompt_chain.generator import (
    DiagnosisReport,
    FeaturePhaseChainGenerator,
    PhasePrompt,
)
from vibesop.core.prompt_chain.validator import (
    ContainerValidator,
    ValidationReport,
)

__all__ = [
    "ContainerValidator",
    "DiagnosisReport",
    "FeaturePhaseChainGenerator",
    "PhasePrompt",
    "ValidationReport",
]


def __getattr__(name: str) -> Any:
    if name == "PromptChainGenerator":
        import warnings

        warnings.warn(
            "vibesop.core.prompt_chain.PromptChainGenerator has been renamed to "
            "FeaturePhaseChainGenerator (scheduled for alias removal in 9.0). "
            "For ExecutionPlan-based prompt chains, import "
            "vibesop.core.orchestration.prompt_chain_generator.PromptChainGenerator.",
            DeprecationWarning,
            stacklevel=2,
        )
        return FeaturePhaseChainGenerator
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
