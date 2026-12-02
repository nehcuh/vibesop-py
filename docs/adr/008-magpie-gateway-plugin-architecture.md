# ADR 008: VibeSOP × Magpie 网关插件双引擎架构

> **Date**: 2026-12-01
> **Status**: implemented (on `feat/magpie-plugin`)
> **Version**: 8.10.0

## Context

在完成 [ADR-006](006-architecture-entropy-and-routing-consolidation.md) 架构熵治理与 [ADR-007](007-heavy-orchestration-archival-and-boundary.md) 重编排归档后，VibeSOP 的核心护城河已经聚焦为：

1. **多语言任务到技能精准适配引擎**（Explicit → BM25/Keyword → 跨进程 L1/L2a/L2b `TriageCache` → AI Triage）；
2. **SKILL-INJECT 威胁模型静态安全审计**（`SkillSecurityAuditor`）；
3. **确定性默认拒绝验收门禁与 `.vibe/` 状态账本**（`PlanTracker`、`is_verified_success`、`is_acceptance_failure`）。

与此同时，开源本地 AI 网关项目 **Magpie**（`yetone/magpie`）已经覆盖了跨工具（Claude Code / Codex / OpenCode / Gemini CLI / Pi）的统一本地 HTTP 代理、Anthropic/OpenAI/Responses/Gemini 协议转换、Skill Library 管理、Agent 编排以及插件运行时（`magpie.hooks` 请求/响应异步钩子、MCP Tools 插件、沙箱化 iframe UI Page）。

如果 VibeSOP 继续独立维护各宿主私有 Hook 与重编排外壳，会与 Magpie 高度重叠且持续付出跨宿主适配成本；反之，将 VibeSOP 作为 **Magpie 网关插件** 接入，可以让任意接入 Magpie 的编程智能体（包括主会话与 `ctx.kind === "subagent"` 子智能体）在网关层零改造获得动态按需技能路由、安全审计与确定性验收能力。

## Decision

采用 **“双引擎、Prompt-Cache-Safe、默认本地回环”** 架构：

### 1. Magpie 本地网关 LLM Provider（`vibesop.llm.magpie`）
- 在 `vibesop.llm.factory` 中注册 `"magpie"` 提供商，通过 `discover_magpie_base_url` 自动发现本地 Magpie 网关（默认端口 `3425`，优先读取 `~/.config/magpie/settings.json` 中的 `port` 字段或 `VIBE_MAGPIE_URL`），使用 `Authorization: Bearer magpie-vibesop` 复用用户已在 Magpie 中配置的任意 LLM 凭证执行 AI Triage。
- 默认严格执行回环地址守卫（仅允许 `127.0.0.1` / `localhost` / `::1`），防止环境变量注入引发 SSRF；仅在用户显式设置 `VIBE_MAGPIE_ALLOW_REMOTE=1` 时放行远端 HTTP(S) URL。

### 2. 本地伴生推理与验证服务（`vibe serve` / `vibesop.gateway.server`）
- 新增 `vibe serve` CLI 子命令与 `vibesop.gateway.server.create_app()`（默认绑定 `127.0.0.1:3489`），对外提供 8 个最小闭环端点：
  - `GET /health`
  - `POST /v1/route`（复用规范 `LightweightRouter` + 线程安全按需缓存）
  - `POST /v1/observe`（仅接收匿名化元数据，禁止落盘原始会话正文）
  - `POST /v1/audit-skill`（复用规范 `SkillSecurityAuditor.audit_content` / `audit_skill_file_with_content`）
  - `POST /v1/verify-delivery`（复用规范 `PlanTracker` + `is_verified_success` / `is_acceptance_failure`）
  - `GET /v1/skills/recommended`（复用规范 `FeaturedRegistry` + `TRUSTED_PACKS` + 内置核心技能与安装状态检测）
  - `POST /v1/skills/install`（复用规范 `PackInstaller(strict_mode=True, sandbox_builds=True, allow_unsafe_build=False)`；默认仅放行可信包名，任意 GitHub HTTPS URL 须显式 `--allow-untrusted-install`，启用 `--allowed-root` 时禁止 `scope="global"`，成功后自动失效项目路由缓存）
  - `GET /v1/stats`
