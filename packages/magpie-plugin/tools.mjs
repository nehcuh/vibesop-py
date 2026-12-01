/**
 * Magpie Plugin Tools (`main` entry) — exposed by Magpie at `/mcp/magpie/tools`
 * to every connected agent (Claude Code, Codex, Cursor, Kimi, Pi, Gemini CLI...).
 *
 * Uses plain JSON Schema objects (supported natively by Magpie's plugin-tools
 * host with zero external npm dependencies).
 */

import { isLoopbackUrl } from './vibesop.hooks.mjs';

const DEFAULT_DAEMON_URL = 'http://127.0.0.1:3489';

function getDaemonConfig() {
  const rawUrl = (process.env.VIBE_SERVE_URL || DEFAULT_DAEMON_URL).trim().replace(/\/+$/, '');
  const token = (process.env.VIBE_SERVE_TOKEN || '').trim();
  const headers = { 'Content-Type': 'application/json' };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  return { url: rawUrl, headers };
}

async function postDaemon(path, payload, abortSignal) {
  const { url, headers } = getDaemonConfig();
  if (!isLoopbackUrl(url)) {
    throw new Error(`Refusing non-loopback VibeSOP daemon URL: ${url}`);
  }
  const timeoutSignal = AbortSignal.timeout(10000);
  const signal =
    abortSignal && typeof AbortSignal.any === 'function'
      ? AbortSignal.any([abortSignal, timeoutSignal])
      : timeoutSignal;

  const resp = await fetch(`${url}${path}`, {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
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
        return postDaemon(
          '/v1/route',
          {
            query: args.query,
            cwd: args.cwd || ctx?.directory || null,
            agent: ctx?.agent || '',
            kind: args.kind || '',
            max_bytes: args.max_bytes || 3200,
          },
          ctx?.abort,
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
          ctx?.abort,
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
          ctx?.abort,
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
