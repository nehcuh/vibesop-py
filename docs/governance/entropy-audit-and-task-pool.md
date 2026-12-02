# VibeSOP 架构熵治理：摸底报告、定位重思考与任务池

> **Version**: 8.10.0
> **Branch**: `refactor/arch-entropy-governance`
> **Date**: 2026-11-30
> **Status**: Active Governance Ledger

---

## 0. 项目定位与优化方向重思考

### 0.1 对当前痛点的根因诊断

用户痛点是：**「大模型越来越强，但 query → skill 匹配正确率和成功率都很差，且缓存命中率很低」**。

对 40,320 行核心源码（`core/routing`、`core/matching`、`core/orchestration`、`core/skills`、`agent`）逐行审计后发现，问题并非「没有缓存」或「缺算法」，而是**结构性熵增**造成的三个叠加效应：

1. **缓存不是没有，而是 14+ 套碎片缓存彼此割裂、热路径死代码与跨进程全失配**：
   - `CacheManager`（254 行）在每次 `UnifiedRouter()` 启动时都会被实例化并创建 `.vibe/cache/`，但全仓 **0 次** `.get()`/`.set()` 调用；更糟的是默认构造会拼出 `.vibe/.vibe/cache`。
   - `TriageCache`（`.vibe/triage_cache.json`）虽是唯一跨进程落盘的 triage 缓存，但有 4 个命中率杀手：① 短句/续聊时把最近 3 轮对话历史拼进 `augmented_query` 再哈希，几乎每轮必 miss；② 只做空白折叠+小写后的精确 SHA256，标点、全半角、同义改写全部 miss；③ `candidates_hash` 覆盖全部 160+ 技能的 14 个字段，任一无关技能变动立刻令整份缓存降级；④ 无词法/语义近似命中层，且无命中率统计指标。
   - `TriageCircuitBreaker`、`KeywordMatcher._cache`、`EmbeddingMatcher._candidate_embeddings`、`SemanticIntentAnalyzer._cache` 全部仅存内存，而 `vibe route` / hook 每次查询都拉起新 Python 进程，导致命中率和熔断状态跨进程归零。
2. **匹配热路径存在多处直接伤害正确率的活跃 Bug**：
   - `UnifiedRouter._build_decomposition_skills()` 在为子任务拆解筛选技能时，遍历硬编码 `cjk_keywords` 给候选加分却**从未检查这些词是否出现在 `query` 中**。
   - `integrations/skill_recommender.py` 将关键词与领域名做 `in` 比较（类型错位），并脱离 query 静态打分，向 `RoutingResult.alternatives` 注入 `>= 0.5` 的噪声候选，进而误触发 `MultiIntentDetector`。
   - `explicit_layer.py` 与 `IntentInterceptor`、文档存在 3 套分裂的显式技能解析器（中文「调用/使用」、短 ID 匹配、`/hyphen-skill` 各有残缺）。
   - `TFIDFMatcher.fit()` 漏掉了 `KeywordMatcher` 的小池 IDF 守卫（`N < 8`），小技能池下静默归零；`LevenshteinMatcher._tokenize()` 完全不切分中文；`router.routing_config = ...` 不向子服务传播（CLI `--min-confidence` 静默失效）。
3. **子智能体适配入口反客为主**：
   - 专门面向子智能体的 `LightweightRouter` 文档承诺「轻量快速、无副作用」，实则默认调了重型 `router.orchestrate()`，同时硬编码 `skip_ai_triage=True` 且未注入 `plan_annotator`，导致多意图查询直接被降级成 `"Execution plan blocked"`；`PlanBuilder` 同样把子任务强锁在 `skip_ai_triage=True`。

### 0.2 定位重审：Orca / Claude Code vs VibeSOP

> 批判性审视用户的定位想法（**「相比 Orca 的智能体编排、Claude Code 的智能体内子智能体编排，我们的定位应聚焦在针对子智能体任务的识别和适配」**）：

**方向判断正确的部分**：
- **必须停止与 Orca / Claude Code 争夺编排层**。仓库现有 ~6,500 行 `core/orchestration/` + 4 套重叠意图分析器（`IntentInterceptor`、`SemanticIntentAnalyzer`、`MultiIntentDetector`、`ClassifierAgent`）+ 2 套 `PromptChainGenerator`，不仅与宿主 Agent 的原生子智能体/Swarm 能力正面重叠，而且维护成本极高、Bug 密集（本次审计就发现 `PARALLEL_KEYWORDS` 混入 `"after"/"and then"/"之后"`、`Orchestrator` 把 `llm=None` 传给分类器等）。
- **聚焦「任务识别 → 精准上下文/技能适配」是正确的高杠杆切口**。项目自身 R1–R8 实证实验已说明：强模型 + 好 Harness 下，通用方法论技能冗余，但**模糊需求的设计层技能（如 spec 缺口探测）**与**项目/组织私有信息型技能（runbook、约束、坑点）**仍有明确增量；且子任务场景下小模型只要拿到准确 spec 与上下文即可逼近强模型。

