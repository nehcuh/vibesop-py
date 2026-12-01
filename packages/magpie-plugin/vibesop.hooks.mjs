/**
 * Magpie Async Gateway Hook for VibeSOP (`magpie.hooks`).
 *
 * Implements `onRequest(body, ctx)` and `onResponse(reply, ctx)` following
 * `yetone/magpie/docs/subsystems/gateway-request-hooks.md`:
 *
 * - Trust gate: serves only host-derived `local` and `magpie-key` origins by
 *   default (never leaks local workspace skills to remote/gateway-key callers).
 * - Loopback SSRF guard: `daemonUrl` must point to 127.0.0.1 / localhost / ::1.
 * - Prompt-Cache-Safe: appends `<vibesop-skill-routing>` ONLY to the latest
 *   user turn, leaving system prompts, tools, model, stream, and history intact.
 * - Sub-agent aware: consumes `ctx.kind === "subagent"` to apply focused SOP
 *   thresholds for sub-agents while keeping main-session routing restrained.
 * - Fail-open & circuit-backed: daemon outage enters a backoff window so hooks
 *   pay 0ms when `vibe serve` is stopped (and cleanly supports M3 local fallback).
 */

import { createHash } from 'node:crypto';
import {
  appendToLatestUserTurn,
  detectSkillAdoption,
  findLatestUserTurn,
  formatSkillInjectionBlock,
} from './protocol.mjs';

const DEFAULT_DAEMON_URL = 'http://127.0.0.1:3489';
const DEFAULT_TIMEOUT_MS = 1200;
const DEFAULT_BACKOFF_MS = 30000;
const MAX_SESSIONS = 512;
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

const sessionCache = new Map();
let daemonDownUntil = 0;

export function resetState() {
  sessionCache.clear();
  daemonDownUntil = 0;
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

export function resolveOptions(raw = {}) {
  const opts = raw && typeof raw === 'object' ? raw : {};
  const rawTimeout = Number(opts.gatewayTimeoutMs);
  const timeoutMs = Number.isInteger(rawTimeout)
    ? Math.max(100, Math.min(30000, rawTimeout))
    : DEFAULT_TIMEOUT_MS;
  const rawBackoff = Number(opts.backoffMs);
  const backoffMs =
    Number.isFinite(rawBackoff) && rawBackoff >= 0 ? Math.min(300000, rawBackoff) : DEFAULT_BACKOFF_MS;
  const daemonUrl = String(opts.daemonUrl || DEFAULT_DAEMON_URL).trim().replace(/\/+$/, '');
  return {
    enabled: opts.enabled !== false,
    daemonUrl,
    authTokenEnv: String(opts.authTokenEnv || 'VIBE_SERVE_TOKEN').trim(),
    timeoutMs,
    backoffMs,
    subagentOnly: opts.subagentOnly === true,
    minConfidenceMain:
      typeof opts.minConfidenceMain === 'number' ? opts.minConfidenceMain : 0.72,
    minConfidenceSubagent:
      typeof opts.minConfidenceSubagent === 'number' ? opts.minConfidenceSubagent : 0.6,
    maxBytes: typeof opts.maxBytes === 'number' ? opts.maxBytes : 3200,
    allowAiTriage: opts.allowAiTriage === true,
    observeAdoption: opts.observeAdoption !== false,
    trustRemote: opts.trustRemote === true,
    localFallback: opts.localFallback !== false,
  };
}

function isTrustedOrigin(ctx, opts) {
  if (opts.trustRemote) return true;
  return ctx?.origin === 'local' || ctx?.origin === 'magpie-key';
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

async function callDaemonRoute(opts, payload, signal) {
  if (!isLoopbackUrl(opts.daemonUrl)) {
    return null;
  }
  if (Date.now() < daemonDownUntil) {
    return null;
  }
  try {
    const resp = await fetch(`${opts.daemonUrl}/v1/route`, {
      method: 'POST',
      headers: buildAuthHeaders(opts),
      body: JSON.stringify(payload),
      signal: composeSignal(signal, opts.timeoutMs),
    });
    if (!resp.ok) return null;
    const data = await resp.json();
    return data && typeof data === 'object' ? data : null;
  } catch (err) {
    // Only trip backoff on connectivity failures (not caller abort)
    if (!signal?.aborted) {
      daemonDownUntil = Date.now() + opts.backoffMs;
    }
    return null;
  }
}

/**
 * Optional local fallback hook (populated in M3 by local-engine.mjs).
 * Kept as a clean seam so M2 fails open with 0ms overhead when daemon is offline.
 */
let _localFallbackFn = null;
export function setLocalFallback(fn) {
  _localFallbackFn = typeof fn === 'function' ? fn : null;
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

  // Prefer Magpie's host-extracted query (which excludes client env notices),
  // falling back to the cleaned latest user turn text.
  const query =
    typeof ctx?.query === 'string' && ctx.query.trim()
      ? ctx.query.trim()
      : latest.cleanText;
  if (!query) return undefined;

  const sessionKey = ctx?.session ? `${ctx.session}:${ctx.kind || 'main'}` : '';
  const fp = turnFingerprint(sessionKey, ctx?.cwd, query);
  const prior = sessionKey ? sessionCache.get(sessionKey) : null;

  const minConfidence = isSubagent ? opts.minConfidenceSubagent : opts.minConfidenceMain;
  const startedAt = Date.now();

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

  let usedLocalFallback = false;
  if (!routeResult && opts.localFallback && _localFallbackFn) {
    try {
      routeResult = await _localFallbackFn({
        query,
        cwd: typeof ctx?.cwd === 'string' ? ctx.cwd : '',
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

  // Avoid repeatedly injecting the identical skill into the exact same session
  // on back-to-back tool-continuation turns with unchanged prompt fingerprint.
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
    ctx.state = {
      ...(ctx.state && typeof ctx.state === 'object' ? ctx.state : {}),
      vibesop: {
        skillId: routeResult.skill_id,
        skillFile: routeResult.skill_file || '',
        startedAt,
        usedLocalFallback,
      },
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
  if (Date.now() < daemonDownUntil) return;

  const protocol = String(ctx?.protocol || 'chat').toLowerCase();
  const skillAdopted =
    ctx?.success !== false &&
    detectSkillAdoption(reply, protocol, meta.skillId, meta.skillFile);

  try {
    await fetch(`${opts.daemonUrl}/v1/observe`, {
      method: 'POST',
      headers: buildAuthHeaders(opts),
      body: JSON.stringify({
        session: String(ctx?.session || ''),
        skill_id: String(meta.skillId),
        agent: String(ctx?.agent || ''),
        kind: ctx?.kind === 'subagent' ? 'subagent' : '',
        success: ctx?.success !== false,
        skill_adopted: skillAdopted,
        latency_ms: Math.max(0, Date.now() - Number(meta.startedAt || Date.now())),
      }),
      signal: AbortSignal.timeout(Math.min(opts.timeoutMs, 2000)),
    });
  } catch {
    // Best-effort fire-and-forget telemetry; never propagate errors.
  }
}
