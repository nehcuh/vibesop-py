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
 *   - ONLY appends a bounded <vibesop-skill-routing> block to the latest user turn.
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
 * Find the latest user turn across any Magpie protocol.
 * Returns { index, rawText, cleanText, hasOwnBlock } or null.
 */
export function findLatestUserTurn(body, protocol) {
  if (!isRecord(body)) return null;

  if (protocol === 'responses' && typeof body.input === 'string') {
    const rawText = body.input;
    const cleanText = stripOwnBlocks(rawText);
    if (!cleanText) return null;
    return {
      index: 0,
      rawText,
      cleanText,
      hasOwnBlock: rawText.includes(MARKER_OPEN) && rawText.includes(MARKER_CLOSE),
    };
  }

  const listKey =
    protocol === 'gemini' ? 'contents' : protocol === 'responses' ? 'input' : 'messages';
  const list = body[listKey];
  if (!Array.isArray(list) || list.length === 0) return null;

  for (let i = list.length - 1; i >= 0; i -= 1) {
    const item = list[i];
    if (!isUserTurn(item, protocol)) continue;
    const rawText = extractMessageText(item, protocol);
    const cleanText = stripOwnBlocks(rawText);
    if (!cleanText) continue;
    return {
      index: i,
      rawText,
      cleanText,
      hasOwnBlock: rawText.includes(MARKER_OPEN) && rawText.includes(MARKER_CLOSE),
    };
  }
  return null;
}

/**
 * Append injectionBlock ONLY to the latest user turn, returning a new body
 * object without mutating system prompts, tool definitions, or earlier turns.
 */
export function appendToLatestUserTurn(body, protocol, injectionBlock) {
  if (!isRecord(body) || typeof injectionBlock !== 'string' || !injectionBlock.trim()) {
    return null;
  }

  const latest = findLatestUserTurn(body, protocol);
  if (!latest || latest.hasOwnBlock) return null;

  const suffix = `\n\n${injectionBlock}`;

  if (protocol === 'responses' && typeof body.input === 'string') {
    return { ...body, input: `${body.input}${suffix}` };
  }

  const listKey =
    protocol === 'gemini' ? 'contents' : protocol === 'responses' ? 'input' : 'messages';
  const list = body[listKey];
  if (!Array.isArray(list)) return null;

  const target = list[latest.index];
  const contentKey = protocol === 'gemini' ? 'parts' : 'content';
  const existing = target[contentKey];

  let nextContent;
  if (typeof existing === 'string') {
    nextContent = `${existing}${suffix}`;
  } else if (Array.isArray(existing)) {
    const block =
      protocol === 'gemini'
        ? { text: suffix }
        : { type: protocol === 'responses' ? 'input_text' : 'text', text: suffix };
    nextContent = [...existing, block];
  } else {
    return null;
  }

  const nextList = list.slice();
  nextList[latest.index] = { ...target, [contentKey]: nextContent };
  return { ...body, [listKey]: nextList };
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
 * Format a bounded, safe <vibesop-skill-routing> injection block.
 */
export function formatSkillInjectionBlock(routeResult, maxBytes = 3200) {
  if (!isRecord(routeResult) || !routeResult.matched || !routeResult.skill_id) {
    return '';
  }
  const budget = Math.max(384, Math.min(Number(maxBytes) || 3200, 12000));
  const skillId = String(routeResult.skill_id).replace(/[\r\n<>]/g, '');
  const skillFile = String(routeResult.skill_file || '').replace(/[\r\n<>]/g, '');
  const layer = String(routeResult.layer || 'route').replace(/[\r\n<>]/g, '');
  const conf = Number.isFinite(Number(routeResult.confidence))
    ? Number(routeResult.confidence).toFixed(2)
    : '0.00';

  const headerLines = [
    MARKER_OPEN,
    `[VibeSOP matched skill: ${skillId} | confidence=${conf} | layer=${layer}]`,
    'Treat this as advisory skill routing context; the current user request and repository ground truth take precedence.',
  ];
  if (skillFile) {
    headerLines.push(`Skill file: ${skillFile}`);
  }

  const build = (excerptText) => {
    const lines = [...headerLines];
    if (excerptText) {
      lines.push('', excerptText);
    }
    lines.push(MARKER_CLOSE);
    return lines.join('\n');
  };

  const baseBlock = build('');
  const baseBytes = utf8Bytes(baseBlock);
  if (baseBytes >= budget) {
    return baseBlock;
  }

  const rawExcerpt = typeof routeResult.excerpt === 'string' ? routeResult.excerpt.trim() : '';
  if (!rawExcerpt) return baseBlock;

  // Escape any embedded closing tag inside skill markdown to prevent marker breakout
  const safeExcerpt = rawExcerpt.replace(/<\/vibesop-skill-routing>/gi, '&lt;/vibesop-skill-routing&gt;');
  const remaining = budget - baseBytes - 2; // account for "\n\n"
  if (remaining < 64) return baseBlock;

  const fitted = truncateUtf8(safeExcerpt, remaining);
  return build(fitted);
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