**需要修正的潜在误区（基于实证与架构经验的反思）**：
1. **误区 1：把「子智能体任务适配」做成「重型 Hook 拦截 + 自动编排」**。
   - 现实中，Orca / Claude Code 的父 Agent 已经完成了任务拆解，子 Agent 拿到的是一个相对聚焦的子任务描述。若 VibeSOP 用重型 Hook 强行把单条子任务再次拆解或误注入，只会污染上下文（R8 已亲证）。
   - **修正**：子智能体适配的第一等接口应是**低延迟、高精确、诚实拒判、带跨进程缓存的按需适配原语**（`LightweightRouter` / `vibe route --json` / in-process API），输入 `(task_query, role/workspace_context)`，输出「精准命中的 0..1 个必读技能 + 路径 + 置信度 + 缓存来源」，**绝不把单任务偷偷升格为多 Agent 编排**。
2. **误区 2：靠堆砌更多弱匹配层提高召回率**。
   - 当前路由有显式、session-end、guarded-explicit、scenario、semantic-index（词法+向量）、AI triage（BM25+向量+RRF+LLM）、keyword、TF-IDF、embedding、Levenshtein、custom 超过 10 条子通道。通道越多，校准面越碎、冲突越多、缓存越难建。
   - **修正**：向**「强确定性快路径 + 跨进程多层缓存（精确归一 → 安全近似）+ 混合召回（BM25+Dense RRF）+ 强模型裁决 + 严格拒判」**收敛。弱词法层（Levenshtein 等）只做最后兜底；把缓存命中率、精确率（0 误灌）和可观测性作为核心指标。
3. **误区 3：只盯着匹配本身，丢掉真正不可替代的护城河**。
   - 纯匹配算法会被大模型原生能力追平；VibeSOP 真正难以被单一宿主（Claude Code / Orca）替代的差异化，是**跨宿主的本地 `.vibe/` 账本**：统一技能信任与准入、跨平台共享缓存与纠错写回（accept/dismiss）、以及确定性验证交付合同（Harness 级守门）。

**建议的目标定位一句话**：
> **VibeSOP = 面向父/子智能体的跨宿主任务-技能精准适配层 + 确定性治理与本地写回账本**（不做通用多 Agent 编排器，只做最准、最快、高缓存命中的技能适配与可审计交付把关）。

---

## 1. 三份摸底清单

### 清单 A：近 60 天热点文件与反复修复区

统计来源：`git log --since="60 days ago"`（源码与核心测试）：

| 热点文件/模块 | 60 天改动次数 | 反复出事/修复记录（git log 证据） |
|---|---:|---|
| `src/vibesop/agent/step_runner.py` + `tests/agent/test_step_runner.py` | 8 + 5 | 验证升级/ESCALATE/重试预算/失败分类反复迭代 |
| `src/vibesop/core/routing/unified.py` + `tests/unit/core/routing/test_hybrid_routing.py` | 4 + 8 | 短查询旁路不一致、fallback-llm 死锁、Levenshtein 抢跑、junk query 污染、guarded skill 漏检 |
| `src/vibesop/installer/pack_installer.py` + `tests/installer/test_pack_installer.py` | 7 + 6 | 回滚边界、安全扫描误报、trust 首装死锁、occupied target 覆盖 |
| `src/vibesop/agent/runtime/agent_runtime.py` + `skill_injector.py` + `skill_envelope.py` | 7 + 5 + 5 | glob 元字符注入、标签转义、hook 序列化分叉、fallback-llm 阻断、截断丢 handoff |
| `src/vibesop/cli/main.py` | 6 | 路由入口分叉、hook/CLI 语义对齐、版本/配置透传 |
| `src/vibesop/core/routing/triage_service.py` + `tests/unit/core/routing/test_triage_service.py` | 5 + 5 | 非结构化 82% 误灌、prompt 注入截断、RRF 召回、人工确认准入 |
| `src/vibesop/core/routing/intent_constraints.py` | 5 | 否定词边界、CJK 标识符切分、引用/第三人称误触发、引号泛洪二次复杂度 |
| `src/vibesop/security/scanner.py` + `tests/security/test_scanner.py` | 4 + 4 | 编码兼容、不完整扫描报告、Git 规则误报 |

### 清单 B：高价值重复实现与行为走样

