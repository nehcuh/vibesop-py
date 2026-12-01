/**
 * Magpie Plugin Tools (`main` entry) — exposed by Magpie at `/mcp/magpie/tools`
 * as `vibesop_route_skill`, `vibesop_audit_skill`, `vibesop_verify_delivery`,
 * `vibesop_recommended_skills`, and `vibesop_install_skill`.
 *
 * Security notes:
 * - Magpie's `serveMCP` already guards `/mcp/magpie/tools` against web pages and
 *   unauthenticated remote callers; in addition, `tools.mjs` enforces loopback-only
 *   daemon URLs with `redirect: 'error'`, respects optional `ctx.origin` trust
 *   gates when supplied by the host, and clamps input parameters to companion schema.
 */

import { isLoopbackUrl } from './vibesop.hooks.mjs';
import {
  FEATURED_SKILLS,
  TRUSTED_PACKS,
  filterFeaturedSkills,
  getAvailableStacks,
} from './page/featured-catalog.mjs';

const DEFAULT_DAEMON_URL = 'http://127.0.0.1:3489';
const MAX_QUERY_CHARS = 16000;
const DEFAULT_TIMEOUT_MS = 10000;
const INSTALL_TIMEOUT_MS = 60000;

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

function buildAbortSignal(ctx, timeoutMs) {
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  const abortSignal = ctx?.abort;
  if (abortSignal && typeof AbortSignal.any === 'function') {
    return AbortSignal.any([abortSignal, timeoutSignal]);
  }
  return timeoutSignal;
}

async function getDaemon(path, ctx, timeoutMs = DEFAULT_TIMEOUT_MS) {
  assertToolCallerTrusted(ctx);
  const { url, headers } = getDaemonConfig();
  if (!isLoopbackUrl(url)) {
    throw new Error(`Refusing non-loopback VibeSOP daemon URL: ${url}`);
  }
  const getHeaders = {};
  if (headers.Authorization) {
    getHeaders.Authorization = headers.Authorization;
  }
  const resp = await fetch(`${url}${path}`, {
    method: 'GET',
    headers: getHeaders,
    redirect: 'error',
    signal: buildAbortSignal(ctx, timeoutMs),
  });
  const text = await resp.text();
  if (!resp.ok) {
    throw new Error(`VibeSOP daemon ${path} returned HTTP ${resp.status}: ${text.slice(0, 200)}`);
  }
  return JSON.parse(text);
}

async function postDaemon(path, payload, ctx, timeoutMs = DEFAULT_TIMEOUT_MS) {
  assertToolCallerTrusted(ctx);
  const { url, headers } = getDaemonConfig();
  if (!isLoopbackUrl(url)) {
    throw new Error(`Refusing non-loopback VibeSOP daemon URL: ${url}`);
  }
  const resp = await fetch(`${url}${path}`, {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
    redirect: 'error',
    signal: buildAbortSignal(ctx, timeoutMs),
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

    recommended_skills: {
      description:
        'List VibeSOP curated recommended skills (FeaturedRegistry + trusted packs + built-in core skills), optionally filtered by tech stack, category, or keyword. Falls back to the built-in offline catalog if vibe serve is not running.',
      args: {
        type: 'object',
        additionalProperties: false,
        properties: {
          stack: {
            type: 'string',
            description: 'Optional tech stack filter (e.g. python, typescript, javascript, go, rust).',
          },
          category: {
            type: 'string',
            description: 'Optional category filter (e.g. development, debugging, design, general).',
          },
          query: {
            type: 'string',
            description: 'Optional keyword search across skill name, description, and tags.',
          },
          cwd: {
            type: 'string',
            description: 'Optional project root for checking installed status.',
          },
          include_builtin: {
            type: 'boolean',
            description: 'Include built-in core skills summary when companion daemon is online (default true).',
          },
        },
      },
      async execute(args = {}, ctx) {
        assertToolCallerTrusted(ctx);
        const params = new URLSearchParams();
        if (args.stack) params.set('stack', String(args.stack).slice(0, 64));
        if (args.category) params.set('category', String(args.category).slice(0, 64));
        if (args.query) params.set('query', String(args.query).slice(0, 256));
        const cwd = args.cwd || ctx?.directory || '';
        if (cwd) params.set('cwd', String(cwd).slice(0, 1024));
        if (args.include_builtin === false) params.set('include_builtin', 'false');
        const qs = params.toString();
        const reqPath = qs ? `/v1/skills/recommended?${qs}` : '/v1/skills/recommended';

        try {
          return await getDaemon(reqPath, ctx);
        } catch (err) {
          // Propagate caller aborts, HTTP responses (4xx/5xx), and malformed JSON;
          // only fail over to the offline catalog when the local daemon is unreachable.
          if (ctx?.abort?.aborted || err?.name === 'AbortError') {
            throw err;
          }
          if (err instanceof SyntaxError) {
            throw err;
          }
          if (err instanceof Error && /returned HTTP \d{3}/.test(err.message)) {
            throw err;
          }
          if (err instanceof Error && /Refusing (?:non-loopback|VibeSOP)/.test(err.message)) {
            throw err;
          }
          const filtered = filterFeaturedSkills({
            stack: args.stack,
            category: args.category,
            query: args.query,
          });
          return {
            featured: filtered.map((s) => ({ ...s, installed: null })),
            trusted_packs: { ...TRUSTED_PACKS },
            builtin_skills: [],
            stacks_available: getAvailableStacks(FEATURED_SKILLS),
            total_featured: filtered.length,
            total_builtin: 0,
            offline_fallback: true,
          };
        }
      },
    },

    install_skill: {
      description:
        'Audit and install an external skill pack via vibe serve PackInstaller (strict SkillSecurityAuditor pre-install gate). Accepts trusted pack names (superpowers, mattpocock, omx, gstack) or https://github.com/<owner>/<repo> when enabled on server.',
      args: {
        type: 'object',
        additionalProperties: false,
        required: ['source'],
        properties: {
          source: {
            type: 'string',
            description:
              'Trusted pack name (superpowers, mattpocock, omx, gstack) or https://github.com/<owner>/<repo> URL.',
          },
          scope: {
            type: 'string',
            enum: ['project', 'global'],
            description: 'Install target scope: "project" (.vibe/skills, default) or "global" (~/.config/skills).',
          },
          cwd: {
            type: 'string',
            description: 'Optional project root for project-scope installation.',
          },
          upgrade: {
            type: 'boolean',
            description: 'Allow updating an already-installed pack whose revision changed (default false).',
          },
        },
      },
      async execute(args, ctx) {
        const source = String(args.source || '').trim();
        if (!source) {
          throw new Error('Provide a non-empty "source" pack name or GitHub HTTPS URL.');
        }
        const scope = args.scope === 'global' ? 'global' : 'project';
        return postDaemon(
          '/v1/skills/install',
          {
            source: source.slice(0, 512),
            scope,
            cwd: args.cwd || ctx?.directory || null,
            upgrade: args.upgrade === true,
          },
          ctx,
          INSTALL_TIMEOUT_MS,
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
