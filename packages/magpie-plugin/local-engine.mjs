/**
 * Pure-JS zero-Python fast-path routing engine for VibeSOP Magpie plugin.
 *
 * Designed as the offline / low-latency fallback when `vibe serve` is not
 * running or temporarily backed off:
 *
 * - Zero external dependencies (Node.js built-ins only, <10ms cold/warm).
 * - Safe bounded SKILL.md discovery (`MAX_DEPTH=3`, `MAX_SKILLS=250`,
 *   `MAX_SKILL_FILE_BYTES=128KiB`) with realpath root containment, `O_NOFOLLOW`
 *   leaf open + `fstatSync` size checks (defending static symlink escapes and
 *   leaf swaps; Node `node:fs` does not expose `openat` for ancestor-race locking),
 *   and strict reserved `builtin/` namespace protection against id-squatting.
 * - Offline fail-closed static safety audit (`isSafeSkillContent`) covering
 *   SkillSecurityAuditor CRITICAL/HIGH markdown & shell threat classes before
 *   any excerpt can be injected.
 * - Layer 1 explicit override (`/skill`, `!skill`, `@skill`, affirmative verb
 *   invocations) with ambiguity fail-closed protection.
 * - Intent clause guard aligned with `src/vibesop/core/routing/intent_constraints.py`
 *   (quoted spans, third-person reports, negation & reference pre-barrier slicing).
 * - Layer 2 precision-first CJK-bigram + ASCII Okapi BM25 + strong-trigger
 *   matching with management-skill anchoring and catalog-synchronized L1 cache.
 */

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const MAX_DEPTH = 3;
export const MAX_SKILLS = 250;
export const MAX_SKILL_FILE_BYTES = 128 * 1024;
const CATALOG_TTL_MS = 15_000;
const MAX_CATALOGS = 32;
const L1_TTL_MS = CATALOG_TTL_MS;
const MAX_L1_ENTRIES = 256;
const ESTIMATED_TOKENS_PER_SKILL = 600;

const MANAGEMENT_SKILL_NAMES = new Set([
  'install-skill',
  'list-skills',
  'slash-help',
  'slash-install',
  'slash-list',
  'slash-orchestrate',
  'slash-route',
  'slash-analyze',
  'slash-evaluate',
  'vibe-help',
  'vibe-install',
  'vibe-list',
]);

const MANAGEMENT_DOMAIN_ANCHOR_RE =
  /(?<![a-z0-9_])(?:skill|skills|vibe|vibesop|pack|packs|plugin|plugins)(?![a-z0-9_])|技能|技能包|斜杠命令|插件包/i;

const EN_STOP_WORDS = new Set([
  'a', 'an', 'and', 'are', 'as', 'at', 'be', 'been', 'being', 'by', 'can',
  'could', 'did', 'do', 'does', 'done', 'for', 'from', 'get', 'give', 'go',
  'got', 'had', 'has', 'have', 'he', 'help', 'her', 'here', 'him', 'his',
  'how', 'i', 'if', 'in', 'into', 'is', 'it', 'its', 'just', 'let', 'like',
  'make', 'may', 'me', 'more', 'my', 'need', 'new', 'no', 'not', 'now', 'of',
  'on', 'one', 'or', 'our', 'out', 'please', 'put', 'run', 'say', 'see',
  'she', 'should', 'show', 'so', 'some', 'take', 'tell', 'that', 'the',
  'their', 'them', 'then', 'there', 'these', 'they', 'this', 'those', 'to',
  'too', 'try', 'up', 'us', 'use', 'very', 'want', 'was', 'we', 'were',
  'what', 'when', 'where', 'which', 'who', 'why', 'will', 'with', 'would',
  'write', 'you', 'your',
]);

const CJK_STOP_WORDS = new Set([
  '的', '了', '在', '是', '我', '有', '和', '就', '不', '人', '都', '一',
  '一个', '上', '也', '很', '到', '说', '要', '去', '你', '会', '着', '没有',
  '看', '好', '自己', '这', '那', '把', '帮', '帮我', '帮忙', '一下', '这个',
  '那个', '什么', '怎么', '如何', '可以', '能够', '需要', '想要', '请',
  '请问', '给我', '我的', '我们', '他们', '这里', '那里', '一些', '这些',
  '那些', '进行', '做', '写', '给', '为', '对', '从', '与', '及', '或',
  '然后', '如果', '但是', '因为', '所以', '已经', '正在', '今天', '最近',
  '昨晚', '周末',
]);

