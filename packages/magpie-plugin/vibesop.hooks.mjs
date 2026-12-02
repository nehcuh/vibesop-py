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
  appendToUserTurnAt,
  detectSkillAdoption,
  findFirstUserTurn,
  findLatestUserTurn,
  formatSkillInjectionBlock,
  inspectUserTurnAt,
} from './protocol.mjs';

const DEFAULT_PORT = 3489;
const DEFAULT_TIMEOUT_MS = 1200;
const DEFAULT_BACKOFF_MS = 30000;
const MAX_SESSIONS = 256;
const MAX_ANCHORS_PER_SESSION = 16;
const SESSION_TTL_MS = 30 * 60 * 1000;
const MAX_QUERY_CHARS = 16000;
const MAX_EXTRA_SKILL_DIRS = 16;
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

// Map<sessionKey, Map<anchorKey, { protocol, cwd, index, textHash, skillId, skillFile, injectionBlock, ts }>>
const sessionAnchors = new Map();
const daemonBackoffUntil = new Map();

export function resetState() {
  sessionAnchors.clear();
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
    stickyReplay: opts.stickyReplay !== false,
    skillDirs: sanitizeSkillDirs(opts.skillDirs),
  };
}

function isTrustedOrigin(ctx, opts) {
  if (opts.trustRemote) return true;
  return ctx?.origin === 'local' || ctx?.origin === 'magpie-key';
}

function hashTurnText(cleanText) {
  return createHash('sha256').update(String(cleanText || '')).digest('hex').slice(0, 24);
}

function getActiveSessionAnchors(sessionKey) {
  const map = sessionAnchors.get(sessionKey);
  if (!map) return null;
  const now = Date.now();
  for (const [k, anchor] of map) {
    if (now - anchor.ts > SESSION_TTL_MS) {
      map.delete(k);
    }
  }
  if (map.size === 0) {
    sessionAnchors.delete(sessionKey);
    return null;
  }
  // Refresh session LRU position
  sessionAnchors.delete(sessionKey);
  sessionAnchors.set(sessionKey, map);
  return map;
}

function buildAnchorKey(anchor) {
  return [
    anchor.protocol,
    anchor.agent,
    anchor.cwd,
    anchor.previousResponseId,
    anchor.rootHash,
    anchor.index,
    anchor.textHash,
    anchor.queryHash,
  ].join('|');
}

function retainSessionAnchor(sessionKey, anchor) {
  let map = getActiveSessionAnchors(sessionKey);
  if (!map) {
    map = new Map();
    sessionAnchors.set(sessionKey, map);
  }
  const anchorKey = buildAnchorKey(anchor);
  map.delete(anchorKey);
  map.set(anchorKey, anchor);
  while (map.size > MAX_ANCHORS_PER_SESSION) {
    const oldestKey = map.keys().next().value;
    map.delete(oldestKey);
  }
  while (sessionAnchors.size > MAX_SESSIONS) {
    const oldestSession = sessionAnchors.keys().next().value;
    sessionAnchors.delete(oldestSession);
  }
}

