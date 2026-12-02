# Canonical Implementations Guide（「做什么用哪个」权威实现表）

> **Version**: 8.10.0
> **Last Updated**: 2026-11-30
> **Authority**: Single source of truth for contributors and AI Agents working on VibeSOP.
> **Enforcement**: Every row below is machine-verified by [`tests/architecture/test_architecture_invariants.py`](../../tests/architecture/test_architecture_invariants.py).

When implementing a feature or fixing a bug in VibeSOP, **always reuse the canonical implementation listed here** instead of writing a parallel helper, private copy, or hardcoded list. Run `uv run pytest tests/architecture/test_architecture_invariants.py` before opening a PR to verify all architectural guardrails pass.

---

## 1. 「做什么用哪个」权威实现表

| 业务概念 / 做什么 | 权威标准实现（模块与符号） | 禁止 / 已弃用的替代方案 | 机器防回归守卫 |
|---|---|---|---|
| **Query 归一化（路由缓存 / 任务标识）** | `vibesop.core.observability.task_id.normalize_query` | 不要手写 `re.sub` / `.strip().lower()` 归一化；不要在 `TriageCache` 外另造缓存键归一化 | `TestQueryNormalizationSingleSource` |
| **Query 归一化（未命中计数聚合）** | `vibesop.core.skills.miss_counter.normalize_miss_query` | 不要在 tracker 中自写正则清洗 | `TestQueryNormalizationSingleSource` |
| **跨进程 AI Triage 缓存（L1 精确 + L2a 词法近似 + L2b 可选语义 + 统计）** | `vibesop.core.routing.triage_cache.TriageCache`（经 `TriageService(storage_dir=...)` 接线；L2b 可选向量语义缓存复用 `encode_texts` + `LocalVectorStore` + `cosine_similarity_vectors`，无 `[semantic]` 时 0 开销 fail-open） | **已弃用（9.0 移除）**：`vibesop.core.routing.cache.CacheManager`（不得再接入 `RouterFactory` / `UnifiedRouter`） | `TestCacheWiringInvariants` + `TestUnifiedEmbeddingBackendAndVectorStoreInvariants` |
| **缓存目录路径解析** | `vibesop.utils.helpers.get_cache_path(project_root)` → `<root>/.vibe/cache` | 不要拼接 `.vibe/.vibe/cache` 或硬编码字符串路径 | `TestCacheWiringInvariants` |
| **任务拆解候选技能召回 / 词法排序** | `vibesop.core.routing.lexical_recall.bm25_recall`（配 `fuse_rankings` / `lexical_tokens`） | 不要在 `UnifiedRouter` 或编排层手写 `cjk_keywords` 打分循环 | `TestDecompositionSkillRecallInvariants` |
| **向量 / 语义检索候选文本投影** | `vibesop.core.matching.tokenizers.candidate_search_text(candidate)` | 不要各写各的 `_candidate_text` / `_candidate_to_text` 遗漏 `name` / `triggers` / `keywords` / `scenarios` | `TestCandidateSearchTextAndCliJsonInvariants` |
| **中英混合 / 多语种 Bigram 分词** | `vibesop.core.matching.tokenizers.tokenize_cjk_bigrams`（通用分词用 `tokenize`） | **已弃用（9.0 移除）**：`CachedTokenizer`；不要在 matcher 或 `_layers.py` 中手写 CJK 正则分词 | `TestMatcherIdfAndTokenizerInvariants` |
| **小技能池 IDF 锚点守卫（`KeywordMatcher` / `TFIDFMatcher`）** | `vibesop.core.matching.idf.IDFTable.build_for_anchor_gate(candidates, anchor_min)` | 不要在 `strategies.py` 中直接调用 `IDFTable.build()`（会在 `N=2..7` 池下静默归零匹配） | `TestMatcherIdfAndTokenizerInvariants` |
| **Embedding 统一后端加载与编码（FastEmbed / SentenceTransformer）** | `vibesop.core.embedding_loader.encode_texts` / `get_cached_fastembed_model` / `get_cached_sentence_transformer`（线程安全进程级单飞单例，统一模型常量 `DEFAULT_EMBEDDING_MODEL`） | 禁止在 `embedding_loader.py` 之外直接导入 `fastembed` 或 `sentence_transformers`；禁止调用无缓存 `load_sentence_transformer` | `TestEmbeddingSingletonAndCosineSingleSource` + `TestUnifiedEmbeddingBackendAndVectorStoreInvariants` |
| **本地持久化密集向量存储（`.npz`）** | `vibesop.core.vector_store.LocalVectorStore`（线程安全、`<target>.lock` 跨进程锁、per-PID 原子替换、`model_id` 失效与 fail-open） | 禁止在 `vector_store.py` 之外直接调用 `np.savez` 或手写共享 `.npz.tmp` | `TestUnifiedEmbeddingBackendAndVectorStoreInvariants` |
| **密集向量余弦相似度** | `vibesop.core.matching.similarity.cosine_similarity_vectors(a, b)` | 不要在任何其他模块重新定义 `def _cosine` / `def _cosine_similarity` | `TestEmbeddingSingletonAndCosineSingleSource` |
| **显式技能点名解析（`/skill`、`@skill`、`!skill`、`use`/`调用`）** | `vibesop.core.routing.explicit_layer.extract_explicit_skill_token` & `check_explicit_override` | 不要在 `IntentInterceptor` 或 `patterns.py` 中维护独立正则（`EXPLICIT_SKILL_PATTERNS` 仅做兼容重导出） | `TestExplicitSkillParsingSingleSource` |
| **管理类技能识别（禁止被语义层误路由 / 误编排）** | `vibesop.core.matching.strategies.is_management_skill_id(skill_id)` | 不要在 `plan_builder.py` 等处硬编码 `_MANAGEMENT_SKILL_IDS` 集合 | `TestSubAgentAndOrchestrationContractInvariants` |
| **查询级 vs 项目级技能推荐** | 查询推荐：`vibesop.integrations.skill_recommender.QuerySkillRecommender`；项目分析推荐：`vibesop.core.skills.recommender.ProjectSkillRecommender` | 不要把合成 `[RECOMMENDED]` / `[DISCOVER]` 备选喂给 `MultiIntentDetector` | `TestRecommenderAndMultiIntentInvariants` |
| **子智能体单任务技能适配入口** | `vibesop.core.routing.lightweight_api.LightweightRouter`（默认 `orchestrate=None`，未传 `plan_annotator` 时走单任务 `router.route(..., record_telemetry=False)`）或 CLI `vibe route "<query>" --json --minimal` | 未传 `plan_annotator` 时不要默认走 `orchestrate()` 误报 plan blocked；`get_llm_for_understanding()` 禁止 `console.print()` | `TestSubAgentAndOrchestrationContractInvariants` + `TestCandidateSearchTextAndCliJsonInvariants` |
| **路由器配置动态更新与 LLM 统一解析** | 改配置：`router.routing_config = updated`（自动同步子服务、熔断器、Matcher 与降级器）；取 LLM：`router.resolve_llm()` | 不要绕过 `resolve_llm()` 直接读取 `router._llm`（会忽略 `llm_factory`），也不要双实例化 `ClassifierAgent` | `TestRouterConfigAndLLMWiringInvariants` |
| **AI Triage 跨进程熔断器** | `vibesop.core.routing.circuit_breaker.TriageCircuitBreaker(storage_dir=...)`（`.vibe/triage_breaker.json` + `.json.lock` + `atomic_writer`；只读检查用 `is_open()`） | 不要新建无 `storage_dir` 的生产熔断器，不要用 `can_execute()` 做只读诊断，不要裸写盘 | `TestCircuitBreakerPersistenceInvariants` |
| **原子文件写盘与跨进程锁** | 原子写：`vibesop.utils.atomic_writer.write_text` / `write_bytes`；跨进程锁：`vibesop.utils.file_lock.cross_process_lock`（新增状态文件锁统一命名为 `<target>.lock`） | 不要对共享缓存/状态文件使用裸 `Path.write_text()` 或共享固定 `.tmp` 路径 | `TestCandidateDiscoveryAndSafetyInvariants` + `TestCircuitBreakerPersistenceInvariants` |
| **技能发现与外部安全审计边界** | `vibesop.core.routing.candidate_manager.CandidateManager` + `vibesop.core.skills.loader.SkillLoader` + `vibesop.core.skills.external_loader.ExternalSkillLoader` | 不要在 `_build_search_paths()` 中硬编码外部根目录（`~/.claude/skills`、`~/.config/skills`、`~/.vibe/skills` 必须经由 `ExternalSkillLoader` 安全审计）；所有目录探测必须容错 `OSError` | `TestCandidateDiscoveryAndSafetyInvariants` |
| **编排角色默认技能映射** | `vibesop.core.orchestration.skill_composer.ROLE_DEFAULT_SKILLS` & `infer_skills_for_role(role_id)` | 不要在 `semantic_intent_analyzer.py` 等处复制 `_ROLE_SKILL_HINTS` 字典 | `TestOrchestrationSingleSourceInvariants` |
| **LLM 响应首 JSON 对象提取** | `vibesop.utils.json_extract.extract_first_json_object(content)` | 不要手写 `re.search(r"```...(\{.*?})")` 或不识字符串的 `depth += 1` 括号循环 | `TestOrchestrationSingleSourceInvariants` |
| **并行 vs 顺序意图关键词** | `vibesop.core.orchestration.patterns.PARALLEL_KEYWORDS` / `SEQUENTIAL_KEYWORDS`（严格互斥） | 不要把 `"after"`、`"and then"`、`"之后"` 等顺序词放入 `PARALLEL_KEYWORDS` | `TestSubAgentAndOrchestrationContractInvariants` |
| **Prompt 链生成器（执行计划 → Prompt 文件）** | `vibesop.core.orchestration.prompt_chain_generator.PromptChainGenerator`（唯一 `PromptChainGenerator` 契约名，已接 CLI） | **已重命名并归档（9.0 移除）**：`vibesop.core.prompt_chain.generator.FeaturePhaseChainGenerator`（`vibesop.core.prompt_chain.PromptChainGenerator` 仅留弃用别名至 9.0） | `TestExceptionsAndPublicExportsInvariants` |
| **重编排模块归档边界（ADR-007 三层边界）** | Tier 1 核心适配与 `.vibe/` 状态账本 / Tier 2 显式 Opt-In `orchestrate()` 接缝；归档清单见 `vibesop.core.orchestration._deprecation.ARCHIVED_ORCHESTRATION_MODULES` | **已归档并弃用（9.0 移除/迁出）**：`workflow_engine`、`tournament`、`reorchestrator`、`collaboration_protocol`、`agent_squad_composer`、`agent_capability`、`role_templates`、`parallel_scheduler`、`commands`（`PlanCommandHandler`）、`verifier`、`core/prompt_chain/`；禁止在 `hooks/`、`adapters/`、`core/routing/`、`cli/` 新增调用方 | `TestArchivedOrchestrationBoundaryInvariants` |
| **路由配置字段（已废弃死配置清理）** | `vibesop.core.config.manager.RoutingConfig`（继承 `TolerantConfig`，自动容忍旧配置文件中的未知键） | **已废弃移除**：`default_strategy` 与 `degradation_fallback_always_ask`（禁止重新添加无消费方的死配置项） | `TestExceptionsAndPublicExportsInvariants` |
| **自定义异常体系与公共导出** | `vibesop.core.exceptions`（权限异常用 `VibePermissionError`；核心规范模块均显式声明无重复 `__all__`） | 不要在 `core/exceptions.py:__all__` 中遮蔽 Python 内置异常（`PermissionError` 兼容别名仅保留至 9.0）；新增异常必须加入 `__all__` | `TestExceptionsAndPublicExportsInvariants` |
| **Magpie 本地网关 LLM Provider** | `vibesop.llm.magpie`（`discover_magpie_base_url`、`pick_magpie_triage_model`、`create_magpie_provider`、`read_magpie_port`；经 `vibesop.llm.factory` 注册为 `"magpie"`） | 禁止绕过回环守卫直接连接非回环 `VIBE_MAGPIE_URL`；不要在 `detect_provider_from_env()` 中隐式触发网络探测 | `TestMagpieGatewayAndPluginInvariants` |
| **Magpie 伴生 HTTP 网关（`vibe serve`）** | `vibesop.gateway.server`（`create_app`、`GatewayState`、`DEFAULT_HOST`、`DEFAULT_PORT`、`validate_bind_host`；复用 `LightweightRouter`、`SkillSecurityAuditor`、`PlanTracker`、`is_verified_success`、`is_acceptance_failure`） | 禁止在 `gateway/` 中复制平行路由、审计或计划核验实现；默认绑定必须为回环 `127.0.0.1` 且校验 `Host` 头与 `allowed_roots` | `TestMagpieGatewayAndPluginInvariants` |