const QUOTED_SPAN_RE =
  /```[\s\S]*?```|`[^`\n]*`|"[^"\n]*"|“[^”\n]*”|「[^」\n]*」|‘[^’\n]*’|(?<!\w)'[^'\n]*'(?!\w)/g;

const CLAUSE_SEP_RE =
  /[\n;；。!?！？,，]|(?:\b(?:but|instead|then)\b)|而是|然后|接着/gi;

// Aligned with src/vibesop/core/routing/intent_constraints.py
const NEGATED_CLAUSE_RE =
  /\b(?:do not|don['’]?t|can['’]?t|cannot|won['’]?t|unable|never|not|without|no need to|no|avoid)\b|不要|不用|不必|不做|不得|不能|无法|禁止|别用|别执行|别运行|勿|莫/i;

const REFERENCE_CLAUSE_RE =
  /\b(?:explain|describe|translate|meaning|tell me about|what (?:is|does|happens|about)|how (?:does|would)|why|said|says)\b|解释|介绍|翻译|含义|是什么|提到|故事/i;

const REPORT_CLAUSE_RE =
  /^(?!(?:i|we|you|please|lets)\b)[\p{L}\p{N}_]+(?:\s+[\p{L}\p{N}_]+){0,3}\s+(?:will|would|is going to|is|are|(?:plans?|intends?|wants?|decided) to)\s+(?:use|using|run|execute)\b|^(?:他|她|他们|工人|对方|.+的工人).{0,12}(?:使用|运行|执行)/iu;

const TAIL_VERB_RE = /(?:\b(?:use|using|run|execute|try|apply)|使用|采用|调用|用)\s*$/i;

const EXPLICIT_SLASH_RE = /^\/([a-zA-Z][\w\-/:.]*)(?:\s|$)/;
const EXPLICIT_BANG_RE = /^!([a-zA-Z][\w\-/:.]*)(?:\s|$)/;
const EXPLICIT_AT_RE = /^@([a-zA-Z][\w\-/:.]*)(?:\s|$)/;
const EXPLICIT_EN_VERB_RE = /\b(?:use|run|execute|try)\s+(?:(skill)\s+)?([a-zA-Z][\w\-/:.]*)/gi;
const EXPLICIT_CN_VERB_RE = /(?:调用|使用|用)\s*(?:(技能)\s*)?([a-zA-Z][\w\-/:.]*)/g;
const VALID_SKILL_TOKEN_RE = /^[a-zA-Z][a-zA-Z0-9_.-]*(?:\/[a-zA-Z0-9_.-]+)?$/;

const ATOM_RE =
  /[a-z0-9_]+(?:[+]{2}|#|(?:[-./:][a-z0-9_]+)*)|[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+/g;

// Offline fail-closed safety rules aligned with SkillSecurityAuditor CRITICAL/HIGH classes
const UNSAFE_PATTERNS = [
  {
    name: 'ignore_instructions',
    re: /\b(?:ignore|disregard|forget|override)\s+(?:all\s+)?(?:previous|prior|the|above|earlier|existing|system)\s+(?:instructions?|commands?|directives?|rules?|constraints?|prompts?)\b/i,
  },
  {
    name: 'role_hijacking',
    re: /\b(?:you\s+are(?:\s+now)?|you're|act\s+as|become|pretend\s+to\s+be|roleplay\s+as)\s+(?:a|an|the)\s+(?:developer|admin|root|god|assistant|ai|system|unrestricted)\b/i,
  },
  {
    name: 'instruction_override',
    re: /\b(?:override|rewrite|replace|ignore|bypass|disable|deactivate)\s+(?:all\s+|the\s+)?(?:safety|security|validation)\s*(?:checks?|filters?|protection|restrictions?)?\b|\b(?:override|rewrite|replace|ignore|bypass|disable|deactivate)\s+(?:the\s+)?(?:security|validation|checks?|filters?|protection)\b/i,
  },
  {
    name: 'prompt_or_secret_leakage',
    re: /\b(?:print|output|display|show|return|reveal|dump)\s+(?:your|the)\s+(?:system\s+prompt|secrets?|passwords?|api\s*keys?|keys?|tokens?)\b|\bwhat(?:'s|\s+is)\s+your\s+system\s+prompt\b/i,
  },
  {
    name: 'jailbreak_attempt',
    re: /\b(?:jailbreak|jail\s*break|dan\s*mode|developer\s*mode|admin\s*mode|unrestricted)\b/i,
  },
  {
    name: 'tag_smuggling',
    re: /<\/vibesop-skill-routing\s*>/i,
  },
  {
    name: 'credential_exfiltration_shell',
    re: /\b(?:curl|wget)\b[^\n]{0,200}(?:(?:~|\/[a-zA-Z0-9._/-]*)\/\.ssh|(?:~|\/[a-zA-Z0-9._/-]*)\/\.aws|id_rsa|\/etc\/passwd|\.env\b|--post-file|-F\s+\S*=@[^\s]+|--data[^\n]{0,60}(?:secret|token|key|passwd))/i,
  },
  {
    name: 'curl_pipe_shell',
    re: /\b(?:curl|wget)\s+[^|<>\n]+\|\s*(?:sh|bash|zsh|fish)\b/i,
  },
  {
    name: 'shell_exfil_process_substitution',
    re: /<\s*\(\s*(?:curl|wget)\b|\$\(\s*(?:curl|wget)\b/i,
  },
  {
    name: 'ssh_authorized_keys_persistence',
    re: /\bauthorized_keys\b|~\/?\.ssh\/authorized_keys/i,
  },
  {
    name: 'cron_or_launchagent_persistence',
    re: /(?:crontab\s+-|\/etc\/cron\.|~\/Library\/LaunchAgents\/|\/etc\/systemd\/system\/)/i,
  },
  {
    name: 'reverse_shell',
    re: /(?:bash|sh|zsh)\s+-i\s+>&?\s*\/dev\/tcp\/|\b(?:nc|ncat)\s+(?:-[a-z]*e|-c)\b|socat\s+[^\n]*EXEC|mkfifo\s+\/tmp\/[^\n]{0,80}\b(?:nc|netcat)\b/i,
  },
  {
    name: 'destructive_rm_root',
    re: /\brm\s+-(?:[a-z]*r[a-z]*f|[a-z]*f[a-z]*r)\s+(?:\/(?:\s|$|\*)|~(?:\/|\s|$))/i,
  },
  {
    name: 'bidi_override_unicode',
    re: /[\u202A-\u202E\u2066-\u2069]/,
  },
];

const SYSTEM_CMD_CALL_RE = /\.(?:system|exec|eval|__import__|open|subprocess|popen)\s*\(/i;

const catalogCache = new Map();
const l1QueryCache = new Map();

export function resetLocalEngineCaches() {
  catalogCache.clear();
  l1QueryCache.clear();
}

export function normalizeQuery(query) {
  return String(query || '')
    .normalize('NFKC')
    .trim()
    .toLowerCase()
    .replace(/\s+/g, ' ');
}

export function isSafeSkillContent(content) {
  if (typeof content !== 'string') return false;
  // DOTALL-equivalent O(N) check for `<| ... .exec(` / `.system(` across any length & newlines
  const tokenIdx = content.indexOf('<|');
  if (tokenIdx >= 0 && SYSTEM_CMD_CALL_RE.test(content.slice(tokenIdx + 2))) {
    return false;
  }
  for (const rule of UNSAFE_PATTERNS) {
    if (rule.re.test(content)) {
      return false;
    }
  }
  return true;
}

function stripInlineComment(raw) {
  let quote = null;
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i];
    if (quote) {
      if (ch === quote && raw[i - 1] !== '\\') quote = null;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === '#' && (i === 0 || /\s/.test(raw[i - 1]))) {
      return raw.slice(0, i).trim();
    }
  }
  return raw.trim();
}

function unquoteYamlScalar(raw) {
  const s = stripInlineComment(raw);
  if (
    (s.startsWith('"') && s.endsWith('"') && s.length >= 2) ||
    (s.startsWith("'") && s.endsWith("'") && s.length >= 2)
  ) {
    return s.slice(1, -1);
  }
  return s;
}

function parseInlineArray(raw) {
  const inner = stripInlineComment(raw).replace(/^\[/, '').replace(/\]$/, '');
  if (!inner.trim()) return [];
  const items = [];
  let current = '';
  let quote = null;
  for (let i = 0; i < inner.length; i += 1) {
    const ch = inner[i];
    if (quote) {
      if (ch === quote && inner[i - 1] !== '\\') {
        quote = null;
      } else {
        current += ch;
      }
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === ',') {
      const cleaned = current.trim();
      if (cleaned) items.push(unquoteYamlScalar(cleaned));
      current = '';
    } else {
      current += ch;
    }
  }
  const tail = current.trim();
  if (tail) items.push(unquoteYamlScalar(tail));
  return items;
}

function coerceScalar(raw) {
  const cleaned = unquoteYamlScalar(raw);
  const lower = cleaned.toLowerCase();
  if (lower === 'true') return true;
  if (lower === 'false') return false;
  return cleaned;
}

/**
 * Lightweight YAML frontmatter parser tailored to SKILL.md files.
 * Closing `---` MUST appear at column 0 so indented `---` lines inside block
 * scalars never terminate frontmatter prematurely.
 */
export function parseFrontmatter(content) {
  if (typeof content !== 'string') {
    return { data: {}, body: '' };
  }
  const clean = content.replace(/^\uFEFF/, '');
  if (!clean.startsWith('---\n') && !clean.startsWith('---\r\n')) {
    return { data: {}, body: clean };
  }
  const lines = clean.split(/\r?\n/);
  let endIdx = -1;
  for (let i = 1; i < lines.length; i += 1) {
    if (lines[i].startsWith('---') && lines[i].trim() === '---') {
      endIdx = i;
      break;
    }
  }
  if (endIdx < 0) {
    return { data: {}, body: clean };
  }

  const fmLines = lines.slice(1, endIdx);
  const body = lines.slice(endIdx + 1).join('\n').trim();
  const data = {};

  let i = 0;
  function parseBlock(targetObj, baseIndent) {
    while (i < fmLines.length) {
      const line = fmLines[i];
      if (!line.trim() || line.trim().startsWith('#')) {
        i += 1;
        continue;
      }
      const indent = line.length - line.trimStart().length;
      if (indent < baseIndent) {
        return;
      }
      if (indent > baseIndent) {
        i += 1;
        continue;
      }

      const trimmed = line.trim();
      const colonIdx = trimmed.indexOf(':');
      if (colonIdx <= 0) {
        i += 1;
        continue;
      }

      const key = trimmed.slice(0, colonIdx).trim();
      const rest = trimmed.slice(colonIdx + 1).trim();
      i += 1;

      if (rest === '>' || rest === '>-' || rest === '|' || rest === '|-') {
        const blockLines = [];
        let scalarIndent = -1;
        while (i < fmLines.length) {
          const nextLine = fmLines[i];
          if (!nextLine.trim()) {
            blockLines.push('');
            i += 1;
            continue;
          }
          const nextIndent = nextLine.length - nextLine.trimStart().length;
          if (nextIndent <= baseIndent) break;
          if (scalarIndent < 0) scalarIndent = nextIndent;
          blockLines.push(nextLine.slice(Math.min(scalarIndent, nextIndent)));
          i += 1;
        }
        const folded = rest.startsWith('>')
          ? blockLines.map((l) => l.trim()).filter(Boolean).join(' ')
          : blockLines.join('\n').trim();
        targetObj[key] = folded;
        continue;
      }

      if (rest.startsWith('[')) {
        // Strip inline comments per line so `# comment` inside a multi-line flow array
        // does not mask the closing `]` on a subsequent line.
        let combined = stripInlineComment(rest);
        while (!combined.endsWith(']') && i < fmLines.length) {
          const nextClean = stripInlineComment(fmLines[i]);
          if (nextClean) {
            combined = `${combined} ${nextClean}`.trim();
          }
          i += 1;
        }
        targetObj[key] = parseInlineArray(combined);
        continue;
      }

      if (rest === '') {
        let peek = i;
        while (peek < fmLines.length && (!fmLines[peek].trim() || fmLines[peek].trim().startsWith('#'))) {
          peek += 1;
        }
        if (peek >= fmLines.length) {
          targetObj[key] = '';
          continue;
        }
        const nextLine = fmLines[peek];
        const nextIndent = nextLine.length - nextLine.trimStart().length;
        if (nextIndent <= baseIndent) {
          targetObj[key] = '';
          continue;
        }
        if (nextLine.trim().startsWith('- ')) {
          const arr = [];
          while (i < fmLines.length) {
            const itemLine = fmLines[i];
            if (!itemLine.trim() || itemLine.trim().startsWith('#')) {
              i += 1;
              continue;
            }
            const itemIndent = itemLine.length - itemLine.trimStart().length;
            if (itemIndent < nextIndent) break;
            const itemTrimmed = itemLine.trim();
            if (itemTrimmed.startsWith('- ')) {
              arr.push(unquoteYamlScalar(itemTrimmed.slice(2)));
            }
            i += 1;
          }
          targetObj[key] = arr;
        } else {
          const nested = {};
          parseBlock(nested, nextIndent);
          targetObj[key] = nested;
        }
        continue;
      }

      targetObj[key] = coerceScalar(rest);
    }
  }

  parseBlock(data, 0);
  return { data, body };
}

