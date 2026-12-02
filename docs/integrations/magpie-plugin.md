# VibeSOP Magpie 插件集成指南

> **Version**: 8.10.0
> **Architecture**: [ADR-008: VibeSOP × Magpie 网关插件双引擎架构](../adr/008-magpie-gateway-plugin-architecture.md)
> **Plugin Package**: [`packages/magpie-plugin/`](../../packages/magpie-plugin/README.md)

本指南说明如何在 **Magpie** 本地 AI 网关中以插件方式运行 VibeSOP，为任意接入 Magpie 的编程智能体（Claude Code、Codex、OpenCode、Gemini CLI、Pi 等）提供动态任务-技能路由、安全审计与确定性交付验证。

---

## 1. 两种运行模式

| 模式 | 所需组件 | 路由能力 | 适用场景 |
|---|---|---|---|
| **零 Python 快速模式（开箱即用）** | 仅需安装 `@vibesop/vibesop` Magpie 插件（Node.js `>=20.3.0`） | 纯 JS 引擎（`local-engine.mjs`）：Layer 1 显式点名 + Layer 2 中英双语 BM25/强触发器 + 离线 CRITICAL/HIGH 安全审计 + L1 缓存（`<10ms`） | 轻量环境、离线运行、不想常驻 Python 进程 |
| **全量伴生模式（推荐）** | `@vibesop/vibesop` 插件 + 本地运行 `vibe serve` | 完整 `LightweightRouter`（L1/L2a/L2b 跨进程 `TriageCache` + 可选经 Magpie 网关的 AI Triage）+ 完整 `SkillSecurityAuditor` + `.vibe/` `PlanTracker` 交付验收 + 采纳率观测面板 | 生产日常研发、需要跨进程语义缓存与确定性交付验收 |

当插件配置 `localFallback: true`（默认开启）时，如果 `vibe serve` 尚未启动或临时不可达，插件会自动退避并无缝降级到纯 JS 引擎，不会阻塞或报错中断智能体请求。

---

## 2. 快速安装与启动

### 步骤 1：在 Magpie 中安装插件

```bash
# 本地开发/源码安装
magpie plugin add ./packages/magpie-plugin
```

### 步骤 2（可选，启用全量模式）：启动本地伴生服务

```bash
# 默认仅监听本地回环 127.0.0.1:3489
vibe serve

# 如需限制允许访问的工作区根目录与开启 Bearer Token 鉴权
export VIBE_SERVE_TOKEN="your-local-secret"
vibe serve --host 127.0.0.1 --port 3489 --token "$VIBE_SERVE_TOKEN" --allowed-root ~/Projects

# 如需允许 AI Triage（默认自动发现本地 Magpie 网关 127.0.0.1:3425 或 ~/.config/magpie/settings.json；
# 如需覆盖为自定义远端网关，须显式设置 VIBE_MAGPIE_URL 与 VIBE_MAGPIE_ALLOW_REMOTE=1）
vibe serve --allow-ai-triage
```

### 步骤 3：配置插件选项（Magpie UI 或插件配置）

在 Magpie 插件设置中可调整以下核心选项：

| 选项 | 默认值 | 说明 |
|---|---|---|
| `enabled` | `true` | 全局开关 |
| `port` | `3489` | 伴生服务端口（同步用于 `magpie.page.service` 面板桥接） |
| `daemonUrl` | `http://127.0.0.1:3489` | 伴生服务地址（仅允许回环地址，防止 SSRF） |
| `authTokenEnv` | `VIBE_SERVE_TOKEN` | 读取 Bearer Token 的环境变量名 |
| `subagentOnly` | `false` | 设为 `true` 时仅对 `ctx.kind === "subagent"` 子智能体请求做路由注入 |
| `minConfidenceMain` | `0.72` | 主会话最低注入置信度 |
| `minConfidenceSubagent` | `0.60` | 子智能体最低注入置信度 |
| `maxBytes` | `3200` | 注入 `<vibesop-skill-routing>` 块的 UTF-8 字节上限（服务端限幅 `[256, 12000]`） |
| `allowAiTriage` | `false` | 请求伴生服务启用 AI Triage（受服务端 `--allow-ai-triage` 上限约束） |
| `localFallback` | `true` | 伴生服务不可达时自动降级到纯 JS `local-engine.mjs` |
| `stickyReplay` | `true` | 会话内粘性确定性重放：在 Turn 2..N（含 `tool_result` 续传与 Turn 1 重试）按 `(protocol, cwd, index, sha256(cleanText))` 精确校验并重放完全字节一致的 `<vibesop-skill-routing>` 块，保持上游 KV Prompt Cache 100% 命中且避免 Sub-Agent 多轮“失忆” |
| `skillDirs` | `[]` | 自定义额外本地外部技能目录列表（最多 16 个，支持 `~/`，仍强制 `realpathSync` 隔离、禁止抢占 `builtin/` 及离线安全审计） |
| `observeAdoption` | `true` | 在 `onResponse` 阶段本地检测技能采纳情况并上报匿名化指标 |
| `trustRemote` | `false` | 默认仅服务 `local` / `magpie-key` 来源，不向远端请求泄露本地工作区技能 |

