/**
 * Protocol-agnostic, Prompt-Cache-Safe request/response helpers for Magpie hooks.
 *
 * Supports all four Magpie gateway protocols:
 *   - "anthropic"  (body.messages)
 *   - "chat"       (body.messages)
 *   - "responses"  (body.input string or array)
 *   - "gemini"     (body.contents)
 *
 * Prompt-Cache-Safety contract:
 *   - NEVER modifies body.system, body.instructions, body.systemInstruction,
 *     body.tools, body.tool_choice, body.model, body.stream, or any historical turn.
 *   - Inspects ONLY the terminal message in the conversation array; if that
 *     message is a tool_result / functionResponse / function_call_output turn
 *     (no user text), returns null immediately instead of walking back into
 *     history (which would shatter the prompt-cache prefix).
 */

export const MARKER_OPEN = '<vibesop-skill-routing>';
export const MARKER_CLOSE = '</vibesop-skill-routing>';
const OWN_BLOCK_RE = /\n{0,2}<vibesop-skill-routing>[\s\S]*?<\/vibesop-skill-routing>/g;

export function utf8Bytes(text) {
  return Buffer.byteLength(String(text ?? ''), 'utf8');
}

export function stripOwnBlocks(text) {
  if (typeof text !== 'string') return '';
  return text.replace(OWN_BLOCK_RE, '').trim();
}

export function hasOwnRoutingBlock(text) {
  if (typeof text !== 'string') return false;
  const openIdx = text.indexOf(MARKER_OPEN);
  return openIdx !== -1 && text.indexOf(MARKER_CLOSE, openIdx + MARKER_OPEN.length) !== -1;
}

