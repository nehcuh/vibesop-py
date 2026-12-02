# 架构熵治理进度日志

> **Version**: 8.10.0
> **Branch**: `refactor/arch-entropy-governance`
> **Started**: 2026-11-30

---

## 基线验证（Batch 0 · 摸底完成）

- `ruff check .` & `ruff format --check .`: PASS（823 files）
- `basedpyright --level error`: PASS（0 errors, 0 warnings, 0 notes）
- `scripts/eval_routing.py --hermetic --check`: PASS（55/59 = 93.2%, 0 new fails, 4 known fails）
- `scripts/check_docs.py`: PASS（0 broken links）
- `scripts/check_doc_versions.py`: PASS（16 checked files consistent with 8.8.0）
- `scripts/check_ci_decision_source.py`: PASS（12/12 registered）
- `scripts/check_artifact_links.py --check-baseline ci/artifact-links-baseline.json`: PASS（1192 refs, 0 dangling）
- `pytest -q tests/unit/core/routing/`: PASS（671 passed in 3.22s）
- 实测发现：`vibe route "帮我排查数据库死锁问题" --json --minimal` 在沙箱中复现 B15（`PermissionError`），隔离 HOME 后复现 B19（stdout 污染非 JSON）且命中失败。

---

## 批次执行记录