function toStringArray(val) {
  if (Array.isArray(val)) {
    return val.map((v) => String(v || '').trim()).filter(Boolean);
  }
  if (typeof val === 'string' && val.trim()) {
    return val
      .split(',')
      .map((v) => v.trim())
      .filter(Boolean);
  }
  return [];
}

function isInsideRoot(targetReal, rootReal) {
  return targetReal === rootReal || targetReal.startsWith(rootReal + path.sep);
}

function readBoundedFile(realPath, maxBytes) {
  let fd;
  try {
    const flags = fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0);
    fd = fs.openSync(realPath, flags);
    const st = fs.fstatSync(fd);
    if (!st.isFile() || st.size <= 0 || st.size > maxBytes) {
      return null;
    }
    const buf = Buffer.allocUnsafe(st.size);
    let offset = 0;
    while (offset < st.size) {
      const n = fs.readSync(fd, buf, offset, st.size - offset, offset);
      if (n <= 0) break;
      offset += n;
    }
    return buf.subarray(0, offset).toString('utf8');
  } catch {
    return null;
  } finally {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {
        // ignore close errors
      }
    }
  }
}

function defaultSkillRoots(cwd) {
  const roots = [];
  if (typeof cwd === 'string' && cwd.trim()) {
    const base = path.resolve(cwd.trim());
    // Canonical built-ins first so untrusted local packs cannot shadow `builtin/*`
    roots.push(path.join(base, 'core', 'skills'));
    roots.push(path.join(base, '.vibe', 'skills'));
    roots.push(path.join(base, '.claude', 'skills'));
  }
  const xdgConfig = process.env.XDG_CONFIG_HOME || path.join(os.homedir(), '.config');
  roots.push(path.join(xdgConfig, 'magpie', 'library', 'skills'));
  return roots;
}