| 业务概念 | 现有份数 | 分布位置 | 各份走样差异 |
|---|---:|---|---|
| **路由/匹配缓存** | 14+ | `cache.py`, `triage_cache.py`, `candidate_manager.py`, `triage_recall.py`, `indexer.py`, `observability/embedding.py`, `market/cache.py`, `strategies.py` 等 | `CacheManager` 完全死代码且默认拼出 `.vibe/.vibe/cache`；`TriageCache` 仅精确哈希且受多轮前缀与全局 hash 破坏；`KeywordMatcher._cache` 缺候选池指纹；`TFIDFMatcher._candidate_vectors` 空置；`TriageCircuitBreaker` 仅内存 |
| **Query 归一化** | 5 | `task_id.py`, `triage_cache.py`, `missed_query_tracker.py`, `market/cache.py`, `cache.py` | 仅 `task_id` 做 NFKC + XML 剥离 + 去标点；`triage_cache` 保留标点导致高 miss；`cache.py` 完全不归一 |
| **分词 / CJK 切分** | 6 | `tokenizers.py`, `_layers.py`, `lexical_recall.py`, `strategies.py` (Levenshtein), `session_analyzer.py`, `unified.py:453` | `_layers` 丢数字/下划线；`Levenshtein` 完全不切中文；`tokenizers.py` 多出尾部单字且 CJK 模式不过滤停用词；`unified.py` 硬编码 13 词且漏判 `in query_lower` |
| **显式技能解析** | 3 | `explicit_layer.py`, `intent_interceptor.py` + `patterns.py`, `unified.py` (L0.5/L0.6) | `EXPLICIT_SKILL_PATTERNS` 用 `^/(\w+)` 截断连字符/命名空间；`explicit_layer` 不支持中文「用/使用/调用」和 `@skill` 且只认全 ID |
| **技能召回与打分** | 6 | `triage_service.py` (BM25+Dense RRF), `unified.py:_build_decomposition_skills`, `integrations/skill_recommender.py`, `core/skills/recommender.py`, `skill_composer.py`, `plan_builder.py` | `_build_decomposition_skills` 和 `integrations/skill_recommender` 均有活跃打分 Bug；两套同名 `SkillRecommender` 语义完全不同 |
| **意图分析与分类** | 4 | `intent_interceptor.py`, `semantic_intent_analyzer.py`, `multi_intent_detector.py`, `classifier.py` | `ClassifierAgent` 单次编排实例化 2 次且丢弃已有 `IntentAnalysis`；`MultiIntentDetector` 有被完全覆盖的死分支；`Orchestrator` 传入 `llm=None` |
| **管理技能 (`slash-*`) 过滤** | 2 | `strategies.py:is_management_skill_id`, `plan_builder.py:_MANAGEMENT_SKILL_IDS` | `plan_builder` 硬编码 6 个 ID，遗漏 `slash-analyze` 等新技能 |
| **Embedding 加载与余弦计算** | 5 / 4 | `embedding_loader.py` + 6 处加载点；`similarity.py`, `_layers.py`, `triage_recall.py`, `strategies.py` | 同进程最多加载 3–4 份 MiniLM 到内存；4 份重复 `_cosine_similarity` |
| **技能发现与安全准入** | 3 | `SkillLoader`, `ExternalSkillLoader`, `DynamicSkillDiscovery`, `AgentRuntimeResult._hint_source_path` | `SkillLoader` 先于 `ExternalSkillLoader` 扫 `~/.claude/skills` 与 `~/.config/skills`，绕过安全审计；`CandidateManager` 漏扫 `~/.vibe/skills` 且遇 `PermissionError` 崩溃 |
| **候选文本投影** | 4 | `TFIDFMatcher`, `EmbeddingMatcher`, `EmbeddingRecall`, `KeywordMatcher` | `EmbeddingRecall` 缺 `name`；`EmbeddingMatcher` 丢 `triggers`/`keywords` |
| **角色→默认技能表 & JSON 提取** | 2 / 2 | `semantic_intent_analyzer.py` vs `skill_composer.py` / `utils/json_extract.py` | `"documenter"` 已走样为 `"api-docs"` vs `"api-doc"`；手写括号平衡提取器重复造轮子 |

### 清单 C：规范偏离清单

| 规范来源 | 规范要求 | 实际偏离 |
|---|---|---|
| `CLAUDE.md:65` | 所有模块用 `__all__` 显式导出 | 233/342（68.1%）模块缺 `__all__`；`core/exceptions.py` 漏导出 `CronParseError`、`LoopNameError` |
| `CLAUDE.md:67` | 使用 `vibesop.core.exceptions` 体系 | 仅 16/342 模块引入；8 个异常类零引用；`core/exceptions.py:201` 定义 `PermissionError` 遮蔽 Python 内置异常 |
| `pyproject.toml` / `RoutingConfig` | 配置项与 CLI 覆盖生效 | `router.routing_config = ...` 不向子组件传播；`default_strategy`、`degradation_fallback_always_ask` 死配置；`enable_quality_boost` 未检查；`session_stickiness_boost` 默认值冲突（0.08 vs 0.03） |
| `docs/architecture/` | 文档与实现一致 | `ARCHITECTURE.md` 仍写「10-Layer Pipeline」并指向不存在的文件；`routing-system.md` 置信度与显式语法描述过时 |
| `cli/main.py` | `--json` 输出纯净机器可解析 JSON | 未配置 LLM 时把提示文案打到 stdout，破坏子智能体/脚本 `json.loads()` |