- 安全护栏：
  - 默认禁止非回环绑定（除非显式 `--allow-remote` 且通过 `--token` 或 `VIBE_SERVE_TOKEN` 配置鉴权令牌）；
  - Host 头 DNS Rebinding 拦截（拒绝非回环或空 `Host` 头返回 403）；
  - 可选 UTF-8 `hmac.compare_digest` Bearer 鉴权；
  - `allowed_roots` 路径边界在 `cwd` 省略或空白时同样强制生效；
  - 服务端 `allow_ai_triage` 作为绝对上限，客户端请求无法越权开启。

### 3. 官方规范 Magpie 插件包（`packages/magpie-plugin/`，包名 `@vibesop/vibesop`）
- **Gateway Hooks（`vibesop.hooks.mjs` + `protocol.mjs`）**：
  - 覆盖 `anthropic`、`chat`、`responses`（字符串与数组）、`gemini` 四大协议；
  - **Prompt-Cache-Safe + Sticky Deterministic Replay 契约**：永不修改 `system`、`tools`、`tool_choice`、`model`、`stream` 或任何未路由的历史轮次；仅在请求末尾为含文本的终端用户轮次时执行路由并追加 `<vibesop-skill-routing>` 块；同时在会话内存锚点池（有界 LRU，按 `(protocol, cwd, index, sha256(cleanText))` 隔离并行子智能体）中缓存已注入块，后续 Turn 2..N（含 `tool_result` / `functionResponse` / `function_call_output` 续传与 Turn 1 重试）经哈希校验后字节级一致重放（可通过 `stickyReplay: false` 关闭），保证 `system + tools + M0 + skill` 全程 KV Cache 100% 命中且防止 Sub-Agent 多轮工具循环中 SOP 消失；
  - 严格限制信任边界：默认仅对 `ctx.origin ∈ {"local", "magpie-key"}` 生效；对非回环 URL 与 HTTP 重定向（`redirect: "error"`）拒绝请求；对守护进程异常自动退避（backoff）。
- **纯 JS 零 Python 本地快速路径（`local-engine.mjs`）**：
  - 当 `vibe serve` 未启动或处于退避窗口时自动接管，零第三方依赖（冷/热查询均 `<10ms`）；
  - 具备有界目录发现（`MAX_DEPTH=3`、`MAX_SKILLS=250`、`MAX_SKILL_FILE_BYTES=128KiB`）、`realpathSync` 根目录约束 + `O_NOFOLLOW` 叶子读取、保留 `builtin/` 命名空间防抢占、对齐 `SkillSecurityAuditor` CRITICAL/HIGH 类的离线静态安全阻断（fail-closed）、对齐 `intent_constraints.py` 的否定/引用/第三方陈述前置截断守卫、显式歧义 fail-closed 阻断，以及绑定目录构建世代（`catalog.builtAt`）+ 15s TTL 同步失效的 L1 规范化查询缓存。
- **MCP Plugin Tools（`tools.mjs`）与沙箱 UI（`page/`）**：
  - 暴露 `vibesop_route_skill`、`vibesop_audit_skill`、`vibesop_verify_delivery` 三个工具；
  - 声明 `magpie.page.service: { port: 3489, option: "port" }`，通过 `window.magpie.service` 桥接调用伴生服务，兼容 Magpie iframe `connect-src 'none'` CSP 策略。

## Consequences

### Positive
- 任何接入 Magpie 的编程智能体（Claude Code / Codex / OpenCode / Gemini CLI / Pi）无需安装平台专属 Hook，即可透明获得动态任务-技能路由、子智能体差异化置信度阈值、安全审计与交付验证。
- 严格保护 Prompt Cache 前缀命中率，避免每次路由导致整个上游缓存失效。
- 即使未安装或未启动 Python 环境，纯 JS 快速路径仍可独立提供 0% 负样本/near-miss 过注入率与高召回率，并在伴生守护进程在线时无缝升级到全量 `TriageCache`（L1/L2a/L2b）与 AI Triage。

### Trade-offs & Boundaries
- 纯 JS 离线快速路径不包含本地密集向量嵌入（L2b）与 AI Triage；深度语义消歧与跨进程持久化统计依赖 `vibe serve`。
- `local-engine.mjs` 与 Python `intent_constraints.py` / `SkillSecurityAuditor` 的语义对齐需通过 `packages/magpie-plugin/parity.test.mjs` 持续回归守护。
- `tests/architecture/test_architecture_invariants.py` 中的 `TestMagpieGatewayAndPluginInvariants` 机器强制约束伴生服务必须复用规范路由/审计/验收实现，禁止复制平行实现。