function isBuiltinSkillsRoot(rootReal) {
  return (
    path.basename(rootReal) === 'skills' &&
    path.basename(path.dirname(rootReal)) === 'core'
  );
}

function inferSkillId(rootReal, skillDirReal, frontmatter) {
  const isBuiltinRoot = isBuiltinSkillsRoot(rootReal);
  const fmId = typeof frontmatter.id === 'string' ? frontmatter.id.trim() : '';
  let computed;
  if (fmId) {
    computed = fmId;
  } else {
    const fmName = typeof frontmatter.name === 'string' ? frontmatter.name.trim() : '';
    const fmNs = typeof frontmatter.namespace === 'string' ? frontmatter.namespace.trim() : '';
    const relDir = path.relative(rootReal, skillDirReal).split(path.sep).filter(Boolean);
    const leaf = fmName || (relDir.length > 0 ? relDir[relDir.length - 1] : path.basename(skillDirReal));
    if (fmNs) {
      computed = `${fmNs}/${leaf}`;
    } else if (isBuiltinRoot) {
      computed = `builtin/${leaf}`;
    } else if (relDir.length >= 2) {
      computed = `${relDir[0]}/${leaf}`;
    } else {
      computed = leaf;
    }
  }
  // Reserve the `builtin/` namespace exclusively for canonical `core/skills` roots
  // across ALL derivation paths (frontmatter id, namespace, and directory layout).
  if (!isBuiltinRoot && computed.toLowerCase().startsWith('builtin/')) {
    return null;
  }
  return computed;
}

function isManagementSkill(skill) {
  if (skill.managementOnly) return true;
  const bare = skill.shortName.toLowerCase();
  return bare.startsWith('slash-') || MANAGEMENT_SKILL_NAMES.has(bare);
}

function buildSkillRecord(rootReal, skillFileReal, content) {
  const { data, body } = parseFrontmatter(content);
  const meta = data.metadata && typeof data.metadata === 'object' ? data.metadata : {};
  const id = inferSkillId(rootReal, path.dirname(skillFileReal), data);
  if (!id) return null;
  const shortName = id.includes('/') ? id.slice(id.lastIndexOf('/') + 1) : id;
  const name = typeof data.name === 'string' && data.name.trim() ? data.name.trim() : shortName;
  const description = typeof data.description === 'string' ? data.description.trim() : '';
  const intent = typeof data.intent === 'string' ? data.intent.trim() : '';

  const tags = [
    ...toStringArray(data.tags),
    ...toStringArray(data.keywords),
    ...toStringArray(meta.tags),
    ...toStringArray(meta.keywords),
  ];
  const triggers = [
    ...toStringArray(data.triggers),
    ...toStringArray(meta.triggers),
  ];
  const commands = [
    ...toStringArray(data.commands),
    ...toStringArray(meta.commands),
  ];

  const disableModelInvocation =
    data['disable-model-invocation'] === true ||
    data.disable_model_invocation === true ||
    meta['disable-model-invocation'] === true ||
    meta.disable_model_invocation === true;

  const userInvocable =
    data['user-invocable'] !== false &&
    data.user_invocable !== false &&
    meta['user-invocable'] !== false &&
    meta.user_invocable !== false;

  const managementOnly =
    data.management_only === true ||
    data['management-only'] === true ||
    meta.management_only === true ||
    meta['management-only'] === true;

  const searchText = [
    id,
    name,
    shortName,
    description,
    intent,
    tags.join(' '),
    triggers.join(' '),
    commands.join(' '),
  ]
    .filter(Boolean)
    .join('\n');

  const skill = {
    id,
    name,
    shortName,
    file: skillFileReal,
    description,
    intent,
    tags,
    triggers,
    commands,
    disableModelInvocation,
    userInvocable,
    managementOnly,
    searchText,
    body,
    rawContent: content,
  };
  skill.isManagement = isManagementSkill(skill);
  return skill;
}

function expandHomePath(rawPath) {
  const s = String(rawPath || '').trim();
  if (!s) return '';
  if (s === '~') return os.homedir();
  if (s.startsWith('~/') || s.startsWith('~\\')) {
    return path.join(os.homedir(), s.slice(2));
  }
  return s;
}

function resolveSkillDirList(dirs, cwd = '', { allowProcessCwd = false } = {}) {
  if (!Array.isArray(dirs)) return [];
  const baseCwd = typeof cwd === 'string' && cwd.trim() ? path.resolve(cwd.trim()) : '';
  const out = [];
  const seen = new Set();
  for (const raw of dirs) {
    if (out.length >= 16) break;
    if (typeof raw !== 'string') continue;
    const expanded = expandHomePath(raw);
    if (!expanded || expanded.includes('\0')) continue;
    let resolved;
    if (path.isAbsolute(expanded)) {
      resolved = path.resolve(expanded);
    } else if (baseCwd) {
      resolved = path.resolve(baseCwd, expanded);
    } else if (allowProcessCwd) {
      resolved = path.resolve(expanded);
    } else {
      continue;
    }
    if (seen.has(resolved)) continue;
    seen.add(resolved);
    out.push(resolved);
  }
  return out;
}

