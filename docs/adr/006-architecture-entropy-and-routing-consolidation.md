# ADR 006: 架构熵治理、跨进程路由缓存收敛与子智能体适配契约

**Date**: 2026-11-30
**Status**: implemented (on `refactor/arch-entropy-governance`)
**Version**: 8.8.0

## Context

在对 VibeSOP 代码库进行深度架构摸底后，核心痛点集中在两条主线：

1. **Query → Skill 匹配正确率与跨进程缓存命中率低**：仓库存在 14+ 套割裂缓存（其中 `CacheManager` 在热路径完全死代码，`TriageCache` 因多轮对话前缀、标点/全半角未归一、全局 `candidates_hash` 失效而命中率极低，`TriageCircuitBreaker` 与 `KeywordMatcher._cache` 仅存内存），同时存在多处活跃逻辑 Bug（`_build_decomposition_skills`、`integrations/skill_recommender.py`、`explicit_layer.py`、`TFIDFMatcher`、`LevenshteinMatcher`、`PARALLEL_KEYWORDS` 等）。
2. **定位偏移与子智能体适配入口断裂**：在 Orca 与 Claude Code 已内置原生编排/子智能体能力的背景下，VibeSOP 内部维护了 4 套重叠意图/分类器，而真正面向子智能体的 `LightweightRouter` 却默认走重型 `orchestrate()` 且未注入 `plan_annotator`，导致子任务高频失败。

## Decisions

### D1. 统一 Query 归一化与两层跨进程 `TriageCache`（T1）
- 复用并收敛到两处标准归一化：`vibesop.core.observability.task_id.normalize_query`（路由缓存与任务标识）与 `vibesop.core.observability.miss_counter.normalize_miss_query`（未命中统计聚合）。
- `TriageCache` 升级为 `SCHEMA_VERSION = 5`（自动驱逐旧版本条目，零人工迁移）：
  - **L1 归一化精确缓存 + 多轮独立句命中恢复**：在 `TriageCache.key_for()` 中先剥离 XML 包裹并脱敏，再做规范归一化；对仅因短长度被加 `Conversation:` 前缀且无指代/延续词（`>=3` 词法 token）的独立句，未命中时回查独立查询缓存（同时严格隔离多轮上下文查询不进入 L2 近似层）。
  - **L2 隐私保护近似缓存层**：使用每项目 `0o600` 本地盐（`.vibe/triage_cache.salt`）对词法 token 做 HMAC-SHA256 摘要（无原始 query 或明文 token 落盘），在 L1 未命中且非否定查询下计算 Jaccard 相似度（`>= 0.80`，且强制匹配 `candidates_hash` 与否定极性门控），按相似度与时间新鲜度择优返回。
  - **可观测统计与开关**：引入 `TriageCacheStats`（exact_hits / similar_hits / negative_hits / stale_hits / misses / hit_rate），同时让 `RoutingConfig.use_cache=False` 真正跳过缓存读写。

### D2. 删除热路径死缓存并修复 Matcher 内部缓存（T2）
- 从 `RouterFactory.build_infrastructure()` 和 `UnifiedRouter` 移除死代码 `CacheManager` 构造（不再每次启动都空建 `.vibe/cache/`）。
- 保留 `vibesop.core.routing.CacheManager` 公开导出作为弃用兼容层（发 `DeprecationWarning`，**计划在 9.0 移除**），并修复 `CacheSettings.DEFAULT_CACHE_DIR` / `get_cache_path()` 拼出 `.vibe/.vibe/cache` 的路径 Bug。
- 修复 `KeywordMatcher._cache`（键加入候选池指纹并施加有界 LRU 上限）；真正启用 `TFIDFMatcher._candidate_vectors` 缓存；弃用未使用的 `CachedTokenizer`（**计划在 9.0 移除**）。

### D3. 收敛核心匹配/召回/显式解析/配置传播/子智能体契约（T3–T14）
- `_build_decomposition_skills()` 统一复用 `bm25_recall()`，删除自造且带 Bug 的 60 行硬编码打分器。
- 修复 `integrations/skill_recommender.py` 关键词-领域错位 Bug，并让 `MultiIntentDetector` 忽略 `[RECOMMENDED]`/`[DISCOVER]` 合成备选；新增清晰语义别名 `QuerySkillRecommender` / `ProjectSkillRecommender`（保留原名兼容至 9.0）。
- 显式技能解析收敛到 `core/routing/explicit_layer.py` 单一实现（支持 `/skill`, `!skill`, `@skill`, 中英文动词与短 ID 解析），`IntentInterceptor` 直接复用。
- `LightweightRouter` 默认回归单任务精准适配（`router.route()`），仅在显式请求 `orchestrate=True` 时走编排，且支持 `allow_ai_triage` 与缓存复用；修复 `PARALLEL_KEYWORDS` 与 `_MANAGEMENT_SKILL_IDS`。
- `UnifiedRouter.resolve_llm()` 作为唯一 LLM 解析出口供 `TriageService`/`Orchestrator`/`TaskDecomposer`/`AgentRouter` 共用；`routing_config.setter` 同步传播至所有子服务与匹配器。
- `core/embedding_loader.py` 提供进程级线程安全模型单例；`core/matching/similarity.py` 成为唯一 `cosine_similarity` 实现。
- `CandidateManager` 容忍沙箱 `PermissionError`、改用原子写盘并纳入 `~/.vibe/skills`；`SkillLoader` 不再绕过 `ExternalSkillLoader` 审计。
- `TriageCircuitBreaker` 支持可选落盘（`.vibe/triage_breaker.json`），让 CLI/Hook 跨进程熔断生效。
- `vibe route --json --minimal` 的状态/警告信息一律输出到 `stderr`，保证 `stdout` 为严格合法 JSON。
- `core/exceptions.py` 引入 `VibePermissionError`（保留 `PermissionError` 兼容别名至 9.0）并补齐 `__all__`。