---

## 2. 前 15 项任务池（按 `热点 × 份数 × 走样 ÷ 风险` 排序）

| 排名 | ID | 任务项 | 评分 | 状态 | 批次 |
|---:|---|---|---:|---|---|
| 1 | **T1** | 统一 Query 归一化并根治 `TriageCache` 跨进程命中率杀手 + 安全近似命中层 + 命中率统计 | 96 | ✅ done | Batch 1 |
| 2 | **T2** | 移除热路径死代码 `CacheManager`、修 `.vibe/.vibe/cache` 路径 Bug、修 `KeywordMatcher`/`TFIDFMatcher` 缓存 | 90 | ✅ done | Batch 2 |
| 3 | **T3** | 修复 `_build_decomposition_skills` 活跃打分 Bug 并统一复用到 `bm25_recall` + 修 `triage_recall` 原子写入 | 88 | ✅ done | Batch 3 |
| 4 | **T4** | 修复 `integrations/skill_recommender.py` 关键词/领域错位 Bug 及对 `MultiIntentDetector` 的误触发污染 | 85 | ✅ done | Batch 4 |
| 5 | **T5** | 收敛 3 套显式技能解析器为唯一标准实现（支持 `/skill`, `!skill`, `@skill`, 中英文动词与短 ID 匹配） | 84 | ✅ done | Batch 5 |
| 6 | **T6** | 修复子智能体适配契约（`LightweightRouter` + `PlanBuilder`）+ `PARALLEL_KEYWORDS` Bug + 消除 `_MANAGEMENT_SKILL_IDS` | 82 | ✅ done | Batch 6 |
| 7 | **T7** | 修复 `UnifiedRouter` 配置/上下文传播与 `Orchestrator` LLM 工厂断线 + `enable_quality_boost` / `MultiIntentDetector` 死分支 | 80 | ✅ done | Batch 7 |
| 8 | **T8** | 统一 Embedding 模型进程级单例加载与 4 份重复 `cosine_similarity` 实现 | 78 | ✅ done | Batch 8 |
| 9 | **T9** | 修复 `CandidateManager` 沙箱 `PermissionError`、非原子写入、`~/.vibe/skills` 缓存盲区与 `SkillLoader` 审计绕过 | 75 | ⏳ pending | Batch 9 |
| 10 | **T10** | 修复 `TFIDFMatcher` 小池 IDF 守卫缺失与 `LevenshteinMatcher` 中文不分词 Bug，收敛分词逻辑 | 72 | ⏳ pending | Batch 10 |
| 11 | **T11** | 统一 `ROLE_DEFAULT_SKILLS` 与 `extract_first_json_object`，消除 `ClassifierAgent` 重复实例化 | 68 | ⏳ pending | Batch 11 |
| 12 | **T12** | `TriageCircuitBreaker` 跨进程状态持久化（让 4 个熔断配置项在 CLI/Hook 场景真正生效） | 64 | ⏳ pending | Batch 12 |
| 13 | **T13** | 统一候选搜索文本投影并修复 `vibe route --json --minimal` stdout 污染 | 60 | ⏳ pending | Batch 13 |
| 14 | **T14** | 治理 `core/exceptions.py` 内置异常遮蔽与缺失 `__all__` 导出规范 | 56 | ⏳ pending | Batch 14 |
| 15 | **T15** | 同步架构文档、交付权威「做什么用哪个」实现表、接入 `AGENTS.md`/`CLAUDE.md` 与架构防回归测试套件 | 52 | ⏳ pending | Batch 15 |

---

## 3. 发现的 Bug 清单（持续更新）

