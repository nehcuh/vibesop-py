/**
 * Magpie Async Gateway Hook for VibeSOP (`magpie.hooks`).
 *
 * Implements `onRequest(body, ctx)` and `onResponse(reply, ctx)` following
 * `yetone/magpie/docs/subsystems/gateway-request-hooks.md`:
 *
 * - Trust gate: serves only host-derived `local` and `magpie-key` origins by
 *   default (never leaks local workspace skills to remote/gateway-key callers).
 * - Loopback SSRF guard + `redirect: 'error'` on fetch.
 * - Prompt-Cache-Safe: appends `<vibesop-skill-routing>` ONLY to a terminal
 *   text-bearing user turn; tool_result-only continuations are never mutated.
 * - Options are clamped to companion daemon schema bounds (`maxBytes ∈ [256, 12000]`,
 *   `minConfidence ∈ [0, 1]`, `query ≤ 16000` chars) to avoid silent HTTP 422s.
 * - `ctx.state` is mutated in place so host references remain linked across
 *   `onRequest` and `onResponse`.
 */

import { createHash } from 'node:crypto';
import { resetLocalEngineCaches, routeLocally } from './local-engine.mjs';
import {
  appendToLatestUserTurn,
  detectSkillAdoption,
  findLatestUserTurn,
  formatSkillInjectionBlock,
} from './protocol.mjs';

const DEFAULT_PORT = 3489;
const DEFAULT_TIMEOUT_MS = 1200;
const DEFAULT_BACKOFF_MS = 30000;
const MAX_SESSIONS = 512;
const SESSION_TTL_MS = 30 * 60 * 1000;
const MAX_QUERY_CHARS = 16000;
const MAX_EXTRA_SKILL_DIRS = 16;
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

const sessionCache = new Map();
const daemonBackoffUntil = new Map();

export function resetState() {
  sessionCache.clear();
  daemonBackoffUntil.clear();
  resetLocalEngineCaches();
}

export function isLoopbackUrl(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
    return LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
  } catch {
    return false;
  }
}

function clampNumber(val, min, max, fallback) {
  const num = Number(val);
  if (!Number.isFinite(num)) return fallback;
  return Math.max(min, Math.min(max, num));
}

function sanitizeSkillDirs(rawDirs) {
  if (!Array.isArray(rawDirs)) return [];
  const cleaned = [];
  const seen = new Set();
  for (const item of rawDirs) {
    if (cleaned.length >= MAX_EXTRA_SKILL_DIRS) break;
    if (typeof item !== 'string') continue;
    const trimmed = item.trim();
    if (!trimmed || trimmed.includes('\0') || seen.has(trimmed)) continue;
    seen.add(trimmed);
    cleaned.push(trimmed);
  }
  return cleaned;
}

export function resolveOptions(raw = {}) {
  const opts = raw && typeof raw === 'object' ? raw : {};
  const rawTimeout = Number(opts.gatewayTimeoutMs);
  const timeoutMs = Number.isInteger(rawTimeout)
    ? Math.max(100, Math.min(30000, rawTimeout))
    : DEFAULT_TIMEOUT_MS;
  const backoffMs = clampNumber(opts.backoffMs, 0, 300000, DEFAULT_BACKOFF_MS);
  const port = Number.isInteger(Number(opts.port))
    ? Math.max(1, Math.min(65535, Number(opts.port)))
    : DEFAULT_PORT;
  const daemonUrl = String(opts.daemonUrl || `http://127.0.0.1:${port}`)
    .trim()
    .replace(/\/+$/, '');
  return {
    enabled: opts.enabled !== false,
    port,
    daemonUrl,
    authTokenEnv: String(opts.authTokenEnv || 'VIBE_SERVE_TOKEN').trim(),
    timeoutMs,
    backoffMs,
    subagentOnly: opts.subagentOnly === true,
    minConfidenceMain: clampNumber(opts.minConfidenceMain, 0, 1, 0.72),
    minConfidenceSubagent: clampNumber(opts.minConfidenceSubagent, 0, 1, 0.6),
    maxBytes: Math.round(clampNumber(opts.maxBytes, 256, 12000, 3200)),
    allowAiTriage: opts.allowAiTriage === true,
    observeAdoption: opts.observeAdoption !== false,
    trustRemote: opts.trustRemote === true,
    localFallback: opts.localFallback !== false,
    skillDirs: sanitizeSkillDirs(opts.skillDirs),
  };
}