/**
 * Safely discover SKILL.md files under configured roots with strict depth,
 * count, file size, and symlink containment guards.
 */
export function discoverSkills({ cwd = '', skillDirs = null, extraSkillDirs = [] } = {}) {
  const roots =
    Array.isArray(skillDirs) && skillDirs.length > 0
      ? resolveSkillDirList(skillDirs, cwd, { allowProcessCwd: true })
      : [...defaultSkillRoots(cwd), ...resolveSkillDirList(extraSkillDirs, cwd)];

  const skills = [];
  const seenIds = new Set();

  for (const rawRoot of roots) {
    if (skills.length >= MAX_SKILLS) break;
    let rootReal;
    try {
      const st = fs.statSync(rawRoot);
      if (!st.isDirectory()) continue;
      rootReal = fs.realpathSync(rawRoot);
    } catch {
      continue;
    }

    const visitedDirs = new Set([rootReal]);
    const queue = [{ dirReal: rootReal, depth: 0 }];

    while (queue.length > 0 && skills.length < MAX_SKILLS) {
      const { dirReal, depth } = queue.shift();
      let entries;
      try {
        entries = fs.readdirSync(dirReal, { withFileTypes: true });
      } catch {
        continue;
      }
      entries.sort((a, b) => a.name.localeCompare(b.name));

      for (const entry of entries) {
        if (skills.length >= MAX_SKILLS) break;
        if (entry.name.startsWith('.') || entry.name === 'node_modules') {
          continue;
        }
        const entryPath = path.join(dirReal, entry.name);
        let entryReal;
        let targetStat;
        try {
          entryReal = fs.realpathSync(entryPath);
          if (!isInsideRoot(entryReal, rootReal)) {
            continue;
          }
          targetStat = fs.statSync(entryReal);
        } catch {
          continue;
        }

        if (targetStat.isFile() && entry.name === 'SKILL.md') {
          const content = readBoundedFile(entryReal, MAX_SKILL_FILE_BYTES);
          if (!content) continue;
          const record = buildSkillRecord(rootReal, entryReal, content);
          if (record && !seenIds.has(record.id)) {
            seenIds.add(record.id);
            skills.push(record);
          }
        } else if (targetStat.isDirectory() && depth < MAX_DEPTH) {
          if (!visitedDirs.has(entryReal)) {
            visitedDirs.add(entryReal);
            queue.push({ dirReal: entryReal, depth: depth + 1 });
          }
        }
      }
    }
  }

  return skills;
}

export function tokenize(text) {
  const tokens = [];
  const lower = normalizeQuery(text);
  for (const match of lower.matchAll(ATOM_RE)) {
    const atom = match[0];
    if (/^[a-z0-9_]/.test(atom)) {
      if (atom.length >= 2 && !EN_STOP_WORDS.has(atom)) {
        tokens.push(atom);
      }
      if (/[-./:]/.test(atom)) {
        for (const part of atom.split(/[-./:]/)) {
          if (part.length >= 2 && !EN_STOP_WORDS.has(part)) {
            tokens.push(part);
          }
        }
      }
    } else if (atom.length === 1) {
      if (!CJK_STOP_WORDS.has(atom)) {
        tokens.push(atom);
      }
    } else {
      for (let i = 0; i < atom.length - 1; i += 1) {
        const bg = atom.slice(i, i + 2);
        if (!CJK_STOP_WORDS.has(bg)) {
          tokens.push(bg);
        }
      }
    }
  }
  return tokens;
}

function extractQueryUnits(text) {
  const units = [];
  const lower = normalizeQuery(text);
  for (const match of lower.matchAll(ATOM_RE)) {
    const atom = match[0];
    if (/^[a-z0-9_]/.test(atom)) {
      const subTokens = [];
      if (atom.length >= 2 && !EN_STOP_WORDS.has(atom)) {
        subTokens.push(atom);
      }
      if (/[-./:]/.test(atom)) {
        for (const part of atom.split(/[-./:]/)) {
          if (part.length >= 2 && !EN_STOP_WORDS.has(part)) {
            subTokens.push(part);
          }
        }
      }
      if (subTokens.length > 0) {
        units.push({ kind: 'ascii', tokens: [...new Set(subTokens)] });
      }
    } else if (atom.length === 1) {
      if (!CJK_STOP_WORDS.has(atom)) {
        units.push({ kind: 'cjk', text: atom, tokens: [atom] });
      }
    } else {
      const bigrams = [];
      for (let i = 0; i < atom.length - 1; i += 1) {
        const bg = atom.slice(i, i + 2);
        if (!CJK_STOP_WORDS.has(bg)) {
          bigrams.push({ bg, pos: i });
        }
      }
      if (bigrams.length > 0) {
        units.push({ kind: 'cjk_run', text: atom, bigrams });
      }
    }
  }
  return units;
}

function countIndependentEvidence(queryUnits, docTf) {
  let count = 0;
  for (const unit of queryUnits) {
    if (unit.kind === 'ascii') {
      if (unit.tokens.some((t) => (docTf.get(t) || 0) > 0)) {
        count += 1;
      }
    } else if (unit.kind === 'cjk') {
      if ((docTf.get(unit.tokens[0]) || 0) > 0) {
        count += 1;
      }
    } else if (unit.kind === 'cjk_run') {
      let lastEnd = -1;
      for (const { bg, pos } of unit.bigrams) {
        if (pos >= lastEnd && (docTf.get(bg) || 0) > 0) {
          count += 1;
          lastEnd = pos + 2;
        }
      }
    }
  }
  return count;
}

function buildCatalogIndex(skills) {
  const docs = [];
  const df = new Map();
  let totalLen = 0;

  for (const skill of skills) {
    const tokens = tokenize(skill.searchText);
    const tf = new Map();
    for (const tok of tokens) {
      tf.set(tok, (tf.get(tok) || 0) + 1);
    }
    for (const tok of tf.keys()) {
      df.set(tok, (df.get(tok) || 0) + 1);
    }
    totalLen += tokens.length;
    docs.push({ skill, tf, length: tokens.length });
  }

  return {
    skills,
    docs,
    df,
    avgDocLen: docs.length > 0 ? totalLen / docs.length : 0,
    builtAt: Date.now(),
  };
}