| # | Bug 描述 | 位置 | 影响谁 | 复现方式 | 修复批次 |
|---|---|---|---|---|---|
| B1 | `TriageCache` 多轮 `Conversation:` 前缀导致几乎 0% 命中 + 标点/全半角未归一 + 无关技能变更令全缓存失效 | `triage_cache.py:56,131`, `triage_service.py:211-248` | 所有使用 AI Triage 的 CLI/Hook 用户 | 同义或带标点/多轮重复提问同一查询 | Batch 1 |
| B2 | `CacheManager(cache_dir=None)` 和 `get_cache_path()` 拼出 `.vibe/.vibe/cache` | `constants.py:54`, `cache.py:84`, `utils/helpers.py:145` | 调用默认 `CacheManager()` 或 `get_cache_path()` 的调用方 | `get_cache_path(Path("/tmp/p"))` 返回 `/tmp/p/.vibe/.vibe/cache` | Batch 2 |
| B3 | `KeywordMatcher._cache` 键不含候选池指纹且无限增长；`TFIDFMatcher._candidate_vectors` 从未写入 | `core/matching/strategies.py:103,415` | 长驻进程与多池切换调用方 | 同一 query 传入不同候选列表时返回旧缓存结果 | Batch 2 |
| B4 | `_build_decomposition_skills()` 遍历 `cjk_keywords` 给候选加分但未判断关键词是否在 `query` 中 | `core/routing/unified.py:499-504` | 多意图拆解的所有用户 | 任意无关 query 都会给含 `design`/`test`/`review` 的技能加 +2/+4 分 | Batch 3 |
| B5 | `EmbeddingRecall._write_cache()` 使用共享 `.tmp` 路径而非按 PID 隔离，并发进程写盘互相覆盖 | `core/routing/triage_recall.py:236` | 并发子智能体/Hook 进程 | 两进程同时刷新 `.vibe/skill_embeddings.json` | Batch 3 |
| B6 | `integrations/skill_recommender.py` 用关键词查领域名（`kw in matched_domains`）、脱离 query 静态打分、trigger 未 lowercase，且向 `alternatives` 注入噪声误触发 `MultiIntentDetector` | `integrations/skill_recommender.py:41,44,77,129`, `multi_intent_detector.py:124` | 所有 `UnifiedRouter.route()` 和 `orchestrate()` 用户 | 路由任意单意图 query 观察 `alternatives` 中高分 `[RECOMMENDED]` 污染 | Batch 4 |
| B7 | `EXPLICIT_SKILL_PATTERNS` 用 `^/(\w+)` 截断连字符/命名空间技能；`explicit_layer` 漏中文动词、`@skill` 且 `!short-id` / `use short-id` 无法匹配 `builtin/<id>` | `patterns.py:382`, `explicit_layer.py:20-95` | 显式点名技能的用户 | `/code-review`、`调用 systematic-debugging`、`use code-review` | Batch 5 |
| B8 | `PARALLEL_KEYWORDS` 误包含 `"after"`, `"and then"`, `"之后"`，把顺序任务误判为并行执行 | `core/orchestration/patterns.py:407-417` | 使用编排/计划构建的用户 | `"先做 A 之后做 B"` 或 `"do A and then B"` 触发 `ExecutionMode.PARALLEL` | Batch 6 |
| B9 | `plan_builder._MANAGEMENT_SKILL_IDS` 硬编码遗漏 `slash-analyze` 等管理技能 | `core/orchestration/plan_builder.py:39-54` | 多步编排任务 | 子任务被错误分配 `builtin/slash-analyze` | Batch 6 |
| B10 | `LightweightRouter` 未注入 `plan_annotator` 却走 `orchestrate()`，把多意图查询一律误报 `"Execution plan blocked"` | `core/routing/lightweight_api.py:109,136` | 消费 `LightweightRouter` 的子智能体 | `LightweightRouter().route("先分析架构再写测试")` 返回 blocked no_match | Batch 6 |
| B11 | `router.routing_config = ...` 不向 `TriageService` / `MatcherPipeline` / `Matchers` / `DegradationManager` 传播 | `core/routing/unified.py:1501`, `cli/main.py:791` | 使用 CLI `--min-confidence` 或动态配置的用户 | `vibe route --min-confidence 0.1` 不改变 matcher 过滤阈值 | Batch 7 |
| B12 | `Orchestrator` 将 `self._router._llm`（`llm_factory` 模式下为 `None`）传给 `MultiIntentDetector` / `ClassifierAgent` | `core/routing/orchestrator.py:211,276,439` | 通过 `set_llm_factory` 运行的 CLI / `AgentRuntime` | 设置 `llm_factory` 后多意图检测与分类器收不到 LLM | Batch 7 |
| B13 | `unified.py:846` 漏传 `context` 到 `_build_match_result`；`result_mixin.py:229` 传 `None` 给 `_save_session_state` | `unified.py:846`, `result_mixin.py:229` | 多轮会话与 session 粘性用户 | matcher 命中后丢失 `context` 会话状态 | Batch 7 |
| B14 | `OptimizationService._apply_quality_boost` 从未检查 `enable_quality_boost` 且 `session_stickiness_boost` 默认值冲突（0.03 vs 0.08） | `core/routing/optimization_service.py:94,164` | 关闭 `enable_quality_boost` 的用户 | 配置 `enable_quality_boost=False` 仍执行质量加减分 | Batch 7 |
| B15 | `CandidateManager._registry_files()` / `_auto_config_paths()` 在受限沙箱中对不可读 `~/.claude/skills` 抛出未捕获 `PermissionError`；`candidates_v2.json` 非原子写盘；`~/.vibe/skills` 变更不失效缓存；`SkillLoader` 绕过外部技能安全审计 | `candidate_manager.py:213,243,335,624`, `loader.py:238` | 沙箱内 Agent 与本地安装外部技能的用户 | 沙箱内运行 `vibe route` 直接 `PermissionError` 崩溃 | Batch 9 |
| B16 | `TFIDFMatcher.fit()` 缺少小池 IDF 守卫（`N < 8`），小技能池静默归零；`LevenshteinMatcher._tokenize()` 不切分中文 | `core/matching/strategies.py:436,856` | 小型自定义技能池与中文拼写容错用户 | 2–7 个候选技能下 TF-IDF 返回空列表 | Batch 10 |
| B17 | `_ROLE_SKILL_HINTS` 与 `ROLE_DEFAULT_SKILLS` 漂移（`"api-docs"` vs `"api-doc"`） | `semantic_intent_analyzer.py:70`, `skill_composer.py:44` | 角色路由与编排用户 | 同一角色 `documenter` 在不同模块映射到不同技能 ID | Batch 11 |
| B18 | `TriageCircuitBreaker` 仅存内存导致 CLI/Hook 每次重置，4 个熔断配置项在生产 CLI 失效 | `core/routing/circuit_breaker.py:30` | CLI / Hook 生产用户 | 连续 3 次超时后第 4 次 CLI 调用熔断器仍为 `CLOSED` | Batch 12 |
| B19 | `vibe route "..." --json --minimal` 将 LLM 提示日志打到 stdout 污染 JSON | `cli/main.py` / `core/llm_config.py` | 解析 `--json` 输出的子智能体与脚本 | 未配 API key 时运行 `vibe route "..." --json --minimal` 后 `json.loads(stdout)` 报错 | Batch 13 |
| B20 | `core/exceptions.py` 定义 `PermissionError` 遮蔽内置异常，且遗漏导出 `CronParseError` / `LoopNameError` | `core/exceptions.py:91,115,201,252` | 导入异常体系的模块 | `from vibesop.core.exceptions import *` 覆盖内置 `PermissionError` | Batch 14 |
| B21 | `core/orchestration/patterns.py` 导入 `core/routing/explicit_layer.py` 时触发 `core/routing/__init__.py` → `orchestration_mixin.py` → `core/orchestration` 循环导入 | `core/routing/orchestration_mixin.py:14` | 直接导入 `vibesop.cli.main` 或 `vibesop.core.orchestration` 的所有 CLI/运行时 | `python -c "import vibesop.cli.main"` 抛出 `ImportError` | Batch 9 |