function isTrustedOrigin(ctx, opts) {
  if (opts.trustRemote) return true;
  return ctx?.origin === 'local' || ctx?.origin === 'magpie-key';
}

function getSessionEntry(key) {
  const entry = sessionCache.get(key);
  if (!entry) return null;
  if (Date.now() - entry.ts > SESSION_TTL_MS) {
    sessionCache.delete(key);
    return null;
  }
  return entry;
}

function retainSession(key, value) {
  sessionCache.delete(key);
  sessionCache.set(key, value);
  while (sessionCache.size > MAX_SESSIONS) {
    const oldest = sessionCache.keys().next().value;
    sessionCache.delete(oldest);
  }
}

function buildAuthHeaders(opts) {
  const headers = { 'Content-Type': 'application/json' };
  const token = opts.authTokenEnv ? process.env[opts.authTokenEnv] : '';
  if (token && token.trim()) {
    headers.Authorization = `Bearer ${token.trim()}`;
  }
  return headers;
}

function composeSignal(parentSignal, timeoutMs) {
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  if (parentSignal && typeof AbortSignal.any === 'function') {
    return AbortSignal.any([parentSignal, timeoutSignal]);
  }
  return timeoutSignal;
}

function turnFingerprint(session, cwd, query) {
  return createHash('sha256')
    .update(JSON.stringify([session || '', cwd || '', query]))
    .digest('hex')
    .slice(0, 16);
}

function isBackedOff(daemonUrl) {
  const until = daemonBackoffUntil.get(daemonUrl) || 0;
  return Date.now() < until;
}

function armBackoff(daemonUrl, backoffMs) {
  if (backoffMs > 0) {
    daemonBackoffUntil.set(daemonUrl, Date.now() + backoffMs);
  }
}

async function callDaemonRoute(opts, payload, signal) {
  if (!isLoopbackUrl(opts.daemonUrl)) {
    return null;
  }
  if (isBackedOff(opts.daemonUrl)) {
    return null;
  }
  let resp;
  try {
    resp = await fetch(`${opts.daemonUrl}/v1/route`, {
      method: 'POST',
      headers: buildAuthHeaders(opts),
      body: JSON.stringify(payload),
      redirect: 'error',
      signal: composeSignal(signal, opts.timeoutMs),
    });
  } catch {
    if (!signal?.aborted) {
      armBackoff(opts.daemonUrl, opts.backoffMs);
    }
    return null;
  }

  if (!resp.ok) {
    // Arm backoff on server outages/auth failures so outage paths don't repeatedly stall
    if (resp.status >= 500 || resp.status === 401 || resp.status === 403) {
      armBackoff(opts.daemonUrl, opts.backoffMs);
    }
    return null;
  }

  try {
    const data = await resp.json();
    return data && typeof data === 'object' ? data : null;
  } catch {
    return null;
  }
}

/**
 * Local fallback router (defaults to pure-JS `routeLocally`; overridable for tests).
 */
let _localFallbackFn = routeLocally;
export function setLocalFallback(fn) {
  _localFallbackFn = typeof fn === 'function' ? fn : routeLocally;
}