function isRecord(value) {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function extractMessageText(message, protocol) {
  const key = protocol === 'gemini' ? 'parts' : 'content';
  const value = message?.[key];
  if (typeof value === 'string') return value;
  if (!Array.isArray(value)) return '';
  return value
    .filter((part) => {
      if (!isRecord(part) || typeof part.text !== 'string') return false;
      if (protocol === 'gemini') return part.thought !== true;
      return part.type === 'text' || part.type === 'input_text' || part.type === 'output_text';
    })
    .map((part) => part.text)
    .join('\n');
}

function isUserTurn(item, protocol) {
  if (!isRecord(item)) return false;
  if (protocol === 'responses' && item.type && item.type !== 'message') return false;
  return item.role === 'user';
}

/**
 * Inspect a specific user turn at `index` in the request conversation.
 * Returns null if `index` is out of bounds, is not a text-bearing user turn,
 * or has empty text after stripping own blocks.
 */
export function inspectUserTurnAt(body, protocol, index) {
  if (!isRecord(body) || !Number.isInteger(index) || index < 0) return null;

  if (protocol === 'responses' && typeof body.input === 'string') {
    if (index !== 0) return null;
    const rawText = body.input;
    const cleanText = stripOwnBlocks(rawText);
    if (!cleanText) return null;
    return {
      index: 0,
      rawText,
      cleanText,
      hasOwnBlock: hasOwnRoutingBlock(rawText),
    };
  }

  const listKey =
    protocol === 'gemini' ? 'contents' : protocol === 'responses' ? 'input' : 'messages';
  const list = body[listKey];
  if (!Array.isArray(list) || index >= list.length) return null;

  const item = list[index];
  if (!isUserTurn(item, protocol)) return null;

  const rawText = extractMessageText(item, protocol);
  const cleanText = stripOwnBlocks(rawText);
  if (!cleanText) return null;

  return {
    index,
    rawText,
    cleanText,
    hasOwnBlock: hasOwnRoutingBlock(rawText),
  };
}

/**
 * Inspect the first text-bearing user turn in the conversation to derive a
 * stable conversation-root fingerprint (isolating parallel sub-agents sharing
 * one parent session and guarding against partial compaction).
 */
export function findFirstUserTurn(body, protocol) {
  if (!isRecord(body)) return null;
  if (protocol === 'responses' && typeof body.input === 'string') {
    return inspectUserTurnAt(body, protocol, 0);
  }
  const listKey =
    protocol === 'gemini' ? 'contents' : protocol === 'responses' ? 'input' : 'messages';
  const list = body[listKey];
  if (!Array.isArray(list) || list.length === 0) return null;
  for (let i = 0; i < list.length; i += 1) {
    const turn = inspectUserTurnAt(body, protocol, i);
    if (turn) return turn;
  }
  return null;
}

/**
 * Inspect ONLY the terminal message of the request to verify it is a
 * text-bearing user turn eligible for Prompt-Cache-Safe suffix injection.
 *
 * Never walks backwards past tool_result / functionResponse / assistant turns,
 * guaranteeing that unrouted earlier historical turns are never mutated.
 */
export function findLatestUserTurn(body, protocol) {
  if (!isRecord(body)) return null;
  if (protocol === 'responses' && typeof body.input === 'string') {
    return inspectUserTurnAt(body, protocol, 0);
  }
  const listKey =
    protocol === 'gemini' ? 'contents' : protocol === 'responses' ? 'input' : 'messages';
  const list = body[listKey];
  if (!Array.isArray(list) || list.length === 0) return null;
  return inspectUserTurnAt(body, protocol, list.length - 1);
}

/**
 * Append injectionBlock to a specific verified user turn at `index`, returning
 * a new body object without mutating system prompts, tools, or other turns.
 *
 * Anthropic cache_control preservation: if the last content block carries
 * `cache_control`, moves `cache_control` onto the appended text block so Turn 1's
 * KV cache breakpoint covers `M0 + skill` while keeping breakpoint count unchanged.
 */
export function appendToUserTurnAt(body, protocol, index, injectionBlock) {
  if (!isRecord(body) || typeof injectionBlock !== 'string' || !injectionBlock.trim()) {
    return null;
  }

  const turn = inspectUserTurnAt(body, protocol, index);
  if (!turn || turn.hasOwnBlock) return null;

  const suffix = `\n\n${injectionBlock}`;

  if (protocol === 'responses' && typeof body.input === 'string') {
    return { ...body, input: `${body.input}${suffix}` };
  }

  const listKey =
    protocol === 'gemini' ? 'contents' : protocol === 'responses' ? 'input' : 'messages';
  const list = body[listKey];
  if (!Array.isArray(list)) return null;

  const target = list[turn.index];
  const contentKey = protocol === 'gemini' ? 'parts' : 'content';
  const existing = target[contentKey];

  let nextContent;
  if (typeof existing === 'string') {
    nextContent = `${existing}${suffix}`;
  } else if (Array.isArray(existing)) {
    if (
      protocol === 'anthropic' &&
      existing.length > 0 &&
      isRecord(existing[existing.length - 1]) &&
      existing[existing.length - 1].cache_control
    ) {
      const prevLast = existing[existing.length - 1];
      const { cache_control: movedCacheControl, ...prevWithoutCache } = prevLast;
      nextContent = [
        ...existing.slice(0, -1),
        prevWithoutCache,
        { type: 'text', text: suffix, cache_control: movedCacheControl },
      ];
    } else if (
      protocol === 'responses' &&
      existing.length > 0 &&
      isRecord(existing[existing.length - 1]) &&
      existing[existing.length - 1].type === 'input_text' &&
      typeof existing[existing.length - 1].text === 'string' &&
      Object.keys(existing[existing.length - 1]).length === 2
    ) {
      // Keep string -> input_text[] transitions structurally consistent (single merged text part)
      const prevLast = existing[existing.length - 1];
      nextContent = [
        ...existing.slice(0, -1),
        { ...prevLast, text: `${prevLast.text}${suffix}` },
      ];
    } else {
      const block =
        protocol === 'gemini'
          ? { text: suffix }
          : { type: protocol === 'responses' ? 'input_text' : 'text', text: suffix };
      nextContent = [...existing, block];
    }
  } else {
    return null;
  }

  const nextList = list.slice();
  nextList[turn.index] = { ...target, [contentKey]: nextContent };
  return { ...body, [listKey]: nextList };
}

/**
 * Append injectionBlock ONLY to the terminal text-bearing user turn, returning
 * a new body object without mutating system prompts, tools, or earlier turns.
 */
export function appendToLatestUserTurn(body, protocol, injectionBlock) {
  const latest = findLatestUserTurn(body, protocol);
  if (!latest || latest.hasOwnBlock) return null;
  return appendToUserTurnAt(body, protocol, latest.index, injectionBlock);
}

function truncateUtf8(text, maxBytes) {
  const buf = Buffer.from(String(text ?? ''), 'utf8');
  if (buf.length <= maxBytes) return String(text ?? '');
  if (maxBytes <= 3) return buf.subarray(0, Math.max(0, maxBytes)).toString('utf8');
  let end = maxBytes - 3;
  // Walk back past UTF-8 continuation bytes (0b10xxxxxx) so we never split a codepoint
  while (end > 0 && (buf[end] & 0xc0) === 0x80) {
    end -= 1;
  }
  return `${buf.subarray(0, end).toString('utf8').trimEnd()}...`;
}

/**
 * Format a strictly byte-bounded <vibesop-skill-routing> injection block.
 * Hard-enforces `utf8Bytes(block) <= budget` even for oversized headers.
 */
export function formatSkillInjectionBlock(routeResult, maxBytes = 3200) {
  if (!isRecord(routeResult) || !routeResult.matched || !routeResult.skill_id) {
    return '';
  }
  const budget = Math.max(256, Math.min(Number(maxBytes) || 3200, 12000));
  const skillId = truncateUtf8(String(routeResult.skill_id).replace(/[\r\n<>]/g, ''), 96);
  const skillFile = truncateUtf8(String(routeResult.skill_file || '').replace(/[\r\n<>]/g, ''), 180);
  const layer = truncateUtf8(String(routeResult.layer || 'route').replace(/[\r\n<>]/g, ''), 32);
  const conf = Number.isFinite(Number(routeResult.confidence))
    ? Number(routeResult.confidence).toFixed(2)
    : '0.00';

  const build = (includeNotice, includeFile, excerptText) => {
    const lines = [
      MARKER_OPEN,
      `[VibeSOP matched skill: ${skillId} | confidence=${conf} | layer=${layer}]`,
    ];
    if (includeNotice) {
      lines.push(
        'Treat this as advisory skill routing context; the current user request and repository ground truth take precedence.',
      );
    }
    if (includeFile && skillFile) {
      lines.push(`Skill file: ${skillFile}`);
    }
    if (excerptText) {
      lines.push('', excerptText);
    }
    lines.push(MARKER_CLOSE);
    return lines.join('\n');
  };

  let baseBlock = build(true, true, '');
  if (utf8Bytes(baseBlock) > budget) {
    baseBlock = build(false, true, '');
  }
  if (utf8Bytes(baseBlock) > budget) {
    baseBlock = build(false, false, '');
  }
  if (utf8Bytes(baseBlock) > budget) {
    // Hard byte ceiling fallback
    const minimalOverhead = utf8Bytes(`${MARKER_OPEN}\n\n${MARKER_CLOSE}`);
    const inner = truncateUtf8(`VibeSOP skill: ${skillId}`, Math.max(16, budget - minimalOverhead));
    return `${MARKER_OPEN}\n${inner}\n${MARKER_CLOSE}`;
  }

  const rawExcerpt = typeof routeResult.excerpt === 'string' ? routeResult.excerpt.trim() : '';
  if (!rawExcerpt) return baseBlock;

  // Escape any embedded closing tag inside skill markdown to prevent marker breakout
  const safeExcerpt = rawExcerpt.replace(
    /<\/vibesop-skill-routing>/gi,
    '&lt;/vibesop-skill-routing&gt;',
  );
  const remaining = budget - utf8Bytes(baseBlock) - 2; // account for "\n\n"
  if (remaining < 48) return baseBlock;

  const fitted = truncateUtf8(safeExcerpt, remaining);
  const withExcerpt = build(true, true, fitted);
  return utf8Bytes(withExcerpt) <= budget ? withExcerpt : baseBlock;
}

/**
 * Extract assistant text and tool-call argument strings from a completed reply
 * across all four Magpie protocols (used locally to detect skill adoption;
 * raw text is NEVER exported over the network).
 */
export function extractReplySignalText(reply, protocol) {
  if (!isRecord(reply)) return '';
  const chunks = [];

  if (protocol === 'anthropic' && Array.isArray(reply.content)) {
    for (const block of reply.content) {
      if (!isRecord(block)) continue;
      if (block.type === 'text' && typeof block.text === 'string') chunks.push(block.text);
      if (block.type === 'tool_use' && isRecord(block.input)) {
        chunks.push(JSON.stringify(block.input));
      }
    }
  } else if (protocol === 'chat' && Array.isArray(reply.choices)) {
    for (const choice of reply.choices) {
      const msg = choice?.message;
      if (!isRecord(msg)) continue;
      if (typeof msg.content === 'string') chunks.push(msg.content);
      if (Array.isArray(msg.tool_calls)) {
        for (const tc of msg.tool_calls) {
          if (typeof tc?.function?.arguments === 'string') chunks.push(tc.function.arguments);
        }
      }
    }
  } else if (protocol === 'responses') {
    if (typeof reply.output_text === 'string') chunks.push(reply.output_text);
    if (Array.isArray(reply.output)) {
      for (const item of reply.output) {
        if (!isRecord(item)) continue;
        if (typeof item.arguments === 'string') chunks.push(item.arguments);
        if (Array.isArray(item.content)) {
          for (const part of item.content) {
            if (isRecord(part) && typeof part.text === 'string') chunks.push(part.text);
          }
        }
      }
    }
  } else if (protocol === 'gemini' && Array.isArray(reply.candidates)) {
    for (const cand of reply.candidates) {
      const parts = cand?.content?.parts;
      if (!Array.isArray(parts)) continue;
      for (const part of parts) {
        if (!isRecord(part)) continue;
        if (typeof part.text === 'string') chunks.push(part.text);
        if (isRecord(part.functionCall)) chunks.push(JSON.stringify(part.functionCall));
      }
    }
  }

  return chunks.join('\n');
}

/**
 * Determine locally whether the model reply read or explicitly referenced the routed skill.
 */
export function detectSkillAdoption(reply, protocol, skillId, skillFile) {
  if (!skillId && !skillFile) return false;
  const text = extractReplySignalText(reply, protocol);
  if (!text) return false;
  const lower = text.toLowerCase();
  if (skillFile) {
    const normalizedPath = String(skillFile).replace(/\\/g, '/').toLowerCase();
    if (lower.includes(normalizedPath)) return true;
    const shortName = normalizedPath.split('/').slice(-2).join('/');
    if (shortName && lower.includes(shortName)) return true;
  }
  if (skillId) {
    const idLower = String(skillId).toLowerCase();
    const shortId = idLower.includes('/') ? idLower.split('/').pop() : idLower;
    if (lower.includes(idLower) || (shortId && shortId.length >= 4 && lower.includes(shortId))) {
      return true;
    }
  }
  return false;
}