---

## 3. Prompt-Cache-Safe 与安全契约

1. **永不破坏上游 Prompt Cache 前缀**：
   - `onRequest` 永不修改 `system`、`tools`、`tool_choice`、`model`、`stream` 或任何历史消息；
   - 仅当当前请求最后一条消息是**含用户文本的终端用户轮次**时，才向其末尾追加 `<vibesop-skill-routing>` 块；
   - `tool_result` / `functionResponse` / `function_call_output` 等工具续传轮次一律透传不修改。
2. **双层安全审计（Fail-Closed）**：
   - 全量模式由 `vibesop.security.skill_auditor.SkillSecurityAuditor` 拦截恶意 `SKILL.md`；
   - 离线模式由 `local-engine.mjs` 的 `isSafeSkillContent` 拦截 Prompt Injection、越狱、凭证外泄、反弹 Shell、持久化与双向控制符伪装，且保留 `builtin/` 命名空间禁止本地包抢占。
3. **本地回环与隐私保护**：
   - `vibe serve` 默认拒绝非回环绑定，并开启 `Host` 头 DNS Rebinding 防护；
   - `/v1/observe` 仅记录 `session`、`skill_id`、`agent`、`kind`、`success`、`skill_adopted`、`latency_ms`，不发送、不落盘任何原始对话文本。

---

## 4. 暴露的 MCP 工具、推荐技能与外部技能安装

安装 `@vibesop/vibesop` 后，Magpie 自动向智能体暴露以下 5 个 MCP 工具（`tools.mjs`）：

- `vibesop_route_skill`：主动查询指定任务应加载的最佳技能与置信度；
- `vibesop_audit_skill`：在加载或安装外部技能前执行 SKILL-INJECT 安全审计；
- `vibesop_verify_delivery`：基于 `.vibe/` 执行计划与工具退出码执行确定性默认拒绝交付核验；
- `vibesop_recommended_skills`：按技术栈（`python` / `typescript` / `javascript` / `go` / `rust`）、分类或关键词查询内置 14 项精选推荐技能（`FeaturedRegistry`）、4 个可信技能包与 25 项内置核心技能（伴生服务离线时自动降级为内置离线目录）；
- `vibesop_install_skill`：通过伴生服务 `POST /v1/skills/install` 经规范 `PackInstaller`（强制 `strict_mode=True`、`sandbox_builds=True`、`allow_unsafe_build=False`）审计并安装外部技能包（默认仅允许 4 个可信包 `superpowers` / `mattpocock` / `omx` / `gstack`，且默认安装至项目级 `.vibe/skills/`；如需允许任意 `https://github.com/<owner>/<repo>`，须在启动 `vibe serve` 时显式传入 `--allow-untrusted-install`；如需彻底关闭 HTTP 安装端点，传入 `--no-allow-install`）。

Magpie 侧栏同时提供 **VibeSOP 技能路由** 面板（`page/index.html`），通过 `window.magpie.service` 桥接查询实时健康状态、缓存命中率、已路由次数与节省 Token 估算，并内置 **推荐技能浏览器与一键审计安装** 界面（离线时仍可浏览 14 项精选目录，启动 `vibe serve` 后自动显示已安装徽标并激活一键审计安装）。

---

## 5. 本地验证命令

```bash
# 运行插件单元测试与跨语言基准对齐测试（routing_eval.yaml）
node --test packages/magpie-plugin/*.test.mjs

# 运行 Python 伴生网关与 Magpie Provider 测试
uv run pytest tests/llm/test_magpie_provider.py tests/unit/gateway/test_server.py -q

# 运行架构防回归守卫
uv run pytest tests/architecture/test_architecture_invariants.py -q
```
