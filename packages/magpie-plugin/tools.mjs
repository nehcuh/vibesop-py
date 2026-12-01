/**
 * Magpie Plugin Tools (`main` entry) — exposed by Magpie at `/mcp/magpie/tools`
 * as `vibesop_route_skill`, `vibesop_audit_skill`, and `vibesop_verify_delivery`.
 *
 * Security notes:
 * - Magpie's `serveMCP` already guards `/mcp/magpie/tools` against web pages and
 *   unauthenticated remote callers; in addition, `tools.mjs` enforces loopback-only
 *   daemon URLs with `redirect: 'error'`, respects optional `ctx.origin` trust
 *   gates when supplied by the host, and clamps input parameters to companion schema.
 */

import { isLoopbackUrl } from './vibesop.hooks.mjs';

const DEFAULT_DAEMON_URL = 'http://127.0.0.1:3489';
const MAX_QUERY_CHARS = 16000;

function getDaemonConfig() {
  const rawUrl = (process.env.VIBE_SERVE_URL || DEFAULT_DAEMON_URL).trim().replace(/\/+$/, '');
  const token = (process.env.VIBE_SERVE_TOKEN || '').trim();
  const headers = { 'Content-Type': 'application/json' };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  return { url: rawUrl, headers };
}

function assertToolCallerTrusted(ctx) {
  // When Magpie provides a host-derived origin, refuse untrusted/remote callers
  // unless VIBE_MCP_ALLOW_REMOTE=1 is explicitly enabled.
  if (
    ctx &&
    typeof ctx.origin === 'string' &&
    ctx.origin &&
    ctx.origin !== 'local' &&
    ctx.origin !== 'magpie-key' &&
    process.env.VIBE_MCP_ALLOW_REMOTE !== '1'
  ) {
    throw new Error(`Refusing VibeSOP MCP tool call from untrusted origin: ${ctx.origin}`);
  }
}

async function postDaemon(path, payload, ctx) {
  assertToolCallerTrusted(ctx);
  const { url, headers } = getDaemonConfig();
  if (!isLoopbackUrl(url)) {
    throw new Error(`Refusing non-loopback VibeSOP daemon URL: ${url}`);
  }
  const timeoutSignal = AbortSignal.timeout(10000);
  const abortSignal = ctx?.abort;
  const signal =
    abortSignal && typeof AbortSignal.any === 'function'
      ? AbortSignal.any([abortSignal, timeoutSignal])
      : timeoutSignal;

  const resp = await fetch(`${url}${path}`, {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
    redirect: 'error',
    signal,
  });
  const text = await resp.text();
  if (!resp.ok) {
    throw new Error(`VibeSOP daemon ${path} returned HTTP ${resp.status}: ${text.slice(0, 200)}`);
  }
  return JSON.parse(text);
}

export function createVibeSOPTools() {
  return {
    route_skill: {
      description:
        'Route a coding task or sub-agent prompt to the best matching audited VibeSOP skill and return its bounded SOP excerpt.',
      args: {
        type: 'object',
        additionalProperties: false,
        required: ['query'],
        properties: {
          query: {
            type: 'string',
            description: 'Task or sub-agent prompt to match against installed skills.',
          },
          cwd: {
            type: 'string',
            description: 'Optional project working directory path.',
          },
          kind: {
            type: 'string',
            enum: ['', 'subagent'],
            description: 'Set to "subagent" for focused sub-agent single-task SOP routing.',
          },
          max_bytes: {
            type: 'integer',
            minimum: 256,
            maximum: 12000,
            description: 'Maximum UTF-8 bytes for the returned skill excerpt (default 3200).',
          },
        },
      },
      async execute(args, ctx) {
        const clampedBytes = Math.max(256, Math.min(12000, Number(args.max_bytes) || 3200));
        return postDaemon(
          '/v1/route',
          {
            query: String(args.query || '').slice(0, MAX_QUERY_CHARS),
            cwd: args.cwd || ctx?.directory || null,
            agent: ctx?.agent || '',
            kind: args.kind || '',
            max_bytes: clampedBytes,
          },
          ctx,
        );
      },
    },

    audit_skill: {
      description:
        'Run VibeSOP SkillSecurityAuditor against a skill file path or raw SKILL.md markdown content to detect prompt injection and exfiltration patterns.',
      args: {
        type: 'object',
        additionalProperties: false,
        properties: {
          path: {
            type: 'string',
            description: 'Skill file path (must reside within allowed skill roots).',
          },
          content: {
            type: 'string',
            description: 'Raw SKILL.md markdown text to audit directly.',
          },
          cwd: {
            type: 'string',
            description: 'Optional project root for resolving relative skill paths.',
          },
        },
      },
      async execute(args, ctx) {
        if (!args.path && !args.content) {
          throw new Error('Provide either "path" or "content" to audit_skill.');
        }
        return postDaemon(
          '/v1/audit-skill',
          {
            path: args.path || null,
            content: args.content || null,
            cwd: args.cwd || ctx?.directory || null,
          },
          ctx,
        );
      },
    },

    verify_delivery: {
      description:
        'Evaluate a step or task output under VibeSOP default-deny deterministic acceptance semantics (verified_success / unverified / failed) and optionally inspect persisted PlanTracker status.',
      args: {
        type: 'object',
        additionalProperties: false,
        required: ['output'],
        properties: {
          output: {
            description:
              'Step output text (e.g. "passed: 42 tests green", "blocked: missing key") or structured status object.',
          },
          plan_id: {
            type: 'string',
            description: 'Optional VibeSOP execution plan_id to query from .vibe/execution_plans.jsonl.',
          },
          cwd: {
            type: 'string',
            description: 'Optional project root containing .vibe/.',
          },
        },
      },
      async execute(args, ctx) {
        return postDaemon(
          '/v1/verify-delivery',
          {
            output: args.output,
            plan_id: args.plan_id || null,
            cwd: args.cwd || ctx?.directory || null,
          },
          ctx,
        );
      },
    },
  };
}

export default async function VibeSOPPlugin() {
  return {
    tool: createVibeSOPTools(),
  };
}