| Batch | 任务 | Commit | 状态 | 发现 Bug | 防回归验证（故意违规拦截） | 独立审查 |
|---|---|---|---|---|---|---|
| Batch 0 | 摸底报告、定位重思考、任务池、ADR-006 | `04213ea8` | ✅ 完成 | B1–B20 | — | — |
| Batch 1 | T1: 统一 Query 归一化 + 根治 `TriageCache` 命中率 + 近似命中层 + 统计 | `86c9a02c` | ✅ 完成 | B1 | ✅ 移除 `market/cache.py` 规范导入被 `TestQueryNormalizationSingleSource` 拦住 | — |
| Batch 2 | T2: 移除死代码 `CacheManager` 接线 + 修路径与 Matcher 缓存 | `97ab236e` | ✅ 完成 | B2, B3 | ✅ 在 `router_factory.py` 重新导入 `CacheManager` 被 `TestCacheWiringInvariants` 拦住 | — |
| Batch 3 | T3: 修复 `_build_decomposition_skills` 统一复用 `bm25_recall` | `0c3ae2c9` | ✅ 完成 | B4, B5 | ✅ 在 `triage_recall.py` 恢复共享 `.tmp` 被 `TestDecompositionSkillRecallInvariants` 拦住 | — |
| Review 1 | 独立子 Agent 审查（Batch 1–3） | `a9c021ec` | ✅ 已闭环 | 3×P1 + 5×P2 | ✅ 全部吸收修复（0o600 盐 HMAC、多轮 L2 隔离、否定极性门控、统计不重计、c++/c# 保留、Matcher 缓存与守卫加固） | REQUEST_CHANGES → 已全部修复 |
| Batch 4 | T4: 修复 `integrations/skill_recommender.py` 与 `MultiIntentDetector` 污染 | `59bad986` | ✅ 完成 | B6 | ✅ 取消 `MultiIntentDetector` 推荐过滤被 `TestRecommenderAndMultiIntentInvariants` 拦住 | — |
| Batch 5 | T5: 收敛 3 套显式技能解析器 | `bf138ba7` | ✅ 完成 | B7 | ✅ 移除 `intent_interceptor.py` 对 `extract_explicit_skill_token` 的委托被 `TestExplicitSkillParsingSingleSource` 拦住 | — |
| Batch 6 | T6: 修复子智能体适配契约 (`LightweightRouter`/`PlanBuilder`) + `PARALLEL_KEYWORDS` | `786a1096` | ✅ 完成 | B8, B9, B10 | ✅ 在 `PARALLEL_KEYWORDS` 重新混入 `"之后"` 被 `TestSubAgentAndOrchestrationContractInvariants` 拦住 | — |
| Review 2 | 独立子 Agent 审查（Batch 4–6 + Review 1 修复） | `0a063fa1` | ✅ 已闭环 | 3×P1 + 5×P2 | ✅ 全部吸收修复（严格技能 token 正则、裸动词防劫持与多包消歧 fail-closed、`@skill` 短查询、`PlanBuilder` 备选过滤、`set_plan_annotator` 动态编排、原子 0o600 salt、`KeywordMatcher` 全字段指纹） | REQUEST_CHANGES → 已全部修复 |
| Batch 7 | T7: 修复 `UnifiedRouter` 配置/上下文传播 + `Orchestrator` LLM 接线 | `4f3e30e7` | ✅ 完成 | B11–B14 | ✅ 去掉 `routing_config.setter` 对 `_triage_service` 的传播被 `TestRouterConfigAndLLMWiringInvariants` 拦住 | — |
| Batch 8 | T8: 统一 Embedding 单例与 `cosine_similarity` | `0ebcfba1` | ✅ 完成 | —（消除 6 处重复加载与 2 处重复余弦） | ✅ 在 `_layers.py` 重新定义 `def _cosine_similarity` 被全仓 AST 守卫拦住 | — |
| Batch 9 | T9: 修复 `CandidateManager` 沙箱 `PermissionError`、原子写盘、`~/.vibe/skills` 失效、外部安全审计绕过与循环导入 | `3968d316` | ✅ 完成 | B15, B21 | ✅ 在 `_save_to_disk_cache` 恢复裸 `.write_text()` 被 `TestCandidateDiscoveryAndSafetyInvariants` 拦住 | — |
| Review 3 | 独立子 Agent 审查（Batch 7–9） | `bc2e9fc7` | ✅ 已闭环 | 1×P0 + 5×P1 + 6×P2 | ✅ 全部吸收修复（symlink/祖先目录/`enable_external=False` 审计绕过封堵、`VIBE_AI_TRIAGE_ENABLED=0` 隔离、`routing_config.setter` 同步熔断器/embedding/清缓存、单飞 embedding 缓存与 monkeypatch 兼容、动态 `EXTERNAL_PATHS`、全仓去除 `_cosine` 重复、AST 守卫升级） | REQUEST_CHANGES → 已全部修复 |
| Batch 10 | T10: 修复 `TFIDFMatcher` 小池守卫 & `LevenshteinMatcher` / `_layers` 中文分词收敛 | `7c0d5729` | ✅ 完成 | B16 | ✅ 在 `TFIDFMatcher.fit()` 恢复裸 `IDFTable.build()` 被 `TestMatcherIdfAndTokenizerInvariants` 拦住 | — |
| Batch 11 | T11: 统一 `ROLE_DEFAULT_SKILLS`、`extract_first_json_object` 与 `ClassifierAgent` 复用分析器 | `bd6a1176` | ✅ 完成 | B17 | ✅ 在 `semantic_intent_analyzer.py` 重定义 `_ROLE_SKILL_HINTS` 被 `TestOrchestrationSingleSourceInvariants` 拦住 | — |
| Batch 12 | T12: `TriageCircuitBreaker` 跨进程持久化（`.vibe/triage_breaker.json` + 锁 + 原子写） | `5360c01a` | ✅ 完成 | B18 | ✅ 移除 `TriageService` 传入的 `storage_dir` 被 `TestCircuitBreakerPersistenceInvariants` 拦住 | — |
| Review 4 | 独立子 Agent 审查（Batch 10–12） | `2dd015ac` | ✅ 已闭环 | 6×P1 + 5×P2 | ✅ 全部吸收修复（`HALF_OPEN` 单探针租约防雪崩、有界重试锁防丢计数与防重入、`is_open()` 只读、删文件重置、`.json.lock` 命名、`extract_first_json_object` 平衡扫描围栏、`_parse_step_response` 与 `collaboration_protocol` 统一、`snake_case` 复合+拆词与多语种分词、`IntentAnalysis.to_dict` 深拷贝、AST 守卫加固） | REQUEST_CHANGES → 已全部修复 |
| Batch 13 | T13: 统一候选搜索文本投影 (`candidate_search_text`) + 清理 `get_llm_for_understanding` 控制台打印污染 | `a071ff0a` | ✅ 完成 | B19 | ✅ 守卫自动截获 `llm_config.py:516` 遗留的 `self.logger.print(...)`（已一并转为 `logger.debug`） | — |
| Batch 14 | T14: 治理 `core/exceptions.py` 内置异常遮蔽 (`VibePermissionError`) 与核心模块 `__all__` 规范 | `69eee281` | ✅ 完成 | B20 | ✅ 将 `"PermissionError"` 重新放回 `core/exceptions.py:__all__` 被 `TestExceptionsAndPublicExportsInvariants` 拦住 | — |
| Batch 15 | T15: 文档同步 + 权威「做什么用哪个」表 + `AGENTS.md`/`CLAUDE.md` + 全量 CI/覆盖率/打包验证 | `7e552bb7` | ✅ 完成 | —（消除文档漂移 + xdist 排序） | ✅ 全量 8,427 测试（81.48% 分支覆盖 ≥73%）、`uv build`、文档/基线检查与真实 CLI 冒烟全绿 | — |
| Final Review & Agent Test | 独立最终审查（Batch 13–15）+ 3 场景新会话 Agent 实测（只出方案、不提交） | `521139cc` | ✅ 已闭环 | 4×P1 + 4×P2 | ✅ 修复 `miss_counter` 文档路径并新增自动符号解析守卫、隔离 CLI 子进程测试、补充 `.gitignore`、修复 `promote_verifier` `name`/`None` 与 `candidate_search_text` 边界、同步 `routing-system.md`；3/3 新会话 Agent 全部命中标准实现 | REQUEST_CHANGES → 已全部修复；Agent 实测 3/3 通过 |
| Decision 4 | 移除死配置项 `default_strategy` 与 `degradation_fallback_always_ask` | `db56539b` | ✅ 完成 | 2 处 CLI 死写入 | ✅ `TestExceptionsAndPublicExportsInvariants` 锁定模型字段与旧配置兼容 | Review 5 已闭环 |
| Decision 3 | `PromptChainGenerator` 同名异义消歧（保留 `orchestration`，`prompt_chain` 更名 `FeaturePhaseChainGenerator`） | `77b6a2fa` | ✅ 完成 | —（消除同名异义契约冲突） | ✅ 全仓 AST 守卫锁定唯一 `class PromptChainGenerator` + 双弃用别名警告 | Review 5 已闭环 |
| Decision 1 | 对抗辩论 + ADR-007 三层边界 + 11 个重编排模块归档弃用 | `6669697a` | ✅ 完成 | —（明确核心适配 vs 归档编排边界） | ✅ 双独立对抗 Agent（Debater A vs B）收敛；`TestArchivedOrchestrationBoundaryInvariants` 封堵模块/根符号/属性导入 | Review 5 已闭环 |
| Decision 2 | 统一 Embedding 后端（`embedding_loader.py`）与标准 `.npz` 向量存储（`LocalVectorStore`） | `0e7dffb0` | ✅ 完成 | `EmbeddingCache` 共享 `.npz.tmp` 竞态与 `.npz.lock` 命名偏差 | ✅ 故意写入直导 `fastembed` + `np.savez` 被 `TestUnifiedEmbeddingBackendAndVectorStoreInvariants` 拦住 | Review 5 已闭环 |
| Decision 5 | `TriageCache` 可选 Embedding 驱动 L2b 语义缓存（fail-open） | `eab25476` | ✅ 完成 | —（跨语言/无词法重叠查询缓存命中） | ✅ 架构守卫锁定复用 `encode_texts` + `LocalVectorStore` + `cosine_similarity_vectors` | Review 5 已闭环 |
| Review 5 | 独立对抗审查（Decisions 1–5，`521139cc..6d3a26ec`） | 本次闭环提交 | ✅ 已闭环 | 6×P1 + 5×P2 | ✅ 全部吸收修复（`LocalVectorStore` 锁内清理 tmp/维数校验/非阻塞锁/stat 缓存、L2b 最低词元与去 `redacted_*` 门控与禁用态保护、`embedding_loader` 离线优先/反向别名单例/`MemoryError` 透传、ADR-007 守卫封堵根重导出与补全弃用警告、文档漂移修正） | REQUEST_CHANGES → 已全部修复 |