function getConversationTerminalIndex(body, protocol) {
  if (!body || typeof body !== 'object') return -1;
  if (protocol === 'responses' && typeof body.input === 'string') return 0;
  const listKey =
    protocol === 'gemini' ? 'contents' : protocol === 'responses' ? 'input' : 'messages';
  const list = body[listKey];
  return Array.isArray(list) ? list.length - 1 : -1;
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
  const normalizedCwd = typeof ctx?.cwd === 'string' && ctx.cwd.trim() ? ctx.cwd.trim() : '';
  const normalizedAgent = typeof ctx?.agent === 'string' ? ctx.agent.trim() : '';
  const rawSession = typeof ctx?.session === 'string' ? ctx.session.trim() : '';
  const sessionKey = rawSession ? `${rawSession}:${ctx.kind || 'main'}` : '';
  const previousResponseId =
    protocol === 'responses' && typeof body?.previous_response_id === 'string'
      ? body.previous_response_id.trim()
      : '';
  const firstUserTurn = findFirstUserTurn(body, protocol);
  const rootHash = firstUserTurn ? hashTurnText(firstUserTurn.cleanText) : '';
  const terminalIndex = getConversationTerminalIndex(body, protocol);
  const explicitCtxQuery =
    typeof ctx?.query === 'string' && ctx.query.trim() ? ctx.query.trim() : '';
  const explicitCtxQueryHash = explicitCtxQuery ? hashTurnText(explicitCtxQuery) : '';

  let workingBody = body;
  let replayedCount = 0;
  let replayedBytes = 0;
  let lastReplayedAnchor = null;

  // Step A: Sticky Deterministic Replay — re-attach byte-identical skill blocks onto
  // previously routed turns of this session so upstream Prompt Cache prefixes stay 100%
  // consistent across Turn 1 -> Turn 2 (tool_result) -> Turn N and Turn 1 retries.
  if (opts.stickyReplay && sessionKey && rootHash) {
    const anchors = getActiveSessionAnchors(sessionKey);
    if (anchors) {
      const now = Date.now();
      const snapshot = [...anchors.entries()];
      for (const [anchorKey, anchor] of snapshot) {
        if (
          anchor.protocol !== protocol ||
          anchor.agent !== normalizedAgent ||
          anchor.cwd !== normalizedCwd ||
          anchor.previousResponseId !== previousResponseId ||
          anchor.rootHash !== rootHash
        ) {
          continue;
        }
        if (Buffer.byteLength(anchor.injectionBlock, 'utf8') > opts.maxBytes) {
          continue;
        }
        // If replaying onto the terminal turn and caller supplied an explicit ctx.query,
        // require queryHash parity so distinct ctx.query overrides never collide.
        if (
          anchor.index === terminalIndex &&
          explicitCtxQueryHash &&
          anchor.queryHash !== explicitCtxQueryHash
        ) {
          continue;
        }
        const existingTurn = inspectUserTurnAt(workingBody, protocol, anchor.index);
        if (!existingTurn || existingTurn.hasOwnBlock) continue;
        if (hashTurnText(existingTurn.cleanText) !== anchor.textHash) continue;
        const replayed = appendToUserTurnAt(
          workingBody,
          protocol,
          anchor.index,
          anchor.injectionBlock,
        );
        if (replayed) {
          workingBody = replayed;
          anchor.ts = now;
          // Refresh anchor LRU order so active Turn-0 prefix anchors are not evicted first
          anchors.delete(anchorKey);
          anchors.set(anchorKey, anchor);
          replayedCount += 1;
          replayedBytes += Buffer.byteLength(anchor.injectionBlock, 'utf8');
          if (!lastReplayedAnchor || anchor.index >= lastReplayedAnchor.index) {
            lastReplayedAnchor = anchor;
          }
        }
      }
    }
  }

  // Step B: Route ONLY if the terminal message is a fresh, uninjected text-bearing user turn.
  const latest = findLatestUserTurn(workingBody, protocol);
  let freshlyMutated = false;

  if (latest && !latest.hasOwnBlock) {
    const rawQuery = explicitCtxQuery || latest.cleanText;
    const query = rawQuery.slice(0, MAX_QUERY_CHARS).trim();

    if (query) {
      const minConfidence = isSubagent ? opts.minConfidenceSubagent : opts.minConfidenceMain;
      const routeStartedAt = Date.now();

      let routeResult = await callDaemonRoute(
        opts,
        {
          query,
          cwd: normalizedCwd || null,
          agent: normalizedAgent,
          kind: isSubagent ? 'subagent' : '',
          session: rawSession,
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
            cwd: normalizedCwd,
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

      if (routeResult && routeResult.matched && routeResult.skill_id) {
        const injectionBlock = formatSkillInjectionBlock(routeResult, opts.maxBytes);
        if (injectionBlock) {
          const mutated = appendToUserTurnAt(workingBody, protocol, latest.index, injectionBlock);
          if (mutated) {
            workingBody = mutated;
            freshlyMutated = true;

            if (opts.stickyReplay && sessionKey && rootHash) {
              retainSessionAnchor(sessionKey, {
                protocol,
                agent: normalizedAgent,
                cwd: normalizedCwd,
                previousResponseId,
                rootHash,
                index: latest.index,
                textHash: hashTurnText(latest.cleanText),
                queryHash: hashTurnText(rawQuery),
                skillId: routeResult.skill_id,
                skillFile: routeResult.skill_file || '',
                injectionBlock,
                ts: Date.now(),
              });
            }

            if (ctx && typeof ctx === 'object') {
              if (!ctx.state || typeof ctx.state !== 'object') {
                ctx.state = {};
              }
              ctx.state.vibesop = {
                skillId: routeResult.skill_id,
                skillFile: routeResult.skill_file || '',
                routeLatencyMs,
                usedLocalFallback,
                replayed: false,
                replayedCount,
              };
              if (typeof ctx.report === 'function') {
                ctx.report('vibesop_routed', Buffer.byteLength(injectionBlock, 'utf8'));
              }
            }
          }
        }
      }
    }
  }

  if (!freshlyMutated && replayedCount > 0) {
    if (ctx && typeof ctx === 'object') {
      if (!ctx.state || typeof ctx.state !== 'object') {
        ctx.state = {};
      }
      ctx.state.vibesop = {
        skillId: lastReplayedAnchor.skillId,
        skillFile: lastReplayedAnchor.skillFile,
        routeLatencyMs: 0,
        usedLocalFallback: false,
        replayed: true,
        replayedCount,
      };
      if (typeof ctx.report === 'function') {
        ctx.report('vibesop_replayed', replayedBytes);
      }
    }
    return workingBody;
  }

  return freshlyMutated ? workingBody : undefined;
}

export async function onResponse(reply, ctx) {
  const opts = resolveOptions(ctx?.options);
  if (!opts.enabled || !opts.observeAdoption) return;
  if (!isTrustedOrigin(ctx, opts)) return;
  if (!isLoopbackUrl(opts.daemonUrl)) return;

  const meta = ctx?.state?.vibesop;
  // Skip telemetry on replay-only turns so multi-turn tool loops don't inflate observation counters
  if (!meta || !meta.skillId || meta.usedLocalFallback || meta.replayed) return;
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