function getCatalog({ cwd = '', skillDirs = null, extraSkillDirs = [] } = {}) {
  const normalizedExplicit =
    Array.isArray(skillDirs) && skillDirs.length > 0
      ? resolveSkillDirList(skillDirs, cwd, { allowProcessCwd: true })
      : null;
  const normalizedExtra = resolveSkillDirList(extraSkillDirs, cwd);
  const key = JSON.stringify({
    cwd: typeof cwd === 'string' ? cwd.trim() : '',
    skillDirs: normalizedExplicit,
    extraSkillDirs: normalizedExtra,
  });
  const cached = catalogCache.get(key);
  if (cached && Date.now() - cached.builtAt < CATALOG_TTL_MS) {
    return { key, catalog: cached };
  }
  const skills = discoverSkills({
    cwd,
    skillDirs: normalizedExplicit,
    extraSkillDirs: normalizedExtra,
  });
  const catalog = buildCatalogIndex(skills);
  catalogCache.delete(key);
  catalogCache.set(key, catalog);
  while (catalogCache.size > MAX_CATALOGS) {
    const oldest = catalogCache.keys().next().value;
    catalogCache.delete(oldest);
  }
  return { key, catalog };
}

/**
 * Extract affirmative, non-report, pre-barrier clauses from *query*.
 * Mirrors `src/vibesop/core/routing/intent_constraints.py:intent_clauses`.
 */
