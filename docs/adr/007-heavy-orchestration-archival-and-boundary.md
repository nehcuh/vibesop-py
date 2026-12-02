# ADR 007: 重编排模块正式归档与能力边界（独立对抗辩论决议）

**Date**: 2026-12-01
**Status**: implemented (on `refactor/arch-entropy-governance`)
**Version**: 8.10.0

## Context

在 [ADR-006](006-architecture-entropy-and-routing-consolidation.md) 待确认事项 #1 中，核心问题是：随着普通编程智能体（Claude Code / Codex / Grok Build / Kimi Code / Pi / OpenCode / Cursor）及外部编排器（Orca）逐步原生支持子智能体与工具循环，VibeSOP 中约 **11.5k LOC** 的 `core/orchestration/` + `core/prompt_chain/` 应当整体归档还是分层保留？

我们组织了两名独立对抗辩手（**Debater A：主张全面归档** vs **Debater B：主张反归档并识别普通编程 Agent 的真实短板**）对真实源码调用链、git 热点、CLI/Hook 接线和宿主能力进行证据核查，最终高度收敛为**三层精准切分方案**。

## Adversarial Debate Findings（对抗辩论核心证据）

### 普通编程 Agent 已经做得很好（VibeSOP 无法在宿主外竞争的部分）
- **实时多智能体执行循环与重规划**：宿主拥有真实文件系统、bash、git diff 和完整上下文窗口；而 VibeSOP 进程外的 `WorkflowEngine`、`TournamentRunner`（截断 `output[:1000]` 裸 `json.loads`）、`Reorchestrator`（仅看 `output[:500]`）、`AgentSquadComposer` / `RoleToPlatformMapper`（硬编码平台刻板印象，自 2026-06 冻结）和 `PlanCommandHandler`（零生产调用方）不仅无工具执行循环，而且在真实 Hook/CLI 链路中 **0 调用**，却占据了全仓最高的代码维护热点。
- **内置项目脚手架误打包进核心库**：`core/prompt_chain/generator.py`（已重命名为 `FeaturePhaseChainGenerator`）硬编码 VibeSOP 自身 0–6 期开发路线图且 `diagnose()` 为空桩；`core/prompt_chain/validator.py` 实为 VibeSOP 自己的 Docker 端到端自测脚本。

### 普通编程 Agent 仍然系统性做不好（VibeSOP 必须保留的护城河）
1. **默认拒绝的确定性验收门禁（反奉承/反口头过关）**：普通 Agent 习惯在同一上下文里自证完成。VibeSOP 的纯函数默认拒绝谓词（`is_acceptance_failure` / `is_verified_success`）、`builtin/verify-result`（机器证据优先于模型自述）以及 `PlanBuilder` 的 `execution_ready=False` fail-closed 拦截具有真实跨宿主价值。
2. **跨进程可审计 `.vibe/` 状态账本与 DAG 可观测性**：Agent 内置 TODO 随会话消失；`PlanTracker`（`.vibe/execution_plans.jsonl` 跨进程锁）支撑 `vibe plan`、`dag_rebuilder.py` 与 Dashboard `GET /api/orchestration/dag`（6 个活跃生产调用方）。
3. **异构宿主适配与防过度拆解护栏**：Kimi Code / Pi / OpenCode / Cursor 缺乏一致的原生子智能体与技能裁剪能力。`LightweightRouter`、单任务 `UnifiedRouter.route()`、`patterns.py` + `parallel_intent.py`（防误拆并行）、`skill_composer.py`（`ROLE_DEFAULT_SKILLS` 角色技能白名单，防 R8 上下文膨胀）和 `cross_cutting.py`（`vibe workflows`）继续为所有宿主提供可复用原语。

## Decision（三层边界与执行路径）

