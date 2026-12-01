# @vibesop/vibesop

Magpie gateway plugin for **VibeSOP** — dynamic task-to-skill routing, sub-agent (`ctx.kind === "subagent"`) SOP adaptation, skill security auditing, and default-deny deterministic delivery verification across every coding agent connected to [Magpie](https://github.com/yetone/magpie).

## Capabilities

1. **Async Gateway Hook (`magpie.hooks` → `vibesop.hooks.mjs`)**
   - **Prompt-Cache-Safe**: appends `<vibesop-skill-routing>` strictly to a terminal text-bearing user turn across `anthropic`, `chat`, `responses`, and `gemini` protocols — never mutating `system`, `instructions`, `tools`, `model`, `stream`, `tool_result`-only continuations, or historical turns.
   - **Sub-Agent Aware**: uses Magpie's header-derived `ctx.kind === "subagent"` to apply focused SOP thresholds for sub-agents while keeping main-session routing restrained (supports `subagentOnly: true`).
   - **Local Trust Boundary**: serves only `local` and `magpie-key` origins by default and enforces loopback-only daemon URLs with `redirect: 'error'`.
   - **Privacy-First Adoption Telemetry**: `onResponse` checks locally whether the routed skill was read/referenced and reports structured counters only (zero raw prompts/replies).
2. **MCP Plugin Tools (`main` → `tools.mjs`, served at `/mcp/magpie/tools`)**
   - Package short name `vibesop` exposes: `vibesop_route_skill`, `vibesop_audit_skill`, `vibesop_verify_delivery`, `vibesop_recommended_skills`, and `vibesop_install_skill`.
   - Configure daemon endpoint via `VIBE_SERVE_URL` (default `http://127.0.0.1:3489`) and optional `VIBE_SERVE_TOKEN`.
3. **Native Magpie Page (`magpie.page` → `page/index.html`, `magpie.page.service`)**
   - Connects via Magpie's bridged `window.magpie.service` proxy (`port: 3489`), displaying live routing hit rate, estimated input tokens saved, sub-agent stats, cache hit rate, adoption rate, blocked unsafe skill counts, built-in curated recommended skills catalog (`page/featured-catalog.mjs`), and audited external pack installation.
4. **Custom Local External Skill Roots (`magpie.options.skillDirs`)**
   - Configure extra local skill directories via plugin option `skillDirs` (up to 16 paths, `~/` supported) with full realpath symlink containment, `builtin/` namespace reservation, and offline safety auditing.

## Quick Start

```sh
# 1. Start the local VibeSOP companion server (loopback only)
vibe serve --port 3489

# 2. Add the plugin to Magpie
magpie plugin add ./packages/magpie-plugin
```

## Tests

```sh
node --test packages/magpie-plugin/*.test.mjs
```