---

## 4. 前后对比表（随批次完成后填充）

| 概念 | 原有份数与走样 | 标准实现 | 防回归检查 | 可见变化 |
|---|---|---|---|---|
| Query 归一化与跨进程 `TriageCache` | 5 份 query 归一化各自为政；`TriageCache` 仅空白/小写精确哈希、多轮前缀破坏命中、忽略 `use_cache`、无近似层与统计 | `task_id.normalize_query` + `miss_counter.normalize_miss_query` + `TriageCache` (v5: L1 归一精确 + L2 `0o600` 本地盐 HMAC token-Jaccard + 否定极性门控 + `TriageCacheStats`) | `TestQueryNormalizationSingleSource` + 6 项单测 | 标点/全半角/XML 包裹、多轮独立句与轻微改写均可跨进程命中缓存；`use_cache=False` 生效；可查 `cache_stats` |
| 热路径死缓存与 Matcher 内部缓存 | `CacheManager` 在 `RouterFactory`/`UnifiedRouter` 白建目录零调用且默认拼 `.vibe/.vibe/cache`；`KeywordMatcher._cache` 缺候选池指纹且无界；`TFIDFMatcher._candidate_vectors` 空置；`CachedTokenizer` 零使用 | `TriageService(storage_dir=...)` 直连 `TriageCache`（`CacheManager`/`CachedTokenizer` 保留弃用兼容至 9.0）；`get_cache_path` 返回 `.vibe/cache`；`KeywordMatcher` 有界 LRU + 池指纹；`TFIDFMatcher` `fit()` 预计算缓存向量 | `TestCacheWiringInvariants` (4 项架构/回归测试) | 路由器初始化不再空建 `.vibe/cache`；跨池切换不再读到脏缓存；TF-IDF 省去每查询重向量化 |
| 任务拆解技能召回与向量缓存写盘 | `UnifiedRouter._build_decomposition_skills` 自造 65 行打分器且 `cjk_keywords` 漏判是否在 query 中；`EmbeddingRecall._write_cache` 共用 `.tmp` 文件 | 统一复用 `lexical_recall.bm25_recall`（删除 65 行重复代码）；`EmbeddingRecall` 改用按 PID 隔离的 `.{pid}.tmp` + 启动清理 | `TestDecompositionSkillRecallInvariants` (3 项) | 任务拆解不再被无关 design/review/test 技能加分淹没；多进程并发写向量缓存不再互相覆盖 |
| 查询技能推荐与多意图备选隔离 | `integrations/skill_recommender.py` 将关键词与领域名做 `in` 比较、脱离 query 静态打分、trigger 未 lowercase；`MultiIntentDetector` 将 `[RECOMMENDED]`/`[DISCOVER]` 备选误当路由竞争者；两套同名 `SkillRecommender` | 修复 query 领域对齐打分与大小写不敏感 trigger；`MultiIntentDetector` 过滤合成推荐备选并消除死分支；增设 `QuerySkillRecommender` / `ProjectSkillRecommender` 清晰别名 | `TestRecommenderAndMultiIntentInvariants` (2 项) + 单测 | 推荐备选不再误触发多意图编排；无关 query 不再拿到静态高分推荐 |
| 显式技能点名解析 | `explicit_layer.py`、`intent_interceptor.py` + `patterns.py` 分裂：`^/(\w+)` 截断连字符/命名空间；`explicit_layer` 缺中文动词、`@skill` 及短 ID 后缀解析 | 唯一标准实现 `core/routing/explicit_layer.py`（`extract_explicit_skill_token` + `check_explicit_override`），`IntentInterceptor` 与 `patterns.py` 直接委托复用 | `TestExplicitSkillParsingSingleSource` (3 项) + 单测 | `/code-review`、`@code-review`、`!systematic-debugging`、`调用 systematic-debugging`、`use code-review` 全部一致生效且严守否定/引用闸 |
| 子智能体适配与管理技能过滤 | `LightweightRouter` 无 `plan_annotator` 却走 `orchestrate()` 误报 plan blocked；`plan_builder._MANAGEMENT_SKILL_IDS` 硬编码漏 `slash-analyze`；`PARALLEL_KEYWORDS` 混入 `after`/`and then`/`之后` | `LightweightRouter` 默认单任务适配 `router.route(..., record_telemetry=False)`（显式 `orchestrate=True` 或传 `plan_annotator` 才编排）；`plan_builder` 统一复用 `is_management_skill_id()`；`PARALLEL_KEYWORDS` 与 `SEQUENTIAL_KEYWORDS` 严格互斥 | `TestSubAgentAndOrchestrationContractInvariants` (3 项) | 子智能体查询不再被误降级为 `"Execution plan blocked"`；顺序语句不再误判并行；新增 `slash-*` 技能自动受管理门控 |
| 路由配置/上下文传播与 LLM 统一解析 | `router.routing_config = ...` 不向子服务/Matcher/Degradation 传播；`Orchestrator`/`AgentRouter` 读 `_llm` 忽略 `llm_factory` 且双实例化 `ClassifierAgent`；`unified.py`/`result_mixin.py` 漏传 `context`；`RoutingConfig` 缺 `enable_quality_boost` 字段 | `UnifiedRouter.routing_config.setter` 全量同步子组件；`UnifiedRouter.resolve_llm()` 唯一 LLM 解析入口；`DegradationManager.update_config()`；`RoutingConfig.enable_quality_boost` 显式字段与消费 | `TestRouterConfigAndLLMWiringInvariants` (3 项) | CLI `--min-confidence` 与 `enable_quality_boost=False` 真正生效；`llm_factory` 可触达多意图检测/分类器/拆解器；会话 `context` 不再丢失 |
| Embedding 模型单例与余弦相似度 | 6 处加载点各自独立加载 MiniLM（单进程内存 3–4 份）；4 处重复定义 `_cosine_similarity` | `core/embedding_loader.py:get_cached_sentence_transformer` 进程级线程安全单例；`core/matching/similarity.py:cosine_similarity_vectors` 唯一向量余弦实现 | `TestEmbeddingSingletonAndCosineSingleSource` (全仓 AST 扫描 + 单例校验) | 长驻进程不再重复加载同一 Embedding 模型；全仓只保留一份余弦实现 |
| 候选池发现、磁盘缓存与外部安全审计 | `CandidateManager`/`SkillLoader`/`ExternalSkillLoader` 在沙箱遇不可读目录直接 `PermissionError`；`candidates_v2.json` 裸 `write_text`；`~/.vibe/skills` 不在指纹中；`_build_search_paths` 把 `~/.claude/skills` 交给 `SkillLoader` 绕过安全审计 | 全链路 `OSError` 容错；`_save_to_disk_cache` 使用 `atomic_writer.write_text`（schema v8）；`ExternalSkillLoader.EXTERNAL_PATHS` 专属走安全审计且纳入 `discovery_search_paths` 指纹；`orchestration_mixin.py` 延迟导入消除循环依赖 | `TestCandidateDiscoveryAndSafetyInvariants` (AST + 新进程导入 + 行为单测) | 受限沙箱 `vibe route` 零 `PermissionError`；外部技能无法绕过安全审计；编辑 `~/.vibe/skills` 立即失效缓存 |
| 小池 IDF 锚点守卫与 CJK 分词 | `KeywordMatcher.warm_up` 与 `TFIDFMatcher.fit` 的 IDF 守卫漂移（`N=2..7` 下 TF-IDF 静默归零）；`LevenshteinMatcher._tokenize` 不切分中文整串；`_layers._tokenize_query` 重复实现且丢弃含数字/下划线词 | `IDFTable.build_for_anchor_gate()` 唯一小池守卫；`tokenizers.tokenize_cjk_bigrams()` 统一中英混合与数字词分词，由 `LevenshteinMatcher` 与 `_layers._tokenize_query` 共用 | `TestMatcherIdfAndTokenizerInvariants` (AST + 小池回归 + 中文/数字分词校验) | 小技能池（2–7 个技能）下 TF-IDF 恢复正常匹配；中文拼写容错与 `http2`/`k8s_v2` 索引命中生效 |
| 角色默认技能映射与 LLM JSON 提取 | `_ROLE_SKILL_HINTS` 与 `ROLE_DEFAULT_SKILLS` 漂移（`api-docs` vs `api-doc`）；`semantic_intent_analyzer.py` 与 `classifier.py` 各自手写不识字符串的 `{}` 括号提取器；`ClassifierAgent` 每次新建 `SemanticIntentAnalyzer` 丢弃 LRU 缓存 | `skill_composer.ROLE_DEFAULT_SKILLS` + `infer_skills_for_role` 唯一角色映射；`utils.json_extract.extract_first_json_object` 唯一 JSON 对象提取；`ClassifierAgent` 缓存分析器并支持透传预计算 `IntentAnalysis` | `TestOrchestrationSingleSourceInvariants` (AST + 嵌入式括号回归 + 预计算复用测试) | 角色 `documenter` 映射全仓一致；LLM 输出含 `}` 字符串不再截断解析；编排复用意图分析不重复调用 |
| AI Triage 熔断器跨进程状态 | `TriageCircuitBreaker` 仅存内存，短命 CLI/Hook 进程每次重置，4 个熔断配置项在生产 CLI 失效 | `TriageCircuitBreaker(storage_dir=resolved_vibe_dir)` 持久化至 `.vibe/triage_breaker.json`（墙钟冷却 + 时钟回拨保护 + `cross_process_lock` + `atomic_writer`，全链路 fail-open） | `TestCircuitBreakerPersistenceInvariants` + 跨进程 4 实例生命周期测试 | 连续 3 次 CLI/Hook 失败后第 4 次进程立即快速降级，冷却到期后探测恢复 |
| 候选搜索文本投影与 CLI JSON 输出洁净 | `EmbeddingRecall._candidate_text` 漏 `name`、`bm25_recall` 手动拼接 `+ name`、`EmbeddingMatcher._candidate_to_text` 漏 `id/triggers/keywords/scenarios`；`get_llm_for_understanding()` 3 个分支仍调用 `self.logger.print()` 污染 CLI/Hook 流 | `tokenizers.candidate_search_text()` 唯一语义投影（由 `EmbeddingRecall`、`bm25_recall`、`EmbeddingMatcher`、`promote_verifier` 共用）；`get_llm_for_understanding()` 全部 4 分支统一 `logger.debug()` | `TestCandidateSearchTextAndCliJsonInvariants` (AST + 子进程 `vibe route --json --minimal` 实测) | Embedding 匹配与召回视图完全一致；`vibe route --json --minimal` 输出纯净可解析 JSON 无噪音 |
| 核心异常体系与公共导出 `__all__` | `core/exceptions.py` 定义 `PermissionError` 遮蔽 Python 内置异常，且遗漏导出 `CronParseError`/`LoopNameError`；5 个核心路由模块缺 `__all__` | 重命名为 `VibePermissionError`（保留 `PermissionError` 显式导入兼容别名至 9.0，移出 `__all__`）；补齐全部异常与 13 个核心规范模块 `__all__` | `TestExceptionsAndPublicExportsInvariants` (AST 类全覆盖 + 内置遮蔽检查 + `__all__` 符号存在校验) | `from vibesop.core.exceptions import *` 不再遮蔽内置 `PermissionError`，公共导出面可机器校验 |
| 架构文档与 Agent 规范指引 | `ARCHITECTURE.md` 残留 `"10-Layer Pipeline"`、`routing-system.md` 置信度与缓存机制落后代码；缺少统一「做什么用哪个」索引，新人/Agent 易重复造轮子 | 新增权威表 `docs/architecture/canonical-implementations.md` 并由 `AGENTS.md` / `CLAUDE.md` 显式指向；同步 `ARCHITECTURE.md` / `routing-system.md` / `ADR-006` | `check_docs.py` + `check_doc_versions.py` + `check_artifact_links.py` + 3 场景新会话 Agent 实测 | 任何新会话 Agent 接需求可直接查表定位唯一标准实现，违规写法在 CI 被自动拦下 |