### Tier 1 — 保留为确定性核心原语（Keep）
- 技能适配与安全供给：`UnifiedRouter.route()`、`LightweightRouter`、`TriageService`/`TriageCache`/`TriageCircuitBreaker`、`CandidateManager`/`SkillLoader`/`ExternalSkillLoader`、`SkillInjector`/`runtime_scan.py`
- 账本与验收：`PlanTracker`、确定性默认拒绝谓词（`is_acceptance_failure` / `is_verified_success`）、`builtin/verify-result`、`patterns.py`、`parallel_intent.py`、`skill_composer.py`（角色技能白名单）、`cross_cutting.py`、`callbacks.py`、`summary.py`

### Tier 2 — 收缩为显式 Opt-In 建议层（Slim & Opt-In Only）
- `TaskDecomposer`、`MultiIntentDetector`、`PlanBuilder`、`PlanExecutor`、`core/orchestration/prompt_chain_generator.py`（唯一标准 `PromptChainGenerator`）
- 仅在用户显式调用 `vibe orchestrate` 或显式传入 `orchestrate=True` / `plan_annotator` 时触发，**永不侵入默认子智能体/Hook 热路径**。

### Tier 3 — 正式归档与弃用（8.8.0 冻结边界 + `DeprecationWarning` → 9.0 移除/迁出）
以下重编排运行时模块正式标记归档，禁止新增任何来自 `hooks/`、`adapters/`、`core/routing/` 或 `cli/` 的引用（由 CI 守卫 `TestArchivedOrchestrationBoundaryInvariants` 机器强制执行），并在实例化时发出 `DeprecationWarning`：

| 归档模块 | 归档符号 | 替代方案 / 9.0 处置 |
|---|---|---|
| `core/orchestration/workflow_engine.py` | `WorkflowEngine` | 交由宿主 Agent 原生工具循环或 Orca 执行；9.0 移除 |
| `core/orchestration/tournament.py` | `TournamentRunner` | 交由宿主原生并行探索 + 确定性测试裁决；9.0 移除 |
| `core/orchestration/reorchestrator.py` | `Reorchestrator` | 交由宿主原生 ReAct 工具循环；9.0 移除 |
| `core/orchestration/collaboration_protocol.py` | `CollaborationProtocol` / `SequentialProtocol` / `ParallelProtocol` / `ReviewGateProtocol` / `DebateProtocol` | 交由宿主多 Agent 协作；9.0 移除 |
| `core/orchestration/agent_squad_composer.py` | `AgentSquadComposer` | 单任务适配请用 `LightweightRouter` + `infer_skills_for_role`；9.0 移除 |
| `core/orchestration/agent_capability.py` | `RoleToPlatformMapper` | 不在进程外静态指派宿主平台；9.0 移除 |
| `core/orchestration/role_templates.py` | `ROLE_PROMPTS` / `render_role_prompt` | 由技能 `SKILL.md` 承担规范；9.0 移除 |
| `core/orchestration/parallel_scheduler.py` | `ParallelScheduler` | 交由宿主并发子智能体；9.0 移除 |
| `core/orchestration/commands.py` | `PlanCommandHandler` | 零生产调用方；9.0 移除 |
| `core/orchestration/verifier.py` | `VerifierAgent` | 纯文本 LLM 打分已被 `builtin/verify-result` 与机器证据门禁取代；9.0 移除 |
| `core/prompt_chain/` | `FeaturePhaseChainGenerator`, `ContainerValidator` | 前者为内部硬编码脚手架（9.0 移除），后者迁至 `scripts/` 作为仓库自测脚本 |

## Consequences

- **Easier**: 新需求不再向 ~6k+ LOC 的重编排死区堆叠代码；CI 架构守卫自动阻断新调用回流；工程精力 100% 聚焦在**跨宿主任务→技能精准适配、跨进程高命中缓存、确定性验收与 `.vibe/` 账本**。
- **Backward Compatibility**: 8.8.0 保留 1 个版本的兼容与 `DeprecationWarning`，全部现有测试、Dashboard 和 CLI 子命令零破坏；9.0 按本 ADR 清理列表物理删除/迁出。