export async function onRequest(body, ctx) {
  const opts = resolveOptions(ctx?.options);
  if (!opts.enabled) return undefined;
  if (!isTrustedOrigin(ctx, opts)) return undefined;

  const isSubagent = ctx?.kind === 'subagent';
  if (opts.subagentOnly && !isSubagent) return undefined;

  const protocol = String(ctx?.protocol || 'chat').toLowerCase();
  const latest = findLatestUserTurn(body, protocol);
  if (!latest || latest.hasOwnBlock) return undefined;

  const rawQuery =
    typeof ctx?.query === 'string' && ctx.query.trim()
      ? ctx.query.trim()
      : latest.cleanText;
  const query = rawQuery.slice(0, MAX_QUERY_CHARS).trim();
  if (!query) return undefined;

  const sessionKey = ctx?.session ? `${ctx.session}:${ctx.kind || 'main'}` : '';
  const fp = turnFingerprint(sessionKey, ctx?.cwd, query);
  const prior = sessionKey ? getSessionEntry(sessionKey) : null;

  const minConfidence = isSubagent ? opts.minConfidenceSubagent : opts.minConfidenceMain;
  const routeStartedAt = Date.now();

  let routeResult = await callDaemonRoute(
    opts,
    {
      query,
      cwd: typeof ctx?.cwd === 'string' && ctx.cwd.trim() ? ctx.cwd.trim() : null,
      agent: String(ctx?.agent || ''),
      kind: isSubagent ? 'subagent' : '',
      session: String(ctx?.session || ''),
      allow_ai_triage: opts.allowAiTriage,
      min_confidence: minConfidence,
      max_bytes: opts.maxBytes,
    },
    ctx?.signal,
  );
  const routeLatencyMs = Math.max(0, Date.now() - routeStartedAt);

  let usedLocalFallback = false;
  if (!routeResult && opts.localFallback && _localFallbackFn) {
    try {
      routeResult = await _localFallbackFn({
        query,
        cwd: typeof ctx?.cwd === 'string' ? ctx.cwd : '',
        extraSkillDirs: opts.skillDirs,
        kind: isSubagent ? 'subagent' : '',
        minConfidence,
        maxBytes: opts.maxBytes,
      });
      usedLocalFallback = Boolean(routeResult);
    } catch {
      routeResult = null;
    }
  }

  if (!routeResult || !routeResult.matched || !routeResult.skill_id) {
    return undefined;
  }

  if (prior && prior.skillId === routeResult.skill_id && prior.fp === fp) {
    return undefined;
  }

  const injectionBlock = formatSkillInjectionBlock(routeResult, opts.maxBytes);
  if (!injectionBlock) return undefined;

  const mutated = appendToLatestUserTurn(body, protocol, injectionBlock);
  if (!mutated) return undefined;

  if (sessionKey) {
    retainSession(sessionKey, {
      skillId: routeResult.skill_id,
      fp,
      ts: Date.now(),
    });
  }

  if (ctx && typeof ctx === 'object') {
    // Mutate ctx.state in place so host-held object references remain linked
    if (!ctx.state || typeof ctx.state !== 'object') {
      ctx.state = {};
    }
    ctx.state.vibesop = {
      skillId: routeResult.skill_id,
      skillFile: routeResult.skill_file || '',
      routeLatencyMs,
      usedLocalFallback,
    };
    if (typeof ctx.report === 'function') {
      ctx.report('vibesop_routed', Buffer.byteLength(injectionBlock, 'utf8'));
    }
  }

  return mutated;
}

export async function onResponse(reply, ctx) {
  const opts = resolveOptions(ctx?.options);
  if (!opts.enabled || !opts.observeAdoption) return;
  if (!isTrustedOrigin(ctx, opts)) return;
  if (!isLoopbackUrl(opts.daemonUrl)) return;

  const meta = ctx?.state?.vibesop;
  if (!meta || !meta.skillId || meta.usedLocalFallback) return;
  if (isBackedOff(opts.daemonUrl)) return;

  const protocol = String(ctx?.protocol || 'chat').toLowerCase();
  const skillAdopted =
    ctx?.success !== false &&
    detectSkillAdoption(reply, protocol, meta.skillId, meta.skillFile);

  try {
    const resp = await fetch(`${opts.daemonUrl}/v1/observe`, {
      method: 'POST',
      headers: buildAuthHeaders(opts),
      body: JSON.stringify({
        session: String(ctx?.session || ''),
        skill_id: String(meta.skillId),
        agent: String(ctx?.agent || ''),
        kind: ctx?.kind === 'subagent' ? 'subagent' : '',
        success: ctx?.success !== false,
        skill_adopted: skillAdopted,
        latency_ms: Number(meta.routeLatencyMs || 0),
      }),
      redirect: 'error',
      signal: AbortSignal.timeout(Math.min(opts.timeoutMs, 2000)),
    });
    if (!resp.ok && (resp.status >= 500 || resp.status === 401 || resp.status === 403)) {
      armBackoff(opts.daemonUrl, opts.backoffMs);
    }
  } catch {
    armBackoff(opts.daemonUrl, opts.backoffMs);
  }
}