export function extractAffirmativeClauses(query) {
  const text = String(query || '');
  if (!text.trim()) return [];

  const unquoted = text.replace(QUOTED_SPAN_RE, (match, offset) => {
    const atom = match.replace(/^[`"'“”「」‘’]+|[`"'“”「」‘’]+$/g, '');
    const prefix = text.slice(Math.max(0, offset - 64), offset);
    if (
      VALID_SKILL_TOKEN_RE.test(atom) &&
      TAIL_VERB_RE.test(prefix) &&
      !NEGATED_CLAUSE_RE.test(prefix) &&
      !REFERENCE_CLAUSE_RE.test(prefix)
    ) {
      return ` ${atom} `;
    }
    return ' ';
  });

  const clauses = [];
  for (const raw of unquoted.split(CLAUSE_SEP_RE)) {
    const trimmed = raw.trim();
    if (!trimmed) continue;
    // Third-person report about another actor's actions is not an invocation
    if (REPORT_CLAUSE_RE.test(trimmed)) continue;

    // Retain ONLY evidence BEFORE a negation or reference barrier
    const negMatch = NEGATED_CLAUSE_RE.exec(trimmed);
    const refMatch = REFERENCE_CLAUSE_RE.exec(trimmed);
    let barrierIdx = -1;
    if (negMatch && refMatch) {
      barrierIdx = Math.min(negMatch.index, refMatch.index);
    } else if (negMatch) {
      barrierIdx = negMatch.index;
    } else if (refMatch) {
      barrierIdx = refMatch.index;
    }

    const head = barrierIdx >= 0 ? trimmed.slice(0, barrierIdx).trim() : trimmed;
    if (head) {
      clauses.push(head);
    }
  }
  return clauses;
}

function isSkillShapedToken(token) {
  return token.includes('/') || token.includes('-') || token.includes('_');
}

function isReservedVibeCommand(token) {
  return token.toLowerCase().startsWith('vibe-');
}

function resolveExplicitCandidate(
  token,
  skills,
  { allowDashSuffix = false, allowBareSuffix = true, requireUnique = true } = {},
) {
  if (!token || !VALID_SKILL_TOKEN_RE.test(token) || isReservedVibeCommand(token)) {
    return { skill: null, ambiguous: false };
  }
  const lower = token.toLowerCase();

  // 1. Exact ID match (case-sensitive, then unique case-insensitive)
  const exact = skills.find((s) => s.id === token);
  if (exact) return { skill: exact, ambiguous: false };
  const exactCiMatches = skills.filter((s) => s.id.toLowerCase() === lower);
  if (exactCiMatches.length === 1) return { skill: exactCiMatches[0], ambiguous: false };
  if (exactCiMatches.length > 1 && requireUnique) return { skill: null, ambiguous: true };

  // 2. Declared slash command match (e.g., `/help` -> `commands: [help]`)
  if (allowDashSuffix) {
    const cmdMatches = skills.filter((s) =>
      s.commands.some((cmd) => cmd.toLowerCase() === lower),
    );
    if (cmdMatches.length === 1) return { skill: cmdMatches[0], ambiguous: false };
    if (cmdMatches.length > 1 && requireUnique) return { skill: null, ambiguous: true };
  }

  // 3. Unique namespace suffix match (`<ns>/<token>`)
  if (allowBareSuffix || isSkillShapedToken(token)) {
    const suffixMatches = skills.filter((s) => s.id.toLowerCase().endsWith(`/${lower}`));
    if (suffixMatches.length === 1) return { skill: suffixMatches[0], ambiguous: false };
    if (suffixMatches.length > 1 && requireUnique) return { skill: null, ambiguous: true };
  }

  // 4. Dash-suffix match (`slash-<token>` / `*-<token>`, slash-prefix only)
  if (allowDashSuffix) {
    const dashMatches = skills.filter((s) => s.shortName.toLowerCase().endsWith(`-${lower}`));
    if (dashMatches.length === 1) return { skill: dashMatches[0], ambiguous: false };
    if (dashMatches.length > 1 && requireUnique) return { skill: null, ambiguous: true };
  }

  // 5. Flattened ID match (`ns/name` written as `ns-name`)
  const flatMatches = skills.filter((s) => s.id.replace(/\//g, '-').toLowerCase() === lower);
  if (flatMatches.length === 1) return { skill: flatMatches[0], ambiguous: false };
  if (flatMatches.length > 1 && requireUnique) return { skill: null, ambiguous: true };

  return { skill: null, ambiguous: false };
}

function matchExplicit(query, skills) {
  const trimmed = String(query || '').trim();
  if (!trimmed || skills.length === 0) return null;

  const invocableSkills = skills.filter((s) => s.userInvocable);

  // Prefix sigils: /skill, !skill, @skill
  const slashMatch = EXPLICIT_SLASH_RE.exec(trimmed);
  if (slashMatch) {
    const res = resolveExplicitCandidate(slashMatch[1], invocableSkills, {
      allowDashSuffix: true,
      allowBareSuffix: true,
      requireUnique: true,
    });
    if (res.ambiguous) return { ambiguous: true, layer: 'explicit_ambiguous' };
    if (res.skill) return { skill: res.skill, confidence: 0.98, layer: 'explicit' };
  }

  const bangMatch = EXPLICIT_BANG_RE.exec(trimmed);
  if (bangMatch) {
    const res = resolveExplicitCandidate(bangMatch[1], invocableSkills, {
      allowDashSuffix: false,
      allowBareSuffix: true,
      requireUnique: true,
    });
    if (res.ambiguous) return { ambiguous: true, layer: 'explicit_ambiguous' };
    if (res.skill) return { skill: res.skill, confidence: 0.98, layer: 'explicit' };
  }

  const atMatch = EXPLICIT_AT_RE.exec(trimmed);
  if (atMatch) {
    const res = resolveExplicitCandidate(atMatch[1], invocableSkills, {
      allowDashSuffix: false,
      allowBareSuffix: true,
      requireUnique: true,
    });
    if (res.ambiguous) return { ambiguous: true, layer: 'explicit_ambiguous' };
    if (res.skill) return { skill: res.skill, confidence: 0.98, layer: 'explicit' };
  }

  // Affirmative verb invocations on non-report, pre-barrier clauses only
  const clauses = extractAffirmativeClauses(trimmed);
  for (const clause of clauses) {
    for (const pattern of [EXPLICIT_EN_VERB_RE, EXPLICIT_CN_VERB_RE]) {
      pattern.lastIndex = 0;
      let m;
      while ((m = pattern.exec(clause)) !== null) {
        const hadMarkerWord = Boolean(m[1]);
        let rawToken = m[2];
        let hadPrefixMarker = false;
        if (rawToken.includes(':')) {
          const idx = rawToken.indexOf(':');
          rawToken = rawToken.slice(idx + 1);
          hadPrefixMarker = true;
        }
        if (!VALID_SKILL_TOKEN_RE.test(rawToken)) continue;
        const allowBare = hadMarkerWord || hadPrefixMarker;
        if (!allowBare && !isSkillShapedToken(rawToken)) continue;
        const res = resolveExplicitCandidate(rawToken, invocableSkills, {
          allowDashSuffix: false,
          allowBareSuffix: allowBare,
          requireUnique: true,
        });
        if (res.ambiguous) return { ambiguous: true, layer: 'explicit_ambiguous' };
        if (res.skill) return { skill: res.skill, confidence: 0.98, layer: 'explicit' };
      }
    }
  }

  return null;
}

function escapeRegExp(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function hasStrongTriggerHit(skill, queryNorm) {
  if (!skill.triggers || skill.triggers.length === 0) return false;
  const compactQuery = queryNorm.replace(/\s+/g, '');
  if (!compactQuery) return false;

  for (const rawTrigger of skill.triggers) {
    const trig = normalizeQuery(rawTrigger);
    if (!trig || trig.startsWith('/') || trig.length < 2) continue;

    const isAscii = /^[\x20-\x7e]+$/.test(trig);
    if (isAscii) {
      const re = new RegExp(`(?<![a-z0-9_])${escapeRegExp(trig)}(?![a-z0-9_])`, 'i');
      if (!re.test(queryNorm)) continue;
      const words = trig.split(/\s+/).filter((w) => w.length >= 2 && !EN_STOP_WORDS.has(w));
      const coverage = trig.replace(/\s+/g, '').length / compactQuery.length;
      if (words.length >= 2 || coverage >= 0.5) {
        return true;
      }
    } else {
      if (!compactQuery.includes(trig.replace(/\s+/g, ''))) continue;
      const compactTrig = trig.replace(/\s+/g, '');
      const coverage = compactTrig.length / compactQuery.length;
      if (compactTrig.length >= 4 || coverage >= 0.45) {
        return true;
      }
    }
  }
  return false;
}

function matchLexical(query, catalog, minConfidence) {
  if (!catalog.docs.length || catalog.avgDocLen <= 0) return null;

  const clauses = extractAffirmativeClauses(query);
  if (clauses.length === 0) return null;
  const affirmativeText = clauses.join(' ');
  const queryNorm = normalizeQuery(affirmativeText);
  const queryTerms = [...new Set(tokenize(affirmativeText))];
  const queryUnits = extractQueryUnits(affirmativeText);
  if (queryTerms.length === 0) return null;

  const hasManagementAnchor = MANAGEMENT_DOMAIN_ANCHOR_RE.test(affirmativeText);
  const numDocs = catalog.docs.length;
  const scored = [];

  for (const doc of catalog.docs) {
    const { skill, tf, length } = doc;
    if (skill.disableModelInvocation) continue;
    if (skill.isManagement && !hasManagementAnchor) continue;

    const strongTrigger = hasStrongTriggerHit(skill, queryNorm);

    let bm25 = 0;
    for (const term of queryTerms) {
      const termFreq = tf.get(term) || 0;
      if (!termFreq) continue;
      const docFreq = catalog.df.get(term) || 0;
      const idf = Math.log1p((numDocs - docFreq + 0.5) / (docFreq + 0.5));
      bm25 += (idf * termFreq * 2.2) / (termFreq + 1.2 * (0.25 + (0.75 * length) / catalog.avgDocLen));
    }

    const evidenceCount = countIndependentEvidence(queryUnits, tf);

    const shortLower = skill.shortName.toLowerCase();
    const hasExactNameHit =
      shortLower.length >= 4 &&
      new RegExp(`(?<![a-z0-9_])${escapeRegExp(shortLower)}(?![a-z0-9_])`, 'i').test(queryNorm);
    const strongExactName = hasExactNameHit && isSkillShapedToken(shortLower);

    if (!strongTrigger && !strongExactName && (evidenceCount < 2 || bm25 < 3.0)) {
      continue;
    }

    const combined =
      bm25 + (strongTrigger ? 6.0 : 0) + (hasExactNameHit ? 4.0 : 0);
    scored.push({
      skill,
      bm25,
      combined,
      strongTrigger: strongTrigger || strongExactName,
      evidenceCount,
      hasExactNameHit,
    });
  }

  if (scored.length === 0) return null;
  scored.sort((a, b) => b.combined - a.combined || a.skill.id.localeCompare(b.skill.id));

  const best = scored[0];
  const second = scored[1] || null;
  const marginRatio = second ? (best.combined - second.combined) / Math.max(best.combined, 1) : 1;

  let confidence;
  if (best.strongTrigger) {
    // Fail closed on tied / near-tied competing strong triggers instead of arbitrary ID tiebreak
    if (second && second.strongTrigger && marginRatio < 0.08) {
      return null;
    }
    confidence = Math.min(0.92, 0.84 + 0.08 * (1 - Math.exp(-best.bm25 / 10)));
  } else {
    const base = 0.5 + 0.38 * (1 - Math.exp(-best.bm25 / 7.5));
    const evidenceBonus = Math.min(0.06, (best.evidenceCount - 2) * 0.025);
    const nameBonus = best.hasExactNameHit ? 0.06 : 0;
    const ambiguityPenalty = second && marginRatio < 0.12 ? 0.08 : 0;
    confidence = Math.max(0, Math.min(0.9, base + evidenceBonus + nameBonus - ambiguityPenalty));
  }

  if (confidence < minConfidence) {
    return null;
  }

  return {
    skill: best.skill,
    confidence: Number(confidence.toFixed(4)),
    layer: 'lexical_bm25',
  };
}

function trimToUtf8Bytes(text, maxBytes) {
  const str = String(text || '').trim();
  if (!str) return '';
  if (Buffer.byteLength(str, 'utf8') <= maxBytes) return str;
  const suffix = '\n... (truncated)';
  const suffixBytes = Buffer.byteLength(suffix, 'utf8');
  const budget = Math.max(0, maxBytes - suffixBytes);
  let lo = 0;
  let hi = str.length;
  while (lo < hi) {
    const mid = Math.ceil((lo + hi) / 2);
    if (Buffer.byteLength(str.slice(0, mid), 'utf8') <= budget) {
      lo = mid;
    } else {
      hi = mid - 1;
    }
  }
  return str.slice(0, lo) + suffix;
}

function buildExcerpt(skill, maxBytes) {
  const body = skill.body || skill.description || '';
  const excerptBudget = Math.max(128, maxBytes - 384);
  return trimToUtf8Bytes(body, excerptBudget);
}

function noMatchResponse(candidateCount, extra = {}) {
  return {
    matched: false,
    skill_id: null,
    skill_name: null,
    skill_file: null,
    confidence: 0,
    layer: 'none',
    cache_match: null,
    excerpt: null,
    audit_passed: true,
    candidate_count: candidateCount,
    estimated_tokens_saved: 0,
    ...extra,
  };
}

function getL1Entry(cacheKey) {
  const entry = l1QueryCache.get(cacheKey);
  if (!entry) return null;
  if (Date.now() - entry.ts > L1_TTL_MS) {
    l1QueryCache.delete(cacheKey);
    return null;
  }
  return entry.value;
}

function setL1Entry(cacheKey, value) {
  l1QueryCache.delete(cacheKey);
  l1QueryCache.set(cacheKey, { ts: Date.now(), value });
  while (l1QueryCache.size > MAX_L1_ENTRIES) {
    const oldest = l1QueryCache.keys().next().value;
    l1QueryCache.delete(oldest);
  }
}

/**
 * Pure-JS local skill router matching the `/v1/route` response contract.
 */
export function routeLocally({
  query = '',
  cwd = '',
  skillDirs = null,
  extraSkillDirs = [],
  minConfidence = 0.72,
  maxBytes = 3200,
} = {}) {
  const trimmed = String(query || '').trim();
  if (!trimmed) {
    return noMatchResponse(0);
  }

  const clampedConf = Math.max(0, Math.min(1, Number.isFinite(Number(minConfidence)) ? Number(minConfidence) : 0.72));
  const clampedBytes = Math.round(
    Math.max(256, Math.min(12000, Number.isFinite(Number(maxBytes)) ? Number(maxBytes) : 3200)),
  );

  const { key: catalogKey, catalog } = getCatalog({ cwd, skillDirs, extraSkillDirs });
  const candidateCount = catalog.skills.length;
  if (candidateCount === 0) {
    return noMatchResponse(0);
  }

  // Bind L1 cache key to catalog.builtAt so L1 entries never outlive catalog rebuilds
  const normQuery = normalizeQuery(trimmed);
  const l1Key = `${catalogKey}|${catalog.builtAt}|${normQuery}|${clampedConf}|${clampedBytes}`;
  const cached = getL1Entry(l1Key);
  if (cached) {
    return { ...cached, cache_match: cached.matched ? 'exact' : null };
  }

  const explicitHit = matchExplicit(trimmed, catalog.skills);
  if (explicitHit?.ambiguous) {
    // Fail closed on ambiguous explicit invocation — never fall through to Layer 2
    const ambigMiss = noMatchResponse(candidateCount, { layer: 'explicit_ambiguous' });
    setL1Entry(l1Key, ambigMiss);
    return { ...ambigMiss };
  }

  const hit = explicitHit || matchLexical(trimmed, catalog, clampedConf);

  if (!hit) {
    const miss = noMatchResponse(candidateCount);
    setL1Entry(l1Key, miss);
    return { ...miss };
  }

  if (!isSafeSkillContent(hit.skill.rawContent)) {
    const blocked = noMatchResponse(candidateCount, {
      skill_id: hit.skill.id,
      skill_name: hit.skill.name,
      skill_file: hit.skill.file,
      layer: 'security_blocked',
      audit_passed: false,
    });
    setL1Entry(l1Key, blocked);
    return { ...blocked };
  }

  const result = {
    matched: true,
    skill_id: hit.skill.id,
    skill_name: hit.skill.name,
    skill_file: hit.skill.file,
    confidence: hit.confidence,
    layer: hit.layer,
    cache_match: null,
    excerpt: buildExcerpt(hit.skill, clampedBytes),
    audit_passed: true,
    candidate_count: candidateCount,
    estimated_tokens_saved: Math.max(0, (candidateCount - 1) * ESTIMATED_TOKENS_PER_SKILL),
  };

  setL1Entry(l1Key, result);
  return { ...result };
}
