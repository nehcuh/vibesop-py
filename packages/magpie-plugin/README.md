# @vibesop/magpie-plugin

Magpie gateway plugin for **VibeSOP** — dynamic task-to-skill routing, sub-agent (`ctx.kind === "subagent"`) SOP adaptation, skill security auditing, and default-deny deterministic delivery verification across every coding agent connected to [Magpie](https://github.com/yetone/magpie).

## Capabilities

1. **Async Gateway Hook (`magpie.hooks` → `vibesop.hooks.mjs`)**
   - **Prompt-Cache-Safe**: appends `<vibesop-skill-routing>` strictly to the latest user turn across `anthropic`, `chat`, `responses`, and `gemini` protocols — never mutating `system`, `instructions`, `tools`, `model`, `stream`, or historical turns.
   - **Sub-Agent Aware**: uses Magpie's header-derived `ctx.kind === "subagent"` to apply focused SOP thresholds for sub-agents while keeping main-session routing restrained (supports `subagentOnly: true`).
   - **Local Trust Boundary**: serves only `local` and `magpie-key` origins by default and enforces loopback-only daemon URLs.
   - **Privacy-First Adoption Telemetry**: `onResponse` checks locally whether the routed skill was read/referenced and reports structured counters only (zero raw prompts/replies).
2. **MCP Plugin Tools (`main` → `tools.mjs`, served at `/mcp/magpie/tools`)**
   - `vibesop_route_skill` — single-task / sub-agent skill routing with audited excerpt
   - `vibesop_audit_skill` — static prompt-injection & exfiltration audit (`SkillSecurityAuditor`)
   - `vibesop_verify_delivery` — default-deny deterministic acceptance check + `PlanTracker` status
3. **Native Magpie Page (`magpie.page` → `page/index.html`)**
   - Live daemon status, routing hit rate, estimated input tokens saved, sub-agent stats, cache hit rate, adoption rate, and blocked unsafe skill counts.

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