---

## 2. 定位与边界速查

- **核心价值定位**：VibeSOP 是面向多宿主（Claude Code / Grok Build / Kimi Code / Pi / OpenCode）的 **任务到技能精准适配引擎（Task-to-Skill Adapter）+ 确定性验证与本地 `.vibe/` 状态账本**。
- **单任务 vs 多步编排**：宿主或子智能体只需要“识别该加载哪个技能”时，一律走 `LightweightRouter` / `UnifiedRouter.route()` / `vibe route --json --minimal`（单任务快速路径，受跨进程 `TriageCache` 与 `TriageCircuitBreaker` 保护）；只有显式要求多步计划编排时才走 `UnifiedRouter.orchestrate()`；ADR-007 归档的重编排模块禁止接入核心热路径。
- **决策与治理记录**：
  - 架构决策记录：[ADR-006](../adr/006-architecture-entropy-and-routing-consolidation.md) · [ADR-007（重编排归档与三层边界）](../adr/007-heavy-orchestration-archival-and-boundary.md) · [ADR-008（Magpie 网关插件双引擎架构）](../adr/008-magpie-gateway-plugin-architecture.md)
  - Magpie 插件集成文档：[magpie-plugin.md](../integrations/magpie-plugin.md)
  - 架构熵摸底、Bug 清单与前后对比表：[entropy-audit-and-task-pool.md](../governance/entropy-audit-and-task-pool.md)
  - 批次进度与审查闭环日志：[entropy-progress.md](../governance/entropy-progress.md)

---

## 3. 新增代码自检清单

1. **先查表再写代码**：涉及归一化、分词、相似度、缓存、熔断、显式点名、角色映射、JSON 提取或原子写盘时，先核对上表。
2. **禁止裸写共享状态**：`.vibe/` 下的跨进程文件一律使用 `atomic_writer` + `cross_process_lock(<target>.lock)` + fail-open。
3. **跑通架构守卫**：
   ```bash
   uv run pytest tests/architecture/test_architecture_invariants.py
   uv run ruff check . && uv run basedpyright --level error
   uv run python scripts/eval_routing.py --hermetic --check
   ```