### D4. 机器防回归守卫与权威实现表（T15）
- 新增 `tests/architecture/test_architecture_invariants.py` 作为 CI 自动执行的架构守卫测试，锁定每批次消除的重复实现与违规写法。
- 新增权威「做什么用哪个」实现表 `docs/architecture/canonical-implementations.md`，并在 `AGENTS.md` 与 `CLAUDE.md` 中显式指向。

## Visible Impact（可见变化与影响）

- **B1（缓存命中率提升）**：标点/空白/全半角差异、多轮延续、轻微改写的重复 query 将在跨进程 CLI/Hook 中命中缓存；`TriageCache.stats` 可查询命中率。
- **B2（路径修正）**：`get_cache_path()` 与无参 `CacheManager()` 不再误创建 `.vibe/.vibe/cache`。
- **B4/B6（匹配更干净）**：多意图拆解不再被无关技能加分干扰；推荐备选不再误触发多意图编排。
- **B7（显式点名修复）**：`/code-review`、`调用 systematic-debugging`、`use code-review`、`@code-review` 均可正确命中对应技能。
- **B8/B10（编排与子智能体修复）**：`"先做 A 之后做 B"` 正确识别为 `SEQUENTIAL`；`LightweightRouter.route()` 面向子智能体默认单任务精准适配，不再误报 `"Execution plan blocked"`。
- **B11/B12/B13/B14（配置与上下文生效）**：`vibe route --min-confidence`、`enable_quality_boost=False`、`llm_factory` 注入到 `Orchestrator`、matcher 命中后的会话 `context` 均开始真实生效。
- **B15/B21（沙箱稳定性、安全与循环导入）**：受限沙箱不再因 `~/.claude/skills` 不可读而崩溃；外部技能（含符号链接/祖先目录/关闭外部发现但开启审计场景）无法绕过安全审计；`orchestration_mixin.py` 延迟导入消除 CLI/编排循环依赖。
- **B16/B17/B18（小池匹配、角色一致与跨进程熔断）**：小技能池（2–7 个）TF-IDF 恢复正常匹配，中文与 `snake_case`/多语种分词统一；`documenter` 角色统一映射 `api-doc` 且 LLM JSON 提取支持字符串内嵌 `}` 与围栏注释；`TriageCircuitBreaker` 跨 CLI/Hook 进程持久化并具备单探针 `HALF_OPEN` 租约防雪崩。
- **B19/B20（CLI JSON 纯净度与异常规范）**：`vibe route ... --json --minimal` 的 `stdout` 为严格合法 JSON 且不再在 `get_llm_for_understanding()` 打印噪音；`core/exceptions.py` 改用 `VibePermissionError` 不再遮蔽内置 `PermissionError` 并补全 `__all__`。

## Compatibility & Removal Schedule（对外契约兼容与清理时间表）

| 兼容项 | 当前保留方式 | 计划移除版本 |
|---|---|---|
| `vibesop.core.routing.CacheManager` | 保留导出 + `DeprecationWarning` | 9.0 |
| `vibesop.core.matching.tokenizers.CachedTokenizer` | 保留导出 + `DeprecationWarning` | 9.0 |
| `vibesop.core.exceptions.PermissionError` | 保留作为 `VibePermissionError` 别名 | 9.0 |
| `integrations.skill_recommender.SkillRecommender` / `core.skills.recommender.SkillRecommender` | 保留原名，新增 `QuerySkillRecommender` / `ProjectSkillRecommender` | 9.0（如决定去重命名） |

## Pending Human Decisions（待确认 · 本次未动）

以下变更涉及删功能、迁移用户数据、大幅改对外行为或技术选型，按授权规则记为**待确认**，等待人工拍板：

1. **产品定位收敛与重编排模块归档**：是否正式将 `core/orchestration/workflow_engine.py`、`agent_squad_composer.py`、`tournament.py`、`core/prompt_chain/` 标记为实验/归档，把 VibeSOP 对外收敛为「面向子智能体的任务-技能适配层 + 确定性验证/本地写回账本」？
2. **三套本地向量存储合并与后端选型**：是否将 `.vibe/skill_embeddings.json`（SentenceTransformer）、`.vibe/skill-index.json`（SkillIndexer）与 `.vibe/cache/embeddings.npz`（FastEmbed）迁移合并为单一向量存储，并统一选定 `fastembed` 或 `sentence-transformers`？
3. **两套 `PromptChainGenerator` 合并/重命名**：`core/orchestration/prompt_chain_generator.py` 与 `core/prompt_chain/generator.py` 同名异义，涉及公开 CLI/API 契约，需确认保留哪一个名称。
4. **死配置项删除**：`RoutingConfig.default_strategy` 与 `RoutingConfig.degradation_fallback_always_ask` 长期无消费方，是否直接废弃移除还是补齐语义接线？
5. **Embedding 驱动的 L2 向量语义缓存**：本次 T1 采用零新依赖的归一化精确 + CJK 词法 Jaccard 近似缓存；是否进一步将可选 `[semantic]` 向量索引接入 `TriageCache` 做跨语言语义缓存？

## Consequences

- **Easier**: 新人或 Agent 接手时可沿权威表快速找到唯一标准实现；修改 query 归一化、显式解析、管理技能过滤、缓存策略只需改一处；CI 架构守卫自动阻断重复实现回潮。
- **Harder**: 新增路由组件必须遵守 `test_architecture_invariants.py` 的单源约束，不能再随手复制私有 `_tokenize_query` / `_cosine_similarity` / 硬编码技能列表。
